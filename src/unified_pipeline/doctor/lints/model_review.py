"""model_review: a model checks each source record against the output document.

The deterministic lints catch the defect classes they were written for, and a
verified autopsy keeps finding the long tail they miss: on two fresh batches
(KFUTTD, BRAQDE) the doctor caught 36% of the verified defects. This lint
sends the source CV, as stage 2 parsed it, one section-sized chunk at a time,
with the whole output document, and lists each record the model says is lost,
changed, misplaced, duplicated, run together, cut in two, or shows protected
personal data.

Three passes (#2291). The forward pass checks each source chunk against the
whole output. The reverse pass checks each part of the output against the
whole source, which is how an entry the source never states is found. The
extent pass goes back over each chunk with both lists and settles how many
records each fault touches, so one mis-paired table is one finding with its
full count. On ten real-user CVs no prompt had seen, three passes caught 29
of 31 HIGH and the forward pass alone 23 (a local harness reading markdown,
not this lint's chunks).

Measured before it shipped (PRECISION.md, MR-V2): on 16 labelled runs the
prompt had never seen, the doctor plus this lint caught 66% of the verified
defects against the doctor's 43%, and 81% of its findings were real (76%
exactly as worded). It is review-copy only: each finding is a comment on the
output text it quotes, or a review note. A finding is INFO, and costs no
score, unless its kind is in WARN_KINDS: the kinds whose findings clear the
WARN bar (80% exactly as worded on 10 or more judged) on the model the lint
runs today (Opus 5.5, MR-O1). A lost record is also must-fix:
the score charges it points whatever the CV's length
(`quality_score.MUST_FIX_SHAPES`, #1595).

The model call is injected (`call`, `llm_client.call_llm`'s signature), so this
module does no I/O itself, and run_doctor passes one only when its caller
switched the review on: the offline sweeps never pay for it.
"""

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, NamedTuple

from unified_pipeline.core.batch_pool import map_in_order
from unified_pipeline.doctor.shared import STATUS_SKIPPED, _finding
from unified_pipeline.log_redaction import redacted_error_label

if TYPE_CHECKING:  # the model call and its usage come in from run_doctor, which imports the client
    from unified_pipeline.llm_client import LlmUsage

logger = logging.getLogger(__name__)

#: The lint key. `lint_model_review` writes it as a literal too: the registry
#: contract test reads each lint's key from its body (test_run_doctor_contract.py).
MODEL_REVIEW_LINT = "model_review"
#: The llm_config.yaml stage key that picks the model (Opus 5.5).
MODEL_REVIEW_STAGE = "doctor_model_review"

# ponytail: chunk sizes and the call ceiling are the prototype's, measured on
# 32 runs (median 17 chunks, max 44). A CV past MAX_CHUNKS is checked only up
# to it, and says so; raise it if real CVs reach it.
#: Source characters in one chunk, and entries, whichever is reached first.
CHUNK_MAX_CHARS = 8000
CHUNK_MAX_ENTRIES = 45
#: Model calls one run may make.
MAX_CHUNKS = 80
#: Calls in flight after the first, which writes the prompt cache alone.
CALL_WORKERS = 4
#: Output characters in one reverse-pass call, as measured (#2291).
SECTION_MAX_CHARS = 35000
#: US dollars. The extent pass is left out when its projected cost would take
#: the run's review past this. It bounds that pass only: MAX_CHUNKS bounds the
#: forward pass.
REVIEW_COST_CEILING = 3.0
#: What an extent call costs against the forward pass's average call, as
#: measured on 8 real-user CVs (2026-12-21; 1.0 to 1.7 by CV).
EXTENT_CALL_COST_RATIO = 1.4
#: Characters of the model's reason kept in a finding.
MAX_REASON_CHARS = 300

