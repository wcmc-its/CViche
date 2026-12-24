"""Correct a finished CV from the doctor's model review, before anyone reads it.

`repair_cv` turns the review's findings into corrections of the entries stage 6
renders from, checks each one in code (`entry_ops`), renders again, and
compares the new document with the first (`render_checks`):

1. One model call per source section with findings writes operations.
2. The ones that pass the checks are applied and the CV is rendered.
3. Each section with something wrong (an operation refused, a value that does
   not print, a line lost) gets one correction call.
4. Corrections that still cost the document a fact or a line are withdrawn,
   a whole record at a time.

The caller decides what to do with the result; nothing it passed in is changed
and everything written goes under its work directory. The renderer, the model
call and the cancel check are injected: this package may not import
`stage_6_word_template` or the web app (see the package docstring).

Raises only what `check` raises and what a render or a provider outage raises:
the caller then keeps the document it has.
"""
import json
import logging
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from unified_pipeline.core.batch_pool import map_in_order
from unified_pipeline.llm.retry import LLMOutageError
from unified_pipeline.log_redaction import redacted_error_label
from unified_pipeline.repair.docx_text import docx_markdown, template_labels
from unified_pipeline.repair.entry_ops import (
    FORMATTED_FIELDS,
    NEW_ID_KEY,
    CvFacts,
    Dropped,
    Refused,
    WorkingCopy,
    apply_guarded,
    finding_ids,
    is_flag,
    public,
    unit,
)
from unified_pipeline.repair.facts import (
    Entry,
    Op,
    Source,
    entry_id,
    entry_text,
    tokens,
)
from unified_pipeline.repair.findings import (
    RepairFinding,
    SectionFindings,
    by_section,
    element_texts,
)
from unified_pipeline.repair.prompts import (
    CORRECTION_PROMPT,
    REPAIR_PROMPT,
    REPAIR_PROMPT_SHA256,
)
from unified_pipeline.repair.render_checks import (
    edited_ids,
    lost_facts,
    lost_lines,
    misplaced,
    not_printed,
    perhaps_idle,
    split_losses,
)

if TYPE_CHECKING:  # the model call and its usage come in from the caller, which imports the client
    from unified_pipeline.llm_client import LlmUsage

logger = logging.getLogger(__name__)

#: The llm_config.yaml stage key that picks the model (Opus 5.5).
REPAIR_STAGE = "auto_repair"
#: One section's operations can run long: a table of 60 rows, each corrected.
MAX_TOKENS = 32000
#: Calls in flight after the first, which writes the prompt cache alone.
CALL_WORKERS = 3
#: How deep a reply may nest: a list of records in an operation is five deep.
MAX_REPLY_DEPTH = 12
#: Characters no Word file or UTF-8 text can hold.
_UNWRITABLE_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")

#: Entries shown in full beside a finding's quotes, and how much of a quote an
#: entry must state to be one.
OVERLAY_ENTRIES = 4
OVERLAY_MIN_SHARE = 0.7
_PUBMED_SHOWN = tuple(f"pubmed_{name}" for name in ("title", "journal", "year", "volume", "issue", "pages", "pmid"))
#: What a correction call quotes back at most.
MAX_QUOTED_LINES = 12
MAX_QUOTED_RECORDS = 30
MAX_DROPPED_CHARS = 300

#: Stage 4.5's word for a summary taken from the CV: the M1 entries then print
#: beside it instead of making way for it.
_SUMMARY_FROM_CV = "existing_content"

#: `render(entries_json, out_docx)`: stage 6 on that input, sidecars beside the document.
Render = Callable[[Path, Path], object]


@dataclass(frozen=True)
class RepairInputs:
    """The files of one run the repair reads."""
    uid: str
    entries_json: Path                 # what stage 6 rendered from
    document: Path                     # what it built, its sidecars beside it
    source_docx: Path
    template: Path
    stage_2_json: Path
    summary_json: Path                 # stage 4.5's artifact; may not exist