#: What the model may call a defect, and how a reviewer reads it.
KIND_LABELS = {
    "record_lost": "May be missing from the document",
    "field_lost": "A detail from your CV may be missing here",
    "wrong_value": "May not match your CV",
    "misplaced": "May be in the wrong section",
    "duplicated": "May appear twice",
    "merged": "May be two entries run together",
    "split": "May be one entry cut in two",
    "protected_data": "Personal data that may need removing",
}
#: The kinds a finding is WARN for, so the quality score counts it. Read from
#: Opus 5.5's own findings (MR-O1), exactly as worded: field_lost 40 of 46
#: (87%), misplaced 23 of 26 (88%), split 9 of 10 (90%). record_lost keeps its
#: Haiku 5.5 verdicts (MR-H1): Opus has 7 judged, 5 true, too few to move it.
#: wrong_value (34 of 43, 79%), duplicated (7 of 10; the other 3 are real
#: defects worded partly wrong) and merged (1 of 2) stay INFO until more
#: verdicts.
WARN_KINDS = frozenset({"field_lost", "record_lost", "misplaced", "split"})
#: The model's word for an output quote it could not find.
ABSENT = "ABSENT"
#: Opens the finding that says how much of the CV went unchecked: coverage,
#: not a defect, so the review copy leaves it out.
NOT_CHECKED_PREFIX = "model review: "
#: A source element tag, "[E12]" in the chunk, "E12" in a reply.
_TAG_RE = re.compile(r"^\s*E?(\d+(?:\.\d+)*)\s*$", re.IGNORECASE)
#: An output line that is one of the template's top headings: a paragraph
#: (a table row's tag has a dot) opening with a word in capitals ("COVID-19 ..." is not one).
_TOP_HEADING_RE = re.compile(r"^\[O\d+\] ([A-Z]{5,}(?![\w-]).*)$")
#: The error of a call that answered with something that is not findings.
UNPARSEABLE = "unparseable reply"
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)

#: What counts as a defect, what is by design, and how bad: read by every pass.
_KINDS_AND_DESIGN = """\
Kinds of defect:
- record_lost: the record appears nowhere in the output. Search the WHOLE document, including any Appendix, before saying so. If its only trace is struck-through text, it is lost.
- field_lost: the record is present but a fact the source states for it is missing from its output entry: a date or year, a role or title, an institution or organization, a location, an amount, a funder, a grant number, a co-investigator, mentor or mentee name, a status (pending, funded, completed), a course or talk title.
- wrong_value: the output states a fact about the record that differs from the source: different years or dates, an open range ("2018-", "-present") closed or a closed one made open, a different role, rank or title, a wrong institution, amount or funding status, a citation that now names a different paper, year, volume or pages, or a value the source does not state at all.
- misplaced: the record sits under an output section of the wrong kind for what it is (a grant under honors, an invited talk as a journal article, a committee role as an employment position, a hospital appointment as an academic appointment).
- duplicated: the same record appears as two separate entries in the output.
- merged: two separate source records are fused into one output entry, or text of one record is glued onto another.
- split: one source record is cut into two or more output entries.
- protected_data: the output shows personal data the pipeline must withhold: date or place of birth, age, gender, ethnicity, religion, marital status, spouse, children or family, an emergency contact, home address or home phone, social security, passport, driver's licence, institutional or tax ID number, visa or immigration status, veteran or disability status, health information, blood type, salary or honorarium, or a DEA number. The template's own office phone, cell phone and work email rows, and a licence number in the Licensure table, are expected.

By design, NOT defects (never report these). Each note excuses only the exact behaviour it describes, under the condition it names; where the condition does not hold, the defect stands:
- Citations are reformatted and enriched from PubMed: author lists rewritten, "et al." added or removed, the owner's name marked, journal names abbreviated or expanded, PMID or DOI added. Report a citation only if it now names a different paper, or its year, volume, issue or pages contradict the source.
- Dates are reformatted ("2016-2018" may print as "07/2016-06/2018" or "2016 - 2018"). Only a change of meaning is a defect.
- Empty template slots print "N/A". Template instructions, hints such as "(mm/yyyy-mm/yyyy)" and template example text stay in the document.
- When the CV states the same fact twice (for example under two headings), the output keeps one copy, in the template-correct section. Two records that differ in any stated fact (granting body, venue, institution, date) are two records, and both must print.
- Material the template has no section for goes to an Appendix, written as in the CV. A record found there is not lost (it can still be misplaced if the template has a proper section for it).
- Supplementary descriptive text under a record is kept as struck-through text beneath the record, unless a whole record survives only as struck-through text.
- Ordering within a section, spacing, fonts and blank lines.
- An elected fellowship is listed as an honor; a membership-grade fellowship (FACS, FACC kind) stays with memberships or certifications.
- Accepted or in-press papers go to the in-press list unless they have since been published.
- Conference proceedings papers listed under peer-reviewed articles print under abstracts. A talk the CV says a student or postdoc gave prints among abstracts.
- A grant where the owner is mentor or sponsor stays in the grants section. A named chair or distinguished professorship listed under honors stays with appointments.
- Lists of staff the owner supervised go to the Appendix whole; trainees go to the mentoring section.
- The owner's own work contact details are expected.
- Funding whose end date has passed, judged against the date the output was prepared (often years after the CV was written), goes under Past (Completed) Funding; current and pending funding go under the current lists. This covers only an end date the CV states. A grant the CV lists as current or pending, with a start date only or with no end date, printed under Past (Completed) Funding is a wrong_value (funding status).
- A publication's bibliography sub-section (original research, reviews and editorials, case reports, and so on) follows the publication type PubMed gives the paper, when PubMed has it.
- Credentials: a licence to practise, a state controlled-substance registration, the DEA and the NPI go to Licensure; specialty board certifications and registry certifications (ASCP kind) go to Board Certification; licensing exams (USMLE, COMLEX, NBME, FLEX), the ECFMG certificate, an early board-exam step, life-support courses (BLS, ACLS, PALS, NALS), permits, procedure credentials and certificates of completion go to Other Educational Experiences.
- One activity the CV lists with several separate terms or years may print as one row per term. That is not a split, and nothing is lost.
"""
_SEVERITY = """\
Severity:
- high: a record lost; protected data shown; any defect on 20 or more records; or the output states a false fact about the owner that a reader would believe (wrong date, role, amount, funder, authorship, funding status).
- medium: a record in the wrong section; a field lost or a value wrong on 2 to 19 records; spurious or duplicate rows on 20 or more records.
- low: one record's lost field, wrong value or unsupported claim; fewer than 20 duplicate rows; formatting only.
When one defect affects several records the same way, report it once and list every affected index.

Confidence: "high" when you quoted both sides and are sure; "medium" when likely; "low" when you suspect it but could not confirm. Leave out anything you would only guess at.

"""

REVIEW_PROMPT = """\
You review one automated conversion of a faculty member's CV into the Weill Cornell Medicine (WCM) CV template. The OUTPUT DOCUMENT below is what the faculty member receives. Each user message gives you one chunk of the SOURCE CV as it was parsed: one line per source element, "[E<n>] text", where E<n> is the element's index tag (E followed by a number; numbers inside the text, such as a publication's list number, are not indices); "##" marks a heading; "(heading path: ...)" names the headings the following lines sit under; " ⏎ " joins lines of one element.

Your job: for EVERY record in the chunk, find where it landed in the output document and report each defect a reader of the output would be misled or shortchanged by. A record is one appointment, degree, training period, certification, licence, honor, membership, committee role, grant, mentee, course, talk, publication, abstract, patent, or clinical or service activity. Work record by record and do not sample. Before reporting wrong_value, misplaced or record_lost, make sure the output entry you compared was made from THIS source record: the CV may hold a similar record elsewhere (another section, another term or year) that explains what you see. Table rows print their cells in column order, empty cells included, so read a value under its column header. Headings are not records, but a heading's text can carry facts (an employer, a date range) that apply to the lines under it. When the source holds two or more records that look alike (the same title, name, award or date: two talks with one title at different venues, one honor from two bodies), match each of them to its own output entry, one by one. One output entry accounts for one source record only; a look-alike left without an entry of its own is record_lost. After checking that the source's facts reached the output entry, read the entry the other way: every value the output states for the record must be stated by the source, for that record or by a heading above it. A value the source never states (a guessed type, role, level, degree or date filled into a template slot) is wrong_value, counted once per record that carries it.

""" + _KINDS_AND_DESIGN + "\n" + _SEVERITY + """\
Answer with JSON only, no prose:
{"findings": [{"idx": ["E<n>", ...], "kind": "record_lost|field_lost|wrong_value|misplaced|duplicated|merged|split|protected_data", "severity": "high|medium|low", "confidence": "high|medium|low", "source_quote": "at most 120 characters", "output_quote": "at most 120 characters, or ABSENT", "output_block": "O123 or null", "why": "one sentence"}]}
Use only E<n> index tags that appear in this chunk. If the chunk has no defect, answer {"findings": []}.
"""