@dataclass(frozen=True)
class RepairOutcome:
    """What the repair did. `document` is None when nothing was worth
    changing; its sidecars stand beside it."""
    document: Path | None
    #: The doctor report's findings, by position, whose every correction was
    #: applied and kept.
    fixed: frozenset[int]
    changes: dict[str, Any]            # the staff's list, JSON-ready


# --- rendering ------------------------------------------------------------------------

class Rendered(NamedTuple):
    """One render: the document, its text, and what its sidecar says."""
    document: Path
    text: str
    dropped: list[Dropped]             # entries left out as copies
    unprinted: set[str]                # entries given to a section that wrote no row for them
    failed: list[str]                  # sections that stopped part-way, as lines


def sidecar_path(document: Path, uid: str) -> Path:
    """The render-warnings report stage 6 writes beside a document."""
    return document.with_name(f"{uid}_render_warnings.json")


def _read_render(document: Path, uid: str) -> Rendered:
    sidecar = json.loads(sidecar_path(document, uid).read_text(encoding="utf-8"))
    dropped = [Dropped(d["dropped_idx"], d["code"], d["dropped_text"], d["kept_idx"], d["kept_text"])
               for d in sidecar["dedup_decisions"]]
    unprinted = {entry_id(lost) for receipt in sidecar["row_receipts"] for lost in receipt.get("lost") or []}
    failed = [f"[the section {w.get('section')} did not finish printing]" for w in sidecar["warnings"]
              if w.get("check") == "section_render_failed"]
    return Rendered(document, docx_markdown(document), dropped, unprinted, failed)


class _Renderer:
    """Renders working copies of one CV, each distinct one once.

    ponytail: one render at a time, on this thread. Looking for the findings
    that lost a line takes most of them; run those in processes if large CVs
    reach the caller's time limit.
    """

    def __init__(self, render: Render, inputs: RepairInputs, work_dir: Path, check: Callable[[], None]) -> None:
        self._render, self._inputs, self._work_dir, self._check = render, inputs, work_dir, check
        self._summary = (json.loads(inputs.summary_json.read_text(encoding="utf-8"))
                         if inputs.summary_json.exists() else None)
        self._done: dict[str, Rendered] = {}

    def __call__(self, work: WorkingCopy) -> Rendered:
        content = json.dumps([work.artifact, work.summary], ensure_ascii=False, sort_keys=True)
        if content not in self._done:
            self._check()
            self._done[content] = self._draw(work, self._work_dir / f"render{len(self._done):03d}")
        return self._done[content]

    @property
    def count(self) -> int:
        return len(self._done)

    def _draw(self, work: WorkingCopy, tree: Path) -> Rendered:
        """Lay the input and the corrected summary out as stage 6 looks for
        them, `<stage dir>/<file>` side by side, and render."""
        uid = self._inputs.uid
        entries = tree / self._inputs.entries_json.parent.name / self._inputs.entries_json.name
        document = tree / "document" / self._inputs.document.name
        for path in (entries, document):
            path.parent.mkdir(parents=True)
        entries.write_text(json.dumps(work.artifact, ensure_ascii=False), encoding="utf-8")
        if self._summary is not None:
            source = self._inputs.summary_json
            corrected = dict(self._summary)
            if corrected.get("research_summary"):
                corrected["research_summary"] = {**corrected["research_summary"], "text": work.summary}
            (tree / source.parent.name).mkdir()
            (tree / source.parent.name / source.name).write_text(
                json.dumps(corrected, ensure_ascii=False), encoding="utf-8")
        self._render(entries, document)
        return _read_render(document, uid)


# --- what the model is shown ------------------------------------------------------------

def _entry_flags(entry: Entry) -> str:
    fields = entry.get("extracted_fields") or {}
    flags = [name for name, on in (("pubmed", entry.get("enrichment_data")), ("5d", fields.get("formatted_citation")),
                                   ("5c", fields.get("formatted_text"))) if on]
    if isinstance(fields.get("stage4_records"), list):
        flags.append(f"multi={len(fields['stage4_records'])}")
    if entry.get("hierarchy_mismatch_flag"):
        expected = (entry.get("hierarchy_mismatch_detail") or {}).get("expected_codes") or []
        flags.append("mismatch>" + "/".join(map(str, expected)))
    return ",".join(flags)