REVERSE_PROMPT = """\
You review one automated conversion of a faculty member's CV into the Weill Cornell Medicine (WCM) CV template. The SOURCE CV below is what the faculty member submitted, as it was parsed: one line per source element, "[E<n>] text", where E<n> is the element's index tag (E followed by a number; numbers inside the text, such as a publication's list number, are not indices); "##" marks a heading; "(heading path: ...)" names the headings the following lines sit under; " ⏎ " joins lines of one element. Each user message gives you one section of the OUTPUT DOCUMENT, which is what the faculty member receives, as numbered blocks: "[O<n>] text" for a paragraph, "[O<n>.<row>] | cell | cell |" for a table row, empty cells included; ⟦struck-through: ...⟧ is a tracked deletion the reader sees crossed out.

Your job is the reverse reading: for EVERY entry in the output section (a table row, a list item, a filled template slot), find the source record it was made from, and report each defect a reader of the output would be misled or shortchanged by. Work entry by entry and do not sample. Skip "N/A", template instructions and example text. Look for these in particular:
- An entry, or a value in an entry, that no source record states: a row built from a heading, a column label, a sentence fragment or another record's description; a guessed type, role, level, degree, date or status. Report wrong_value (or split, when the entry is a piece cut off a real record), counted once per entry that carries it.
- Values bound to the wrong record. In a table or list, read each row's date, role, title and institution against the source record that row is made from. Source CVs often list records and their dates, or titles and their institutions, in separate columns, cells or runs of lines; the output may have paired them wrongly or shifted them by one. When one row carries a value that belongs to a neighbouring record, check EVERY row of that table or list and report once, naming every record affected.
- Entries under a heading of the wrong kind for what the source says they are. When many entries from one source list sit under one wrong output heading, report misplaced once, naming every record affected, even though nothing is lost.
- The same source record printed as two entries in this section (duplicated), or two source records run together in one entry (merged).
- A fact the source states for the record that its output entry lacks (field_lost).
Do not report record_lost: you see only one section of the output. Each output entry must be compared with the source record it was made from: the CV may hold a similar record elsewhere that explains what you see. One cause that damages many rows is ONE finding that lists every affected record, never one small finding per symptom.

""" + _KINDS_AND_DESIGN + """\
- The output carries the date it was prepared; that date is not a CV fact.
- The Past (Completed) Funding table has no percent-effort row; effort missing there is not a field lost.
- The template groups records its own way (for example by role or by institution type); a record under the template's heading for its kind is not misplaced because the CV grouped it differently.

""" + _SEVERITY + """\
Answer with JSON only, no prose:
{"findings": [{"idx": ["E<n>", ...], "kind": "field_lost|wrong_value|misplaced|duplicated|merged|split|protected_data", "severity": "high|medium|low", "confidence": "high|medium|low", "source_quote": "at most 120 characters, or ABSENT when no source record supports the entry", "output_quote": "at most 120 characters", "output_block": "O123", "why": "one sentence"}]}
"idx" names the source elements of the records affected; leave it empty only when source_quote is ABSENT. If the section has no defect, answer {"findings": []}.
"""

#: The extent pass's user message (`str.format`). Its system prompt is the
#: forward pass's, so it reads that pass's prompt cache.
EXTENT_PROMPT = """\
EXTENT CHECK, SOURCE CHUNK {position} of {total}. Top-level source section: "{top}".

{lines}

A first reading of this chunk against the OUTPUT DOCUMENT reported the findings in FIRST. A separate reading of the output against the whole source reported the findings in REVERSE; those may also name records of another chunk.

FIRST:
{first}

REVERSE:
{reverse}

Go back over this chunk and the output, and return the final, complete list of findings for THIS chunk:
1. For each FIRST finding, and each REVERSE finding for its records in this chunk, establish how far the same fault runs. Check every record of the same source table, list or sub-section against its output entry, not only the one quoted. A mis-paired column, a shifted list or a mis-split table usually damages many rows in several ways (wrong dates, blank dates, spurious rows, roles and titles swapped, a parent record gone while its children remain): report that as ONE finding per cause, name the cause in "why", and list the index of every record affected. If the parent record of a group is absent while its items print, that is also a record_lost.
2. Rate severity again from the final count, by the rubric: any defect on 20 or more records is high; a false fact about the owner that a reader would believe is high; a lost record is high.
3. Keep a finding unchanged when its extent was already right. Drop a finding only if, on checking, it is not true of the documents or is by-design behaviour.
4. Add any defect in this chunk that neither list has.

Answer with JSON only, in the same format as before."""
#: The three templates' fingerprint, before any CV text goes in (CODING_STANDARDS §5.12).
REVIEW_PROMPT_SHA256 = hashlib.sha256(
    "\0".join((REVIEW_PROMPT, REVERSE_PROMPT, EXTENT_PROMPT)).encode("utf-8")).hexdigest()
_OUTPUT_HEADER = "OUTPUT DOCUMENT (numbered blocks; table rows as [O<n>.<row>]):\n\n"
_SOURCE_HEADER = "SOURCE CV:\n\n"


class SourceChunk(NamedTuple):
    """One call's worth of source: its top-level heading, its lines, and the
    element indices (truncated, as the labels read them) a reply may name."""
    top: str
    lines: list[str]
    idxs: frozenset[int]


class CallResult(NamedTuple):
    """What one call produced: the model's claims, or why it produced none."""
    claims: list[dict]
    error: str | None = None


def _fmt_idx(value: object) -> str:
    """An element index as its tag prints it: 12 and "12.0" as "12", "4.1" as
    is, and a nested table's row ("421.0.1"), which is no number, as is."""
    text = str(value).strip()
    if text.count(".") > 1:
        return text
    number = float(text)
    return str(int(number)) if number == int(number) else str(number)


def _element(value: object) -> int:
    """The body element an index belongs to: 421 for "421.0.1"."""
    return int(str(value).strip().partition(".")[0])


def _entry_line(entry: Mapping) -> str:
    """One source element as the model reads it: "[E12] ## HEADING" or "[E13] text"."""
    text = " ⏎ ".join(line.strip() for line in str(entry.get("text") or "").splitlines() if line.strip())
    heading = "## " if entry.get("element_type") == "header" else ""
    return f"[E{_fmt_idx(entry['element_idx_start'])}] {heading}{text}"


def review_chunks(stage_2: Mapping) -> list[SourceChunk]:
    """The stage-2 entries as section-sized chunks: one top-level heading per
    chunk, cut at CHUNK_MAX_CHARS or CHUNK_MAX_ENTRIES. A line naming the
    heading path goes before an entry whose path differs from the last one's."""
    chunks: list[SourceChunk] = []
    top, lines, idxs, chars, path = None, [], set(), 0, None
    for entry in stage_2.get("entries") or []:
        if entry.get("element_type") == "break" or not str(entry.get("text") or "").strip():
            continue
        entry_path = [h for h in entry.get("hierarchy") or [] if h] or ["(no heading)"]
        line = _entry_line(entry)
        if top != entry_path[0] or chars + len(line) > CHUNK_MAX_CHARS or len(idxs) >= CHUNK_MAX_ENTRIES:
            if lines:
                chunks.append(SourceChunk(top, lines, frozenset(idxs)))
            top, lines, idxs, chars, path = entry_path[0], [], set(), 0, None
        if entry_path != path and len(entry_path) > 1 and entry.get("element_type") != "header":
            lines.append(f"(heading path: {' > '.join(entry_path)})")
            path = entry_path
        lines.append(line)
        idxs.add(_element(entry["element_idx_start"]))
        chars += len(line)
    if lines:
        chunks.append(SourceChunk(top, lines, frozenset(idxs)))
    return chunks