_FIELDS_SHOWN_AS_FLAGS = frozenset({"stage4_records", *FORMATTED_FIELDS})


def _entries_table(entries: Iterable[Entry]) -> str:
    """One tab-separated line per entry, as REPAIR_PROMPT describes it."""
    rows = ["idx\tcode\tflags\thierarchy\tfields\ttext"]
    for entry in entries:
        fields = {k: v for k, v in (entry.get("extracted_fields") or {}).items()
                  if k not in _FIELDS_SHOWN_AS_FLAGS and v not in (None, "")}
        rows.append("\t".join([entry_id(entry), str(entry.get("taxonomy_code")), _entry_flags(entry),
                               " > ".join(entry.get("hierarchy") or []), json.dumps(fields, ensure_ascii=False),
                               " ".join(str(entry.get("text") or "").split())]))
    return "\n".join(rows) + "\n"


def _system_message(work: WorkingCopy, summary_replaces_m1: bool) -> str:
    dropped = "\n".join(
        f"{d.idx} ({d.code}): {d.text[:MAX_DROPPED_CHARS]!r}  dropped beside {d.kept_idx}: "
        f"{d.kept_text[:MAX_DROPPED_CHARS]!r}" for d in work.dropped)
    m1_note = ("\n\nThis summary prints in place of the M1 entries: in this document an entry moved to M1 disappears."
               if summary_replaces_m1 else "")
    return (f"{REPAIR_PROMPT}\nGENERATED RESEARCH SUMMARY:\n\n{work.summary or '(none)'}{m1_note}"
            f"\n\nENTRIES:\n\n{_entries_table(work.entries)}"
            f"\n\nENTRIES THE RENDERER DROPS AS DUPLICATES (they do not print):\n{dropped or '(none)'}")


def _overlay(entry: Entry) -> dict[str, Any]:
    """What prints in place of the entry's fields."""
    fields = entry.get("extracted_fields") or {}
    shown = {k: fields[k] for k in ("formatted_text", "formatted_citation", "stage4_records") if fields.get(k)}
    pubmed = {k: v for k, v in (entry.get("enrichment_data") or {}).items() if k in _PUBMED_SHOWN}
    if pubmed:
        shown["enrichment_data"] = pubmed
    if entry.get("institution_enrichment"):
        shown["institution_enrichment"] = entry["institution_enrichment"]
    return shown


def _overlays(entries: Sequence[Entry], findings: Iterable[RepairFinding]) -> dict[str, Any]:
    """The overlays of the entries the findings quote."""
    stated = [tokens(entry_text(entry)) for entry in entries]
    out = {}
    for finding in findings:
        for quote in (finding.source_quote, finding.output_quote):
            facts = tokens(quote) - {"absent"}
            if len(facts) < 2:
                continue
            shared = [len(facts & words) for words in stated]
            best = sorted(range(len(entries)), key=shared.__getitem__, reverse=True)  # stable: level ones in order
            for i in best[:OVERLAY_ENTRIES]:
                overlay = _overlay(entries[i])
                if overlay and shared[i] >= OVERLAY_MIN_SHARE * len(facts):
                    out[entry_id(entries[i])] = overlay
    return out


def _user_message(group: SectionFindings, entries: Sequence[Entry]) -> str:
    opening = (f"SOURCE SECTION:\n\n{group.section}" if group.section is not None else
               "These findings quote output rows the reviewer could not find in the source.")
    findings = json.dumps([f.as_prompt() for f in group.findings], ensure_ascii=False, indent=0)
    overlays = json.dumps(_overlays(entries, group.findings), ensure_ascii=False)
    return (f"{opening}\n\nFINDINGS:\n{findings}\n\nWHAT PRINTS FOR SOME OF THE ENTRIES CONCERNED (by idx):\n{overlays}"
            "\n\nWrite the operations. JSON only.")