def output_sections(review_text: str) -> list[str]:
    """The output document in pieces of about SECTION_MAX_CHARS for the
    reverse pass, cut at a top heading once a piece is half full, else at the
    limit. A piece cut inside a section opens by naming its heading, without
    which nobody could tell that its entries are misplaced."""
    sections: list[str] = []
    lines: list[str] = []
    size, heading = 0, ""
    for line in review_text.splitlines():
        match = _TOP_HEADING_RE.match(line)
        if lines and (size > SECTION_MAX_CHARS or (match and size > SECTION_MAX_CHARS / 2)):
            sections.append("\n".join(lines))
            lines, size = [], 0
            if heading and not match:
                lines.append(f"(continues under: {heading})")
        if match:
            heading = match.group(1)
        lines.append(line)
        size += len(line) + 1
    return [*sections, "\n".join(lines)] if lines else sections


def parse_reply(text: str) -> list[dict] | None:
    """The reply's findings list, or None when no candidate parses as one.
    `strict=False`: a CV's tab layout reaches the quotes as raw tabs."""
    candidates = [text.strip(), *(m.group(1) for m in _FENCE_RE.finditer(text)),
                  text[text.find("{"): text.rfind("}") + 1]]
    for candidate in candidates:
        try:
            obj = json.loads(candidate, strict=False)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("findings"), list):
            return [f for f in obj["findings"] if isinstance(f, dict)]
    return None


def _claim_idxs(claim: Mapping, valid: frozenset[int]) -> list[str]:
    """The claim's element indices that name an element of its own chunk."""
    raw = claim.get("idx")
    out = []
    for value in raw if isinstance(raw, list) else [raw]:
        match = _TAG_RE.match(str(value))
        if match and _element(match.group(1)) in valid:
            out.append(_fmt_idx(match.group(1)))
    return out


def _quote(value: object) -> str:
    text = " ".join(str(value or "").split())
    return "" if text.upper() == ABSENT else text


def claim_finding(claim: Mapping, chunk: SourceChunk) -> dict | None:
    """One model claim as a finding, WARN for a WARN_KINDS kind and else INFO,
    or None when it names no element of its chunk or no known kind. The message is the reviewer's text; the
    evidence is the output quote (where a comment can sit), the source quote,
    then "entry <n>" per element, which doctor_vs_autopsy.py scores by."""
    kind = claim.get("kind")
    idxs = _claim_idxs(claim, chunk.idxs)
    if kind not in KIND_LABELS or not idxs:
        return None
    quotes = [q for q in (_quote(claim.get("output_quote")), _quote(claim.get("source_quote"))) if q]
    return _kind_finding(kind, claim, quotes + [f"entry {i}" for i in idxs])


def unsupported_finding(claim: Mapping) -> dict | None:
    """A reverse-pass claim that no source record supports an output entry, as
    a finding on that entry; None for any other claim. It names no element,
    so no extent check sees it."""
    kind, output = claim.get("kind"), _quote(claim.get("output_quote"))
    source = str(claim.get("source_quote") or "").strip().upper()
    if source != ABSENT or not output or kind not in KIND_LABELS:
        return None
    return _kind_finding(kind, claim, [output])


def _kind_finding(kind: str, claim: Mapping, evidence: list[str]) -> dict:
    reason = " ".join(str(claim.get("why") or "").split())[:MAX_REASON_CHARS]
    return _finding(MODEL_REVIEW_LINT, _kind_severity(kind), f"{KIND_LABELS[kind]}: {reason}", evidence)