def _correction_message(first: str, applied: Iterable[Op], problems: Mapping[str, Any]) -> str:
    ops = [public(op) | ({"new idx": op[NEW_ID_KEY]} if NEW_ID_KEY in op else {}) for op in applied]
    return (f"{first}\n\nYOUR FIRST ANSWER:\n{json.dumps(ops, ensure_ascii=False)}"
            "\n\nThose operations were applied and the document was rendered again. What went wrong:\n"
            f"{json.dumps(problems, ensure_ascii=False, indent=0)}\n\n{CORRECTION_PROMPT}")


# --- asking --------------------------------------------------------------------------------

def _clean(value: object, as_text: bool = False, depth: int = 0) -> object:
    """A reply's JSON without what no document can hold. `as_text`: numbers
    become text, as stage 4 writes nearly every field."""
    if depth > MAX_REPLY_DEPTH:
        raise ValueError("nested too deeply")
    if isinstance(value, dict):
        return {_clean(k): _clean(v, as_text, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v, as_text, depth + 1) for v in value]
    if as_text and isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return _UNWRITABLE_RE.sub("", value) if isinstance(value, str) else value


def _read_reply(text: str) -> list[Op] | None:
    """The operations of a reply, or None when it does not parse. Its keys are
    the model's, so not NEW_ID_KEY, which this package trusts."""
    from unified_pipeline.doctor.lints.model_review import parse_reply

    try:
        ops = parse_reply(text)
        return ops and [public({k: _clean(v, k in ("value", "fields")) for k, v in op.items()}) for op in ops]
    except (ValueError, RecursionError):
        return None


@dataclass(frozen=True)
class _Model:
    """The model, with one CV's system message."""
    call: Callable[..., dict]
    system: str
    usage: LlmUsage
    check: Callable[[], None]

    def ask(self, user: str) -> list[object] | None:
        """The reply's operations, or None when the call failed or its reply
        does not parse: that section's findings stay open. An outage and a
        cancel raise."""
        from unified_pipeline.llm_client import LLMTruncatedError

        self.check()
        try:
            result = self.call(REPAIR_STAGE, [{"role": "system", "content": self.system},
                                              {"role": "user", "content": user}],
                               max_tokens=MAX_TOKENS, cancel_check=self.check)
        except LLMOutageError:
            raise
        except LLMTruncatedError as e:
            self.usage.add(e.result)
            logger.warning("Automatic repair: a reply was cut off; its section stays as it is")
            return None
        except Exception as e:
            self.usage.add({"cost": getattr(e, "cost", 0.0)})  # an empty reply is billed too
            self.check()  # a cancel or the time limit, raised between two attempts
            logger.warning("Automatic repair: a call failed (%s); its section stays as it is", redacted_error_label(e))
            logger.debug("Automatic repair: a call failed", exc_info=True)
            return None
        self.usage.add(result)
        return _read_reply(str(result.get("content") or ""))

    def ask_each(self, users: Sequence[str]) -> list[list[object] | None]:
        """One call per message. The first runs alone, so the rest read the
        system message from the prompt cache."""
        if not users:
            return []
        return [self.ask(users[0]), *map_in_order(self.ask, [(user,) for user in users[1:]], workers=CALL_WORKERS)]


# --- the loop -------------------------------------------------------------------------------

@dataclass
class _Answered:
    """One section's findings with what the model answered."""
    group: SectionFindings
    user: str
    applied: list[Op] = field(default_factory=list)
    refused: list[Refused] = field(default_factory=list)
    flags: list[Op] = field(default_factory=list)
    named: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _Withdrawn:
    """One record's corrections, taken back because the document was worse with them."""
    findings: tuple[str, ...]
    record: str
    reason: str