def _kind_severity(kind: str) -> str:
    return "WARN" if kind in WARN_KINDS else "INFO"


def message_severity(message: str) -> str | None:
    """The severity `claim_finding` gives today to a finding with this
    message, read from the kind label it opens with; None for a message that
    opens with no kind's label (the not-checked finding). The quality score
    reads a stored report through it, so a report written before a kind
    became WARN scores as the lint would write it now (#1595, 2026-12-08)."""
    for kind, label in KIND_LABELS.items():
        if message.startswith(f"{label}: "):
            return _kind_severity(kind)
    return None


def _ask(call: Callable[..., dict], system: str, user: str, usage: LlmUsage) -> CallResult:
    """One call: the model's claims, or the reason it has none. Never raises,
    so one failed call leaves the rest of the pass running."""
    try:
        result = call(MODEL_REVIEW_STAGE, [{"role": "system", "content": system},
                                           {"role": "user", "content": user}])
    except Exception as e:  # recorded as this call's error; a not-checked finding names it
        logger.debug("model_review: a call failed", exc_info=True)
        return CallResult([], redacted_error_label(e))
    usage.add(result)
    claims = parse_reply(str(result.get("content") or ""))
    return CallResult([], UNPARSEABLE) if claims is None else CallResult(claims)


def _run_pass(call: Callable[..., dict], system: str, users: Sequence[str],
              usage: LlmUsage) -> list[CallResult]:
    """One call per user message, results in order. The first runs alone, so
    the rest read ``system`` from the prompt cache; when it raises, the pass
    stops there: the same fault (an outage, a model the role may not invoke)
    would fail every call."""
    if not users:
        return []
    first = _ask(call, system, users[0], usage)
    if _call_failed(first):
        return [first] * len(users)
    return [first, *map_in_order(_ask, [(call, system, user, usage) for user in users[1:]],
                                 workers=CALL_WORKERS)]


def _call_failed(result: CallResult) -> bool:
    return result.error is not None and result.error != UNPARSEABLE


def _forward_user(chunk: SourceChunk, position: int, total: int) -> str:
    return (f'SOURCE CHUNK {position} of {total}. Top-level source section: "{chunk.top}".\n\n'
            + "\n".join(chunk.lines)
            + "\n\nCheck every record above against the OUTPUT DOCUMENT. Answer with JSON only.")


def _reverse_user(section: str, position: int, total: int) -> str:
    return (f"OUTPUT SECTION {position} of {total}.\n\n{section}"
            "\n\nCheck every entry above against the SOURCE CV. Answer with JSON only.")


class ChunkClaims(NamedTuple):
    """One chunk with what the first two passes say about it."""
    chunk: SourceChunk
    position: int
    first: list[dict]
    reverse: list[dict]

    def extent_user(self, total: int) -> str:
        """The chunk's extent-check message."""
        return EXTENT_PROMPT.format(
            position=self.position, total=total, top=self.chunk.top, lines="\n".join(self.chunk.lines),
            first=json.dumps(self.first, ensure_ascii=False, indent=0),
            reverse=json.dumps(self.reverse, ensure_ascii=False, indent=0))

    def unchecked(self) -> list[dict]:
        """The two passes' claims with no extent check to merge them: the
        first pass's, then each reverse claim that repeats none of them (the
        same kind on an element in common)."""
        def named(claim: Mapping) -> set[str]:
            return set(_claim_idxs(claim, self.chunk.idxs))
        return self.first + [r for r in self.reverse if not any(
            f.get("kind") == r.get("kind") and named(f) & named(r) for f in self.first)]