@dataclass
class _Repair:
    """One CV's repair. Lives for one `repair_cv` call."""
    first: Rendered
    original: WorkingCopy
    facts: CvFacts
    render: _Renderer
    work: WorkingCopy
    quotes: Mapping[str, str]          # what each finding quotes, by its id
    ops: list[Op] = field(default_factory=list)
    withdrawn: list[_Withdrawn] = field(default_factory=list)

    def answer(self, section: _Answered, ops: Sequence[object] | None) -> tuple[list[Op], list[Refused]]:
        """Apply one answer to the working copy."""
        ops = ops or []
        section.named |= finding_ids(ops)
        section.flags += [op for op in ops if is_flag(op)]
        asked = {f.id for f in section.group.findings}
        own = [op for op in ops if is_flag(op) or finding_ids([op]) and finding_ids([op]) <= asked]
        refused = [Refused(op, f"finding must be one of {sorted(asked)}") for op in ops if op not in own]
        self.work, applied, failed = apply_guarded(self.work, own, self.facts)
        self.ops += applied
        return applied, refused + failed

    def lost(self, now: Rendered, ops: Sequence[Op]) -> list[str]:
        """What the document lost: lines, and sections that no longer finish."""
        return [*(line for line in now.failed if line not in self.first.failed),
                *lost_lines(self.first.text, now.text, self.original, ops, self.facts.template)]

    def replay(self, ops: Sequence[Op]) -> tuple[WorkingCopy, list[Op]]:
        """The original with only these operations. A keep_entry is judged by
        every list of dropped entries it could have been written from."""
        start = replace(self.original, dropped=[*self.original.dropped, *self.work.dropped])
        work, applied, _ = apply_guarded(start, ops, self.facts, again=True)
        return work, applied

    def culprits(self, lost: Sequence[str]) -> list[tuple[str, list[str]]]:
        """(finding, the lines that come back without its operations), for each
        finding whose operations cost a line. Findings are left out by halves:
        a half that brings no line back holds no culprit."""
        def search(findings: Sequence[str]) -> Iterator[tuple[str, list[str]]]:
            work, applied = self.replay([op for op in self.ops if str(op.get("finding")) not in findings])
            still = self.lost(self.render(work), applied)
            back = [line for line in lost if line not in still]
            if back and len(findings) == 1:
                yield findings[0], back
            elif back:
                yield from halves(findings)

        def halves(findings: Sequence[str]) -> Iterator[tuple[str, list[str]]]:
            middle = len(findings) // 2
            for half in filter(None, (findings[:middle], findings[middle:])):
                yield from search(half)

        return list(halves(sorted({str(op.get("finding")) for op in self.ops}))) if lost else []

    def idle(self, now: Rendered) -> list[tuple[str, str]]:
        """(finding, record) whose corrections change nothing that prints.
        Left out all together first: most often none of them shows."""
        def search(pairs: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
            work, _ = self.replay([op for op in self.ops if (str(op.get("finding")), unit(op)) not in pairs])
            if self.render(work).text == now.text:
                return list(pairs)
            middle = len(pairs) // 2
            return [*search(pairs[:middle]), *search(pairs[middle:])] if middle else []

        suspects = perhaps_idle(self.first.text, now.text, self.original, self.work, self.ops, self.facts.template)
        return search(suspects) if suspects else []

    def problems(self, sections: Sequence[_Answered], now: Rendered) -> list[dict[str, Any]]:
        """Per section, what its first answer left wrong, under the names
        CORRECTION_PROMPT explains. Empty when nothing did."""
        template = self.facts.template
        facts = lost_facts(self.first.text, now.text, self.original, self.work, self.ops, template)
        astray = misplaced(self.first.text, now.text, self.original, self.work, self.ops, template)
        unprinted = now.unprinted - self.first.unprinted
        dropped_before = {d.idx for d in self.original.dropped}
        culprits = self.culprits(self.lost(now, self.ops))
        split = split_losses(self.original, self.work, self.ops, self.quotes)
        idle = self.idle(now)
        out = []
        for section in sections:
            edited = edited_ids(section.applied)
            rewritten = {str(op.get("entry")) for op in section.applied if op["op"] != "keep_entry"}
            own = {str(op.get("finding")) for op in section.applied}
            found = {
                "unanswered": [f.as_prompt() for f in section.group.findings if f.id not in section.named],
                "rejected": [_refusal(r) for r in section.refused],
                "dropped_as_duplicate": [
                    {"idx": d.idx, "code": d.code, "dropped": d.text, "kept_idx": d.kept_idx, "kept": d.kept_text}
                    for d in now.dropped if d.idx in edited and (d.idx not in dropped_before or d.idx in rewritten)],
                "not_printed": not_printed(now.text, section.applied),
                "document_lost_lines": [{"finding": finding, "lines_lost": back[:MAX_QUOTED_LINES]}
                                        for finding, back in culprits if finding in own],
                "no_longer_printed": sorted(edited & unprinted),
                "astray": {idx: why for idx, why in astray.items() if idx in edited},
                "facts_no_longer_printed": [
                    {"entry": idx, "facts": sorted(gone.facts), "printed_before": gone.was}
                    for idx, gone in facts.items() if idx in edited][:MAX_QUOTED_RECORDS],
                "place_taken_from_a_record": {idx: sorted(words) for idx, words in split.items() if idx in edited},
                "changed_nothing": [public(op) for op in section.applied
                                    if (str(op.get("finding")), unit(op)) in idle],
            }
            out.append({name: value for name, value in found.items() if value})
        return out

    def withdraw_faded(self) -> None:
        """Take back every record that prints less than its own source text and
        the first document say, or prints somewhere no operation sent it."""
        template = self.facts.template
        while True:  # each round takes back at least one operation
            now = self.render(self.work)
            facts = lost_facts(self.first.text, now.text, self.original, self.work, self.ops, template)
            astray = misplaced(self.first.text, now.text, self.original, self.work, self.ops, template)
            unprinted = now.unprinted - self.first.unprinted
            split = self._split_apart()
            worse = {u for u in map(unit, self.ops)
                     if u in unprinted or u in astray or u in split or u in facts and facts[u].serious}
            if not worse:
                return
            for record in sorted(worse):
                why = astray.get(record) or split.get(record) or "no longer printed" + (
                    f": {sorted(facts[record].facts)}" if record in facts else "")
                named = sorted({str(op.get("finding")) for op in self.ops if unit(op) == record})
                self.withdrawn.append(_Withdrawn(tuple(named), record, why))
            self._keep_only([op for op in self.ops if unit(op) not in worse])

    def _split_apart(self) -> dict[str, str]:
        """Why, per record a correction took a shared place from, and per
        entry added beside it: without the split it would print twice."""
        lost = split_losses(self.original, self.work, self.ops, self.quotes)
        why = {idx: f"a record it does not name lost its place: {sorted(words)}" for idx, words in lost.items()}
        because = {str(op.get("finding")): why[unit(op)] for op in self.ops if unit(op) in lost}
        return why | {unit(op): because[str(op.get("finding"))] for op in self.ops
                      if op["op"] == "add_entry" and str(op.get("finding")) in because}

    def _keep_only(self, ops: Sequence[Op]) -> None:
        work, self.ops = self.replay(ops)
        self.work = replace(work, dropped=[*self.original.dropped, *self.work.dropped])
        kept = set(map(id, self.ops))
        self.withdrawn += [_Withdrawn((str(op.get("finding")),), unit(op), "it needs a correction that was withdrawn")
                           for op in ops if id(op) not in kept]

    def withdraw_culprits(self) -> list[str]:
        """Take back as few records' corrections as bring the lost lines back.
        Returns the lines still lost."""
        lost = self.lost(self.render(self.work), self.ops)
        while lost and self.ops:
            records = self._smallest_culprit(lost)
            for record in sorted(records):
                named = sorted({str(op.get("finding")) for op in self.ops if unit(op) == record})
                self.withdrawn.append(_Withdrawn(tuple(named), record, "the document lost lines with it"))
            self._keep_only([op for op in self.ops if unit(op) not in records])
            lost = self.lost(self.render(self.work), self.ops)
        return lost

    def _smallest_culprit(self, lost: Sequence[str]) -> set[str]:
        """A smallest set of records whose operations, left out together, bring
        a lost line back (Junker's QuickXplain)."""
        def brings_back(records: Sequence[str]) -> bool:
            work, applied = self.replay([op for op in self.ops if unit(op) not in records])
            return len(self.lost(self.render(work), applied)) < len(lost)

        def smallest(given: list[str], grown: bool, rest: list[str]) -> list[str]:
            if grown and brings_back(given):
                return []
            if len(rest) == 1:
                return rest
            first, second = rest[:len(rest) // 2], rest[len(rest) // 2:]
            needed = smallest(given + first, True, second)
            return needed + smallest(given + needed, bool(needed), first)

        return set(smallest([], False, list(dict.fromkeys(map(unit, self.ops)))))

    def settle(self) -> list[str]:
        """Withdraw until the document is no worse than the first anywhere."""
        while True:
            self.withdraw_faded()
            kept = len(self.ops)
            lost = self.withdraw_culprits()
            if len(self.ops) == kept:
                return lost


def _refusal(refused: Refused) -> dict[str, Any]:
    op = refused.op
    return {"operation": public(op) if isinstance(op, dict) else op, "rejected": refused.reason}


def _load(inputs: RepairInputs, dropped: list[Dropped]) -> tuple[WorkingCopy, bool]:
    """The CV as stage 6 was given it, and whether its generated summary
    prints in place of the M1 entries."""
    artifact = json.loads(inputs.entries_json.read_text(encoding="utf-8"))
    summary: dict[str, Any] = {}
    if inputs.summary_json.exists():
        summary = json.loads(inputs.summary_json.read_text(encoding="utf-8")).get("research_summary") or {}
    text = summary.get("text") or ""
    return WorkingCopy(artifact, text, dropped), bool(text) and summary.get("generation_method") != _SUMMARY_FROM_CV


def repair_cv(inputs: RepairInputs, report_findings: Sequence[Mapping[str, Any]], *, render: Render,
              call: Callable[..., dict], usage: LlmUsage, work_dir: Path,
              check: Callable[[], None]) -> RepairOutcome | None:
    """Repair one CV; None when the review found nothing to correct. `check`
    is called before every model call and render and stops the repair by
    raising. `usage` is added to as calls return, so it is right even then."""
    first = _read_render(inputs.document, inputs.uid)
    original, summary_replaces_m1 = _load(inputs, first.dropped)
    source = docx_markdown(inputs.source_docx)
    texts = element_texts(json.loads(inputs.stage_2_json.read_text(encoding="utf-8")), original.artifact)
    groups = by_section(report_findings, texts, source, first.text)
    if not groups:
        return None

    headings = frozenset(h for entry in original.entries for h in entry.get("hierarchy") or [])
    quotes = {f.id: f"{f.source_quote} {f.output_quote}" for group in groups for f in group.findings}
    repair = _Repair(first, original, CvFacts(Source(source), headings, template_labels(inputs.template)),
                     _Renderer(render, inputs, work_dir, check), original, quotes)
    model = _Model(call, _system_message(original, summary_replaces_m1), usage, check)
    sections = [_Answered(group, _user_message(group, original.entries)) for group in groups]
    for section, reply in zip(sections, model.ask_each([s.user for s in sections]), strict=True):
        section.applied, section.refused = repair.answer(section, reply)

    now = repair.render(repair.work)
    repair.work.dropped = now.dropped
    problems = repair.problems(sections, now)
    asked = [(section, wrong) for section, wrong in zip(sections, problems, strict=True) if wrong]
    replies = map_in_order(model.ask, [(_correction_message(s.user, s.applied, wrong),) for s, wrong in asked],
                           workers=CALL_WORKERS)
    for (section, _), reply in zip(asked, replies, strict=True):
        if reply is not None:  # else its refusals stand
            corrections, refused = repair.answer(section, reply)
            replaced = finding_ids(corrections)
            section.refused = [r for r in section.refused if not finding_ids([r.op]) & replaced] + refused

    return _outcome(repair, sections, repair.settle())


def _open_findings(repair: _Repair, sections: Sequence[_Answered], final: Rendered) -> dict[str, str]:
    """Why each finding still needs a person, by id. One is fixed only when
    every correction written for it was applied, kept and printed, and each
    record it corrected reads differently for it.

    ponytail: the model decides which records a finding covers, so a finding
    corrected on some of them reads as fixed. Compare the records corrected
    with the ones it names if live runs show partial fixes hidden this way.
    """
    dropped = {d.idx for d in final.dropped}
    reasons: dict[str, str] = {}
    done = finding_ids(repair.ops)
    for section in sections:
        for finding in section.group.findings:
            if finding.id not in done:
                reasons[finding.id] = "no correction was applied" if finding.id in section.named else "not answered"
        for refused in section.refused:
            reasons |= dict.fromkeys(finding_ids([refused.op]), f"refused: {refused.reason}")
        for op in section.flags:
            reasons |= dict.fromkeys(finding_ids([op]), f"left for a person: {op.get('why')}")
    for silent in not_printed(final.text, repair.ops):
        reasons |= dict.fromkeys(finding_ids([silent["operation"]]), "a corrected value does not print")
    for finding, _ in repair.idle(final):
        reasons.setdefault(finding, "a correction changed nothing that prints")
    for op in repair.ops:
        if unit(op) in dropped:
            reasons |= dict.fromkeys(finding_ids([op]), "a corrected entry was dropped as a duplicate")
    for taken_back in repair.withdrawn:
        reasons |= dict.fromkeys(finding_ids([{"finding": " ".join(taken_back.findings)}]),
                                 f"withdrawn: {taken_back.reason}")
    return reasons


def _corrected_entries(repair: _Repair) -> list[dict[str, Any]]:
    """The corrected entries' section and fields, without what stages 5c and 5d
    wrote for printing: `run_doctor` reads them over stage 4's."""
    edited = {str(op["entry"]) for op in repair.ops if op.get("entry") is not None}
    return [{"element_idx_start": entry["element_idx_start"], "taxonomy_code": entry.get("taxonomy_code"),
             "hierarchy": entry.get("hierarchy"),
             "extracted_fields": {k: v for k, v in (entry.get("extracted_fields") or {}).items()
                                  if k not in FORMATTED_FIELDS}}
            for entry in repair.work.entries if entry_id(entry) in edited]


def _outcome(repair: _Repair, sections: Sequence[_Answered], lost: list[str]) -> RepairOutcome:
    final = repair.render(repair.work)
    changed = bool(repair.ops) and final.text != repair.first.text
    findings = [f for section in sections for f in section.group.findings]
    reasons = _open_findings(repair, sections, final)
    if not changed:
        reasons = {f.id: reasons.get(f.id, "the document did not change") for f in findings}
    changes = {
        "document_uid": repair.render._inputs.uid,
        "prompt_sha256": REPAIR_PROMPT_SHA256,
        "document_changed": changed,
        "renders": repair.render.count,
        "findings": [f.as_prompt() | {"status": "open", "reason": reasons[f.id]} if f.id in reasons
                     else f.as_prompt() | {"status": "fixed"} for f in findings],
        "operations": [public(op) for op in repair.ops],
        "entries": _corrected_entries(repair),
        "refused": [_refusal(r) for section in sections for r in section.refused],
        "withdrawn": [vars(w) for w in repair.withdrawn],
        "lines_lost": lost,
    }
    return RepairOutcome(final.document if changed else None,
                         frozenset(f.report_index for f in findings if f.id not in reasons), changes)