def _extent_pass(call: Callable[..., dict], system: str, claimed: Sequence[ChunkClaims], total: int,
                 usage: LlmUsage, affordable: bool) -> tuple[list[tuple[SourceChunk, dict]], list[str]]:
    """Each chunk's final claims, in chunk order, and the reason for each
    chunk left without its extent check, whose claims stand as first made.

    ponytail: a chunk neither pass said anything about is not asked again.
    Measured, 30 of 351 final findings were new in this pass (2 HIGH); ask
    every chunk if a port check shows recall lost here."""
    if affordable:
        results = _run_pass(call, system, [c.extent_user(total) for c in claimed], usage)
    else:
        results = [CallResult([], "over the cost ceiling")] * len(claimed)
    final = [(c.chunk, claim) for c, r in zip(claimed, results, strict=True)
             for claim in (r.claims if r.error is None else c.unchecked())]
    return final, [r.error for r in results if r.error is not None]


def _not_checked(failed: Sequence[str], total: int, what: str, reason: str) -> list[dict]:
    """The INFO finding that says how much the review did not cover, if any."""
    if not failed:
        return []
    return [_finding(MODEL_REVIEW_LINT, "INFO",
                     f"{NOT_CHECKED_PREFIX}{len(failed)} of {total} {what} ({reason})", sorted(set(failed)))]


def lint_model_review(stage_2: Mapping, review_text: str,
                      call: Callable[..., dict] | None, usage: LlmUsage | None) -> list[dict]:
    """Every defect the three passes name, one finding each, plus one per
    pass that left something unchecked. Skipped when ``call`` is None (the
    review is off), the output document has no text, or the first call
    raises (`_run_pass`)."""
    if call is None:
        return [_finding("model_review", "INFO", "skipped: model review off",
                         status=STATUS_SKIPPED, reason="off")]
    if not review_text.strip():
        return [_finding("model_review", "INFO", "skipped: the output document has no text",
                         status=STATUS_SKIPPED, reason="stage_6_docx")]
    chunks = review_chunks(stage_2)
    if not chunks:
        return []
    system = REVIEW_PROMPT + "\n" + _OUTPUT_HEADER + review_text
    checked = chunks[:MAX_CHUNKS]
    forward = _run_pass(call, system, [_forward_user(c, i, len(checked)) for i, c in enumerate(checked, 1)], usage)
    if _call_failed(forward[0]):
        return [_finding("model_review", "INFO", f"skipped: the review call failed ({forward[0].error})",
                         status=STATUS_SKIPPED, reason="model call")]
    forward_cost = usage.cost

    source = "\n".join(line for chunk in chunks for line in chunk.lines)
    sections = output_sections(review_text)
    reverse = _run_pass(call, REVERSE_PROMPT + "\n" + _SOURCE_HEADER + source,
                        [_reverse_user(s, i, len(sections)) for i, s in enumerate(sections, 1)], usage)
    # One section cannot show that a record is lost, and a lost record is must-fix.
    reverse_claims = [c for r in reverse for c in r.claims if c.get("kind") != "record_lost"]

    per_chunk = [ChunkClaims(chunk, i, result.claims,
                             [c for c in reverse_claims if _claim_idxs(c, chunk.idxs)])
                 for i, (chunk, result) in enumerate(zip(checked, forward, strict=True), 1)]
    claimed = [c for c in per_chunk if c.first or c.reverse]
    extent_cost = forward_cost / len(checked) * len(claimed) * EXTENT_CALL_COST_RATIO
    final, unmerged = _extent_pass(call, system, claimed, len(checked), usage,
                                   affordable=usage.cost + extent_cost <= REVIEW_COST_CEILING)

    findings = [claim_finding(claim, chunk) for chunk, claim in final]
    findings += [unsupported_finding(c) for c in reverse_claims if not c.get("idx")]
    failed = "the call failed or its reply did not parse"
    return [
        *(f for f in findings if f is not None),
        *_not_checked([r.error for r in forward if r.error is not None], len(chunks),
                      "source chunks not checked", failed),
        *_not_checked(["over the per-run ceiling"] * (len(chunks) - len(checked)), len(chunks),
                      "source chunks not checked", f"only the first {MAX_CHUNKS} are reviewed"),
        *_not_checked([r.error for r in reverse if r.error is not None], len(sections),
                      "output sections not read back against the CV", failed),
        *_not_checked(unmerged, len(claimed), "source chunks without an extent check",
                      "their findings stand as first made"),
    ]
