"""Lints for what the extraction stages pulled out, and what became of it (#493).

One responsibility: compare the entries and fields stages 3b/4 produced against
the source they came from and the document they landed in -- grants filed under
the wrong funding heading, entries whose field extraction covered almost none of
their text, taxonomy codes that vanished between classification and render,
dedup drops that were not duplicates, records fabricated from the template's
own scaffolding, values filed under a key no renderer reads, years given the
wrong century, entries holding several records that stage 4 returned as
one, grant lists cut into records at the wrong line, one record cut into
two neighbouring entries, grants filed under a
funding heading their own record contradicts, separate years rendered as
one range over them, stage-3b fragments whose text no record holds, and
grant numbers and amounts a grant's table shows that its text lacks, or
that its text states and the document lacks, and values stage 4 gave one
entry from another entry of the same call.

The line against `render.py` is which side of the comparison is the subject.
These five are about the extracted record; the render lints are about the page.
`lint_classified_unrendered` reads the output blocks, but only to decide whether
a 3b classification survived -- the finding is about the classification.
`lint_offschema_fields` reads them only to grade the stage-4 values it found.

The thirteen constants, regexes and helpers below them are used by nothing else
in `run_doctor.py`, so they move together and stop being module-global.
`run_doctor` re-exports every name it exported before; `_entry_rendered` and
`_funding_haystacks` have since been fixed in place (#537, #492) -- see their
docstrings and comments for what changed.
"""
import itertools
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import NamedTuple

from unified_pipeline.core.batch_pool import make_batches
from unified_pipeline.core.docx_structure_extractor import _is_date_only_text
from unified_pipeline.core.render_check import entry_fragments
from unified_pipeline.core.retired_taxonomy_codes import live_taxonomy_code
from unified_pipeline.core.source_placement import (
    APPENDIX_TAXONOMY_PREFIX,
    SourcePlacement,
    duplicate_key,
    source_placement,
)
from unified_pipeline.core.template_boilerplate import (
    _MIN_EXACT_LEN,
    is_foreign_template_instruction,
    is_near_template_instruction,
    is_template_instruction,
    is_template_label_line,
    is_unanswered_prompt,
)
from unified_pipeline.core.text_norm import (
    DATE_WORD_RE,
    MONTH_PATTERN,
    PROSE_WORD_RE,
    SUBSTANTIVE_LINE_CHARS,
    TITLE_WORD_RE,
    Clause,
    DateAnchor,
    date_clauses,
    is_prose,
    join_date_anchors,
    looks_like_record,
    norm,
    squash,
)
from unified_pipeline.core.two_digit_year import (
    TWO_DIGIT_YEAR_PIVOT,
    expand_two_digit_year,
)
from unified_pipeline.core.validators.grant_status_corrector import (
    _AWARDED_HEADING_RE,
    _PENDING_HEADING_RE,
)
from unified_pipeline.stage3b.fragment_merge import (
    SKIP_LABEL,
    SKIP_ORGANIZATION,
    fragment_text_in_parent,
    merge_skip_reason,
)
from unified_pipeline.stage4.coercion import (
    _SPAN_OPEN_END,
    DATE_RANGE_TAXONOMY_CODES,
    GRANT_EFFORT_TAXONOMY_PREFIX,
    IDENTIFIER_TAXONOMY_CODES,
    JOURNAL_LIST_TAXONOMY_CODES,
    _envelope_of_separate_spans,
    _span_source,
    _written_spans,
    find_single_closed_range,
)
from unified_pipeline.stage4.grounding import (
    YEAR_FIELDS,
    TextFacts,
    entry_holding_token,
    text_facts,
    tokens_not_in_own_text,
)
from unified_pipeline.stage4.owner_name import (
    OWNER_CONTACT_SOURCE_HEADER_FOOTER,
    OWNER_CONTACT_SOURCE_KEY,
)
from unified_pipeline.stage4.schemas import (
    FIELD_SCHEMA_CONFIG_PATH,
    FIELD_SCHEMAS,
    NUMBERED_FIELD_RE,
    STAGE4_BATCH_SIZE,
    STAGE4_RECORDS_KEY,
)
from unified_pipeline.stage6.dedup import (
    DEDUP_SHOWN_LABELS,
    DEDUP_SHOWN_TRACKED,
    _citation_identity_text,
    _dates_compatible,
    _different_rank,
    _part_numbers,
    _standalone_numerals,
    _trial_phases,
    _uncovered_letters,
)
from unified_pipeline.stage6.fan_out import (
    _FORMATTED_KEYS,
    _RENDERED_FIELDS,
    _TEXT_RENDERED_CODES,
    FANNED_OUT_FROM,
    LAST_STAGE4_RECORD,
    _is_blank,
    fan_out_multi_record_entries,
)
from unified_pipeline.stage6.formatting.dates import (
    EXTRA_SPAN_CODES,
    EXTRA_SPAN_KEYS,
    format_date_range,
)
from unified_pipeline.stage6.normalization.institutions import (
    _get_cleaned_institution_name,
)
from unified_pipeline.stage6.normalization.pii import (
    CAT_HOME_CONTACT,
    SCOPE_PERSONAL_AND_APPENDIX,
    WITHHOLD_POLICY,
    _pii_matches,
)
from unified_pipeline.stage6.normalization.publication import resolve_publication
from unified_pipeline.stage6.parsing import split_appointment_title
from unified_pipeline.stage6.parsing.dates import (
    _MONTH_NAME_TO_NUM,
    grant_end_year,
    year_at_or_after,
)
from unified_pipeline.stage6.pii_pass import PERSONAL_DATA_CODE
from unified_pipeline.stage6.record_dedup import RECORD_RULE_METRIC_PREFIX
from unified_pipeline.stage6.sections.positions import POSITION_TAXONOMY_CODES
from unified_pipeline.stage6.sections.research_support import (
    ANNUAL_COSTS_LABEL,
    AWARD_SOURCE_LABEL,
    DURATION_LABEL,
    PI_NAME_LABEL,
    PROJECT_TITLE_LABEL,
    SHARE_LABEL,
    TOTAL_AWARD_LABEL,
    TOTAL_REQUESTED_LABEL,
    YOUR_ROLE_LABEL,
    _is_person_name_capture,
)
from unified_pipeline.stage_5c_teaching_formatter import TEACHING_CODES
from unified_pipeline.stage_5d_citation_formatter import PUBLICATION_CODES
from unified_pipeline.stage_6_word_template import (
    RENDER_ROUTED_CODES,
    grant_status_rebucket_target,
    rendered_extraction_coverage,
)

from ..shared import (
    _LINE_SENTINEL,
    _NAME_WORD_RE,
    OWNER_SURNAME_MIN_CHARS,
    RENDER_TOKEN_MIN_COUNT,
    RENDER_TOKEN_OVERLAP,
    TABLE_ROW_JOINER,
    Haystack,
    SubpointText,
    _entry_pieces,
    _fields_entries,
    _FieldsEntry,
    _finding,
    _haystacks,
    _long_word_tokens,
    _magnitude_severity,
    _output_section_header,
    _owner_surname_words,
    _piece_in_template,
    normalise_hyphens,
    offered_as_subpoint,
)

# --------------------------------------------------------------------------
# Grant status vs the funding subsection the grant rendered under.

# Stage 4 extracts 'status' for M2A/M2B/M2C (#982), but only when the entry
# states one and the LLM fills it; `_entry_status` prefers that field and falls
# back to the labelled fragment in the raw entry text ("Status: Not funded").
_STATUS_LABEL_RE = re.compile(r"status\s*[:\-]\s*([^|\n]+)", re.IGNORECASE)


# The funding subsection headers stage 6 renders grant tables beneath.
_FUNDING_SECTIONS = (
    ("M2A", "current research funding"),
    ("M2B", "past (completed) funding"),
    ("M2C", "pending funding"),
)


# Segment boundaries that are not themselves funding headers but still close
# a funding section. `_output_section_header` only recognises a lettered
# "X. " prefix or an ALL-CAPS paragraph; the M2D heading `_fill_patents`
# writes into the template (stage_6_word_template.py's generate() calls
# `_fill_patents` immediately after `_fill_research_support`, so M2D always
# sits directly after M2A/B/C in render order) is Title-Case ("Patents &
# Inventions") and matches neither, so it used to fall through and keep
# accumulating into whichever funding bucket was still open -- the M2C
# haystack absorbed the entire patents section on every corpus CV that had
# one (#492). Normalised exactly like `_FUNDING_SECTIONS` titles are
# compared (`norm`, trailing colon stripped).
_FUNDING_BOUNDARY_TITLES = frozenset({
    "patents & inventions",
})


def _entry_status(entry: dict) -> str | None:
    """The entry's grant status: the stage-4 field when the vocabulary
    `grant_status_rebucket_target` (what `lint_bucket_status` judges by)
    recognises it, else the labelled fragment in the raw text. Stage 4 has no
    response schema, so a stray value must not mask a status the text carries
    (#720)."""
    status = (entry.get("extracted_fields") or {}).get("status")
    if status and grant_status_rebucket_target(str(status))[0] is not None:
        return str(status)
    match = _STATUS_LABEL_RE.search(str(entry.get("text", "")))
    return match.group(1).strip() if match else None


def _is_unfilled_placeholder(text: str) -> bool:
    """True for a block holding only template labels and N/A: the Current
    Research Funding placeholder stage 6 keeps when that heading has no
    grants (#1942). Its labels ("Project title", "Annual direct costs") are
    every grant's labels, so in a haystack they would vouch for any grant
    written in the WCM template's own shape."""
    lines = [line for line in str(text).split("\n") if line.strip()]
    return bool(lines) and all(is_template_label_line(line) or is_unanswered_prompt(line)
                               for line in lines)


def _funding_haystacks(blocks: list[tuple[str, str]]) -> dict[str, Haystack]:
    """Per-bucket Haystack of everything rendered under each of stage 6's
    funding subsection headers, less any unfilled placeholder."""
    segments: dict[str, list[tuple[str, str]]] = {c: [] for c, _ in _FUNDING_SECTIONS}
    current = None
    for kind, text in blocks:
        stripped = str(text).strip()
        if kind == "p":
            normed = norm(stripped).rstrip(":")
            code = next((c for c, title in _FUNDING_SECTIONS if normed == title), None)
            if code:
                current = code
                continue
            if normed in _FUNDING_BOUNDARY_TITLES or _output_section_header(stripped):
                current = None
                continue
        if current and not _is_unfilled_placeholder(text):
            segments[current].append((kind, text))
    return {code: _haystacks(seg) for code, seg in segments.items()}


def lint_bucket_status(stage4: dict, blocks: list[tuple[str, str]]) -> list[dict]:
    """Grant status (extracted field, else the 'Status:' label in the raw
    entry text) vs the funding subsection the grant actually rendered under.
    Stage 6 rebuckets mis-bucketed grants at render time (#214), so the
    stage-4 code alone proves nothing; a WARN here means the rendered
    document files the grant under the wrong funding heading, or lost it."""
    titles = dict(_FUNDING_SECTIONS)
    rendered = _funding_haystacks(blocks)
    shared = _shared_entry_pieces(stage4.get("entries", []))
    findings = []
    for e in stage4.get("entries", []):
        code = e.get("taxonomy_code")
        if code not in ("M2A", "M2B", "M2C"):
            continue
        status = _entry_status(e)
        target, _note = grant_status_rebucket_target(status or "")
        if not target or target == code:
            continue
        verdicts = {bucket: _entry_rendered(e.get("text"), h.text, h.tokens, shared)
                    for bucket, h in rendered.items()}
        if verdicts[target]:
            continue  # stage 6 rebucketed it correctly
        if all(v is None for v in verdicts.values()):
            continue  # too short to locate in the output either way
        hits = [b for b, v in verdicts.items() if v]
        where = (f"it rendered under {hits[0]} ('{titles[hits[0]]}')" if hits
                 else "the entry is under no funding heading at all")
        findings.append(_finding(
            "bucket_status", "WARN",
            f"entry {e.get('element_idx_start')}: status '{status}' implies "
            f"{target} ('{titles[target]}') but {where}",
            [str(e.get("text", ""))[:120]]))
    return findings


# --------------------------------------------------------------------------
# Field extraction that covered almost none of a big entry.

# Lint 4: an entry this big, with this many record-like lines, extracting
# under this coverage is a mass-loss smell, not LLM wobble.
#
# Owner: the doctor's under_extraction lint; provenance and any re-derivation
# are tracked at #721. Derivation: hand-set, not measured. All three values
# date from the doctor's first commit (823ef4b7, 2026-07-02), tuned against
# real CVs during the 89HQVQ forensic (#208-#213) to keep false positives near
# zero; no distribution was recorded. The one check since: the 2026-07-09
# sweep (docs/analysis/doctor-sweep-results-2026-07-09.md) fired on 2 of 12
# distinct CVs, both verified real losses (2 TP / 0 FP). The 2Q1_ZQ honors
# mega-entry at 19% coverage (#229) is the reference true positive. Re-derive
# against a labelled corpus before changing any of the three.
UNDER_EXTRACTION_MAX_PCT = 40.0
UNDER_EXTRACTION_MIN_CHARS = 800
UNDER_EXTRACTION_MIN_RECORDS = 2


# looks_like_record only sees pipe/tab rows; fused award/honor lines are
# plain newline lines carrying a leading or trailing year ("2020 AECT ...",
# "... August 2025.") — the 2Q1_ZQ honors mega-entry (19% coverage) was
# invisible without counting them (#229).
_YEAR_EDGE_LINE_RE = re.compile(
    r"^\s*(?:19|20)\d{2}\b|\b(?:19|20)\d{2}\s*[.)]?\s*$")


def _not_offered_as_subpoints(text: str, subpoints: SubpointText | None,
                              element_idx: object) -> str:
    """`text` less the lines that reach the reader as a tracked-deleted
    sub-point of entry `element_idx` (`offered_as_subpoint`, #1205): those
    are delivered for review, not lost."""
    if subpoints is None or not subpoints.text:
        return text
    return "\n".join(line for line in text.split("\n")
                     if not offered_as_subpoint(line, subpoints, element_idx))


def lint_under_extraction(stage4: dict, subpoints: SubpointText | None = None) -> list[dict]:
    """Large multi-record entries whose stage-4 field extraction covered
    almost none of the text: the rest of the records silently vanish.

    `subpoints` (optional: the rendered docx's sub-points) takes out of the
    entry the lines a tracked-deleted sub-point of its own delivers for
    review (#1205), before its size and record lines are counted: an
    appointment whose duties are its sub-point is not flagged for them."""
    findings = []
    for e in stage4.get("entries", []):
        if e.get("element_type") in ("header", "break"):
            continue
        # The coverage stage 6 acts on: stage 4's records fanned out first,
        # so records no renderer writes don't count as extracted (#1299).
        rendered = fan_out_multi_record_entries(
            [e], FIELD_SCHEMAS, records_key=STAGE4_RECORDS_KEY)[-1]
        pct = (rendered_extraction_coverage(rendered) or {}).get("extraction_coverage_percent")
        if pct is None or pct >= UNDER_EXTRACTION_MAX_PCT:
            continue
        text = _not_offered_as_subpoints(str(e.get("text", "")), subpoints,
                                         e.get("element_idx_start"))
        if len(text) <= UNDER_EXTRACTION_MIN_CHARS:
            continue
        records = sum(
            1 for line in text.split("\n")
            if looks_like_record(line)
            or (len(line.strip()) >= SUBSTANTIVE_LINE_CHARS
                and _YEAR_EDGE_LINE_RE.search(line)))
        if records < UNDER_EXTRACTION_MIN_RECORDS:
            continue
        findings.append(_finding(
            "under_extraction", "WARN",
            f"entry {e.get('element_idx_start')}: extraction coverage {pct}% "
            f"on a {len(text)}-char entry with {records} record-like lines",
            [text[:120]]))
    return findings


# --------------------------------------------------------------------------
# 3b classifications that reached no part of the output.
#
# The threshold is the measured p75 of entries-lost-per-run over the
# 73 scored runs of the 2026-07-25 batch -- the same measurement as
# the render magnitudes. WARN means this run sits in the corpus's
# worst quartile, not that the lint fired at all (#438).
# Owner: the doctor's classified_unrendered lint; provenance tracked at #721.
CLASSIFIED_UNRENDERED_WARN_ENTRIES = 2


def _shared_entry_pieces(entries: list[dict]) -> frozenset:
    """Pieces that occur in more than one entry of the same document: the
    boilerplate ('Department of Medicine', a repeated institution line) that
    surfaces verbatim in the output for reasons unrelated to any one entry
    (#744). "More than one" counts entries with DIFFERENT text: two entries
    with identical text are one record listed twice (stage 4 dedups them into
    the one rendered record), and that record's own text is real content, not
    boilerplate."""
    texts_by_piece: dict[str, set] = {}
    for e in entries:
        squashed = squash(e.get("text"))
        for piece in _entry_pieces(e.get("text")):
            texts_by_piece.setdefault(piece, set()).add(squashed)
    return frozenset(p for p, texts in texts_by_piece.items() if len(texts) > 1)


def _only_boilerplate_hit(text: str | None, pieces: list[str],
                          distinctive: list[str], haystack: str) -> bool:
    """True when the entry's verbatim hit in the output is boilerplate and
    nothing else: it has no distinctive piece, a boilerplate piece found in
    the haystack, and no fragment too short to be a piece (a short value such
    as the phone number after an 'Office telephone:' label is content this
    check cannot see, so the entry stays unverifiable rather than lost)."""
    if distinctive or not any(p in haystack for p in pieces):
        return False
    return sum(1 for f in entry_fragments(text) if squash(f)) == len(pieces)


def _entry_rendered(text: str | None, haystack: str, haystack_tokens: set,
                    shared_pieces: frozenset = frozenset()) -> bool | None:
    """Whether an entry's text surfaces in the output: verbatim piece
    containment first, then distinctive-token overlap over the whole text and
    each fragment (stages 4-6 re-render entries from extracted fields, so no
    verbatim piece survives the 5c/5d formatters, and stage 6 keeps the
    title/institution fields while dropping long narratives). None = too
    short to verify either way.

    A piece that is boilerplate does not count as containment evidence: one in
    `shared_pieces` (see `_shared_entry_pieces`) or one present in the pristine
    WCM template (#744). An entry whose ONLY evidence was such a hit is
    verifiable-and-unmatched (False); see `_only_boilerplate_hit`.
    """
    pieces = _entry_pieces(text)
    distinctive = [p for p in pieces
                   if p not in shared_pieces and not _piece_in_template(p)]
    if any(piece in haystack for piece in distinctive):
        return True
    # Seeded False, not bool(pieces): a short label-prefixed entry ("Email:
    # x@y.org") produces a piece but every chunk below falls under
    # RENDER_TOKEN_MIN_COUNT long-word tokens, so the loop never runs and
    # this used to fall through to a hard False (definitively unrendered)
    # instead of None (too short to verify). Matches _record_rendered's
    # sibling pattern in render.py, which never sets verifiable from pieces
    # alone (#537). The one exception is an entry whose only evidence was a
    # boilerplate hit (#744): that hit is what made it look rendered.
    verifiable = _only_boilerplate_hit(text, pieces, distinctive, haystack)
    for chunk in [str(text or "")] + entry_fragments(text):
        tokens = _long_word_tokens(chunk)
        if len(tokens) < RENDER_TOKEN_MIN_COUNT:
            continue
        verifiable = True
        if len(tokens & haystack_tokens) / len(tokens) >= RENDER_TOKEN_OVERLAP:
            return True
    return False if verifiable else None


#: Codes `lint_classified_unrendered` does not judge; see its docstring.
_CLASSIFIED_UNRENDERED_SKIP_CODES = frozenset({"T", "M1"})

#: A stage-4 record judges an entry rendered (#890) only from at least this
#: many CONTENT values -- non-empty string fields that are not dates. Stage 6
#: writes an entry from its extracted fields, so a field-parsed table row, a
#: 5c/5d-reformatted citation and a stage-5 abbreviation expansion keep the
#: content and lose the raw tokens the overlap test counts. Two, not one: a
#: record whose only content value is a label ("program_name") is exactly the
#: #1092 shape -- the detail was lost and one hit proves nothing -- so fewer
#: than two falls through to the token test.
RENDERED_FIELDS_MIN_VALUES = 2
#: More than this fraction of an entry's content values must sit on ONE rendered
#: line. A majority, not "two of them": an authors-only line ("1. Doe J, Roe K.
#: 2020.") carries one of a citation's authors/title/book/publisher, and the
#: rest is lost. Dates never count, either way: "07/1987-07/1994" alone is a
#: date column, not the entry it belonged to.
RENDERED_FIELDS_MAJORITY = 0.5
#: A value this long (squashed) matches as a substring and is the only kind
#: `Stage4Evidence.shared_values` and the template filter judge; a shorter one
#: ("MA", "Ohio") matches on word/cell boundaries only, since raw containment
#: finds "ma" inside "pharmacology".
RENDERED_FIELDS_MIN_VALUE_CHARS = 6
#: Stage-4 fields whose value is a category label, not a piece of the entry,
#: and that no section writes: S9's `media_type` ("News Broadcast/Online
#: News") is in no `stage6.fan_out._RENDERED_FIELDS` set and on no rendered
#: line (web225 S9), so counting it lets one unwritten label outvote the title
#: and venue that DID render. Dropped from the content values, never from the
#: record: what is left must still be a majority on one line. Pinned against
#: the renderer's field sets by `test_category_fields_are_written_by_no_section`.
UNWRITTEN_CATEGORY_FIELDS = frozenset({"media_type"})

#: The colon-less opener of the policy's home-address/phone row. A source line
#: reads "Home Phone (914) ..." with no colon, so `_pii_matches` (whose label
#: rows end in a colon) cannot see it, yet `_fill_personal_data` withholds
#: home contact unconditionally at write time (#821). Built from the policy
#: row itself so the two cannot name different labels.
_HOME_CONTACT_LABEL_RE = re.compile(
    "|".join(f"(?:{rule.label})" for rule in WITHHOLD_POLICY
             if rule.category == CAT_HOME_CONTACT and rule.label),
    re.X | re.I)


class Stage4Evidence(NamedTuple):
    """What `lint_classified_unrendered` reads from stage 4: each record by
    its `(element_idx_start, element_idx_end)` span -- the start alone is not
    unique (43 records of one batch-3 CV share one); a span two records share
    is dropped, not guessed -- and the field values (squashed) that occur in more
    than one record -- boilerplate ("Weill Cornell Medicine", "New York")
    that surfaces in the output for reasons unrelated to any one entry, the
    field-level twin of `_shared_entry_pieces` (#744). Only values of
    RENDERED_FIELDS_MIN_VALUE_CHARS or more: a date range's years are shared
    by many records and are still evidence beside a distinctive value."""
    records: dict
    shared_values: frozenset
    #: span -> {squashed stage-4 `institution` -> squashed name stage 6 writes
    #: for it} (`_get_cleaned_institution_name`, from the stage-5b artifact).
    #: Stage 5b turns "Depts. Neurology, U. of Iowa" into "Departments of
    #: Neurology, University of Iowa ...", after which the raw string is on
    #: no rendered line (web196 C).
    institution_names: dict


def _span(entry: dict) -> tuple:
    """The key a stage-3b entry and its stage-4 record share."""
    return (entry.get("element_idx_start"), entry.get("element_idx_end"))


def _record_values(record: dict) -> set[str]:
    """The record's distinct, squashed, non-empty extracted string values."""
    return {squash(v) for v in _nonempty_field_values(
        record.get("extracted_fields") or {})} - {""}


def _institution_names(stage5b: dict | None) -> dict:
    """{span: {squashed raw institution: squashed name stage 6 writes}} for the
    stage-5b records that carry a name. A span two 5b records share is dropped,
    as in `_stage4_evidence`."""
    entries = (stage5b or {}).get("entries", [])
    span_counts = Counter(_span(e) for e in entries)
    names = {}
    for e in entries:
        fields = e.get("extracted_fields")
        raw = squash(fields.get("institution")) if isinstance(fields, dict) else ""
        written = squash(_get_cleaned_institution_name(e))
        if span_counts[_span(e)] == 1 and written:
            names[_span(e)] = {raw: written}
    return names


def _stage4_evidence(stage4: dict | None,
                     stage5b: dict | None = None) -> Stage4Evidence | None:
    """Index stage 4 for the field-value test; None when stage 4 is absent,
    which keeps the pre-#890 behaviour exactly. `stage5b` (optional) adds the
    institution names stage 6 writes in place of stage 4's raw ones."""
    if not stage4:
        return None
    entries = stage4.get("entries", [])
    span_counts = Counter(_span(e) for e in entries)
    # A span two records share cannot say which one a stage-3b entry is: no
    # record, so no field evidence, rather than whichever came last.
    records = {_span(e): e for e in entries if span_counts[_span(e)] == 1}
    counts = Counter(v for r in entries for v in _record_values(r)
                     if len(v) >= RENDERED_FIELDS_MIN_VALUE_CHARS)
    return Stage4Evidence(records, frozenset(v for v, n in counts.items() if n > 1),
                          _institution_names(stage5b))


def _value_on_line(value: str, line: str) -> bool:
    """Whether a squashed field value is on a squashed rendered line. A value
    under RENDERED_FIELDS_MIN_VALUE_CHARS ("MA", "M.D.") must sit on a
    word/cell boundary; a longer one is distinctive enough to match as a
    substring."""
    if len(value) >= RENDERED_FIELDS_MIN_VALUE_CHARS:
        return value in line
    return re.search(rf"(?<![a-z0-9]){re.escape(value)}(?![a-z0-9])", line) is not None


def _content_values(record: dict, evidence: Stage4Evidence) -> set[str]:
    """The record's squashed values that say WHAT the entry is: not a date
    ("1987-07", "May 2019 - Present"), not boilerplate shared with other
    records, not a scaffolding phrase of the output template."""
    fields = {k: v for k, v in (record.get("extracted_fields") or {}).items()
              if k not in UNWRITTEN_CATEGORY_FIELDS}
    raw = _nonempty_field_values(fields)
    values = {squash(v) for v in raw if not _is_date_only_text(v)} - {""}
    return {v for v in values - evidence.shared_values
            if len(v) < RENDERED_FIELDS_MIN_VALUE_CHARS or not _piece_in_template(v)}


def _fields_rendered(entry: dict, lines: list[str], evidence: Stage4Evidence) -> bool:
    """Whether the entry's stage-4 record was extracted successfully and ONE
    rendered line (a paragraph, or a table row joined across its cells --
    `_table_lines`) carries a majority of its content values (#890).
    Co-location is the point: a state name can turn up on any line of the
    document, but a record's title and its book on the same line is that
    record. False also when the record has too few content values to judge.
    An institution value counts as on a line when the name stage 5b gave it
    is (`Stage4Evidence.institution_names`), unless that name is boilerplate
    shared across records."""
    span = _span(entry)
    record = evidence.records.get(span)
    if not record or not record.get("extraction_success"):
        return False
    values = _content_values(record, evidence)
    if len(values) < RENDERED_FIELDS_MIN_VALUES:
        return False
    names = {raw: written
             for raw, written in evidence.institution_names.get(span, {}).items()
             if written not in evidence.shared_values}

    def on_line(value: str, line: str) -> bool:
        return (_value_on_line(value, line)
                or (value in names and _value_on_line(names[value], line)))

    return any(sum(1 for v in values if on_line(v, line))
               > RENDERED_FIELDS_MAJORITY * len(values) for line in lines)


#: A letter or digit run of a squashed rendered line.
_LINE_RUN_RE = re.compile(r"[a-z]+|\d+")

#: Entry words (5+ letters) a one-value record's line may lack and still be
#: its rendering: one, a role or label word its section heading carries
#: ("reviewer" under "Journal Reviewing"). Two would clear the #1092 shape,
#: a label whose few-word detail ("Over 100 procedures performed") was lost.
SOLE_VALUE_MAX_MISSING_TOKENS = 1


def _sole_value_rendered(entry: dict, lines: list[str],
                         evidence: Stage4Evidence) -> bool:
    """Whether a record with ONE value outside its date fields -- too few for
    `_fields_rendered` -- still rendered: a line made only of the entry's own
    text (every letter and digit run of it is in the entry) carries the
    value, and lacks at most `SOLE_VALUE_MAX_MISSING_TOKENS` of the entry's
    words. The value may be one other records share: the line is this
    entry's.
    EBYSBC OTBUCZ Q4D 110, a role cell then a journal and its years, renders
    as the reviewing table's "<journal> | <year>-Present" row, missing only
    the role word "reviewer", which the section heading says; the journal is
    also one its citations name. A label whose detail was dropped (#1092)
    leaves two or more of the entry's words missing."""
    record = evidence.records.get(_span(entry))
    if not record or not record.get("extraction_success"):
        return False
    fields = {k: v for k, v in (record.get("extracted_fields") or {}).items()
              if k not in UNWRITTEN_CATEGORY_FIELDS and not _DATE_NAMED_KEY_RE.search(k)}
    values = {squash(v) for v in _nonempty_field_values(fields)
              if not _is_date_only_text(v)} - {""}
    if len(values) != 1:
        return False
    value = next(iter(values))
    text = str(entry.get("text") or "")
    own, tokens = squash(text), _long_word_tokens(text)
    return any(_value_on_line(value, line)
               and all(run in own for run in _LINE_RUN_RE.findall(line))
               and sum(1 for t in tokens if t not in line) <= SOLE_VALUE_MAX_MISSING_TOKENS
               for line in lines)


def _personal_data_withheld(entry: dict) -> bool:
    """A Personal Data ('A') entry that carries a value the withhold policy
    removes at render time (date of birth, marital status, home contact):
    stage 6 renders that entry's remainder from named fields into a fixed
    table, so an absent entry here is withheld on purpose, not lost (#890,
    #820/#821). Stage 6 records the withheld items only as the docx notice and
    comment, never per entry, so the doctor re-asks the policy itself.
    Judgement call: ANY policy hit excludes the entry, not only an entry whose
    whole text is policy-covered -- the 'Name, address, Home Phone' block is
    partly withheld by design and its name rendering elsewhere is not visible
    to a text-overlap test."""
    if entry.get("taxonomy_code") != PERSONAL_DATA_CODE:
        return False
    text = str(entry.get("text") or "")
    return bool(_pii_matches(text, SCOPE_PERSONAL_AND_APPENDIX)
                or _HOME_CONTACT_LABEL_RE.search(text))


def _classified_entry_rendered(entry: dict, haystacks: Haystack, lines: list[str],
                               shared: frozenset,
                               evidence: Stage4Evidence | None) -> bool | None:
    """`_entry_rendered`'s verdict for a stage-3b entry, widened by what stage 4
    knows: None (not judged) for a policy-withheld Personal Data entry, True
    when its extracted field values surfaced (#890), or its one value did
    with nothing worth a verdict missing (`_sole_value_rendered`)."""
    if _personal_data_withheld(entry):
        return None
    if evidence is not None and (_fields_rendered(entry, lines, evidence)
                                 or _sole_value_rendered(entry, lines, evidence)):
        return True
    return _entry_rendered(entry.get("text"), haystacks.text, haystacks.tokens, shared)


def lint_classified_unrendered(stage3b: dict,
                               blocks: list[tuple[str, str]],
                               stage4: dict | None = None,
                               stage5b: dict | None = None) -> list[dict]:
    """Taxonomy codes classified at 3b none of whose entries appear anywhere
    in the stage-6 output (paragraphs or tables). Skipped: 'T' (appendix
    catch-all) and 'M1', which stage 6 never renders verbatim when a research
    summary rendered -- the summary paraphrases it, by design -- and routes to
    the Appendix, where this lint does see it, when none did (YTPMZK's 2 M1
    entries were flagged on every doctor run).

    `stage4` (optional; absent keeps the old behaviour) lets an entry count as
    rendered when its extracted field values did, and lets a Personal Data
    entry the withhold policy removes stay out of the verdict (#890).
    `stage5b` (optional, read only beside `stage4`) supplies the institution
    names stage 6 writes in place of stage 4's abbreviated ones."""
    h = _haystacks(blocks)
    shared = _shared_entry_pieces(stage3b.get("entries", []))
    evidence = _stage4_evidence(stage4, stage5b)
    lines = h.text.split(_LINE_SENTINEL)
    by_code: dict[str, list[dict]] = {}
    for e in stage3b.get("entries", []):
        if e.get("element_type") in ("header", "break"):
            continue
        code = e.get("taxonomy_code")
        if not code or code in _CLASSIFIED_UNRENDERED_SKIP_CODES:
            continue
        by_code.setdefault(code, []).append(e)

    findings = []
    lost_codes = []
    lost = 0
    for code in sorted(by_code):
        entries = by_code[code]
        verdicts = [(_classified_entry_rendered(e, h, lines, shared, evidence), e)
                    for e in entries]
        verifiable = [(v, e) for v, e in verdicts if v is not None]
        if not verifiable or any(v for v, _ in verifiable):
            continue
        findings.append(_finding(
            "classified_unrendered", "INFO",
            f"taxonomy code {code}: none of its {len(entries)} classified "
            f"entries appear in the output document",
            [str(e.get("text", ""))[:80] for _, e in verifiable[:3]]))
        lost_codes.append(code)
        lost += len(entries)
    if not findings:
        return findings
    # As with missed_headers, the magnitude that matters is how much of the
    # document went missing across all codes, not that one code did (#438).
    # Exactly one finding carries that run-level severity (#719): the lone
    # per-code finding when one code was lost, else a run-level finding ahead
    # of per-code INFO evidence -- a code that lost one entry must not read
    # WARN because a different code on the same run lost several.
    severity = _magnitude_severity(lost, CLASSIFIED_UNRENDERED_WARN_ENTRIES)
    if len(findings) == 1:
        findings[0]["severity"] = severity
        return findings
    return [_finding(
        "classified_unrendered", severity,
        f"{lost} classified entries across {len(findings)} taxonomy codes "
        f"appear nowhere in the output document",
        [f"taxonomy code {code}" for code in lost_codes])] + findings


# --------------------------------------------------------------------------
# Taxonomy codes stage 3b can assign that stage 6 has no render route for.

# Codes a `_fill_*` method renders directly but that are not in
# RENDER_ROUTED_CODES: E/G/J match on the source heading rather than a
# taxonomy code (stage6/sections/passthrough.py), so they have no code
# dispatch to add them to. Their writers report back exactly which entry
# dicts they wrote (by object identity, not by code), which `generate()`
# uses to exclude those specific entries from the appendix a second time
# (#294, #260), so their entries do NOT duplicate. (N4 used to be a fourth
# member: it renders via mentoring.py but had never been added to
# RENDER_ROUTED_CODES, so it duplicated into the appendix -- fixed in #587 by
# routing it, which is why it is no longer exempted here.)
#
# This is itself a second, hand-maintained source of truth for stage-6
# routing (review on #588) -- a code silently added here without a real
# passthrough route would make this lint wrongly stay quiet about it.
# test_taxonomy_code_render_coverage.py's
# test_render_exceptions_still_wired_into_generate() is a cheap guard
# against the hook these three codes depend on being removed without
# updating this set; it can't prove a *new* addition is correct, only that
# the existing ones haven't silently gone stale.
_RENDERED_BUT_NOT_IN_RENDER_ROUTED_CODES = frozenset({'E', 'G', 'J'})


def unrouted_code_counts(stage3b: dict) -> dict[str, int]:
    """{taxonomy code: entry count} for every code classified at 3b that
    stage 6 has no render route for -- the doctor's `metrics` block (#816's
    `unrouted_code_entries`) reads this SAME dict rather than re-deriving
    which codes are unrouted a second way. Factored out of
    `lint_taxonomy_code_coverage`, which builds its findings from it."""
    by_code: dict[str, int] = {}
    for e in stage3b.get("entries", []):
        if e.get("element_type") in ("header", "break"):
            continue
        # Stage 6 renders a retired code under its live one (#291).
        code = live_taxonomy_code(e.get("taxonomy_code"))
        if not code or code == "T" or code == "M1":
            # M1 is normally routed; it only falls through when the Stage
            # 4.5 summary itself didn't render, a distinct, already-covered
            # case (#317). Flagging it here would false-positive the common
            # path.
            continue
        if code in RENDER_ROUTED_CODES or code in _RENDERED_BUT_NOT_IN_RENDER_ROUTED_CODES:
            continue
        by_code[code] = by_code.get(code, 0) + 1
    return by_code


def lint_taxonomy_code_coverage(stage3b: dict) -> list[dict]:
    """Entries classified into a taxonomy code stage 6 has no render route
    for at all -- they land in the Appendix by construction, regardless of
    confidence or content (#529, e.g. N2 "Institutional Training Grants and
    Mentored Trainee Grants").

    Distinct from lint_classified_unrendered just above: that lint asks
    whether an entry's text appears ANYWHERE in the rendered output, and
    appendix content passes that check (the text is there, just in the
    Appendix), so it cannot see this class -- #529's own investigation hit
    exactly that blind spot. This lint instead asks a structural question
    that needs no rendered document at all: does this code have a dispatch
    path in generate().

    #816: always INFO now -- it fired on 10 of 40 runs in the 2026-09-11
    batch reporting the same handful of known orphan codes (N1/N2/N3/M4A)
    every time, which is a routing-coverage METRIC (moved to the doctor's
    `metrics` block as `unrouted_code_entries`), not a per-run WARN."""
    by_code = unrouted_code_counts(stage3b)
    return [
        _finding(
            "taxonomy_code_coverage", "INFO",
            f"taxonomy code {code}: {count} entries classified but stage 6 "
            f"has no render route for this code -- routed to the Appendix "
            f"by construction, not by content or confidence",
            [code],
        )
        for code, count in sorted(by_code.items())
    ]


# --------------------------------------------------------------------------
# Stage 6 dedup drops that were not duplicates.

# A dropped entry this well contained (token-multiset-wise, #718) in the kept entry is a
# true duplicate; anything below carries content the kept entry lacks. On
# 2Q1_ZQ the one true duplicate scored 1.00 and the seven real losses
# 0.60-0.89 (#227).
# Owner: the doctor's dedup_drops lint; provenance tracked at #721.
DEDUP_SAFE_CONTAINMENT = 0.9
_DEDUP_TOKEN_RE = re.compile(r"[^\W_]+")


def _alphanumeric_tokens(text) -> Counter:
    """Alphanumeric (Unicode) token multiset for one string (lint 11 dedup-containment
    coverage). A Counter, not a set, so a dropped passage that repeats a
    word is not fully covered by a kept passage that says it once (#718)."""
    return Counter(_DEDUP_TOKEN_RE.findall(norm(text)))


# A dropped record that is fully token-covered by the kept entry passes the
# coverage check above whether it is a duplicate or a different record whose
# name is a sub-phrase of the kept one ("Optics" beside "European Optics",
# #666): the words alone cannot tell them apart. What can is the extracted name
# the two entries carry and what the page shows. Stage 6 writes only the name
# fields worth comparing into the decision (`_decision_fields`).
# An INFO finding listing this many drops stays readable; a WARN lists every
# drop, since each is a record the reader may have to restore (#666: one run's
# five lost yearly awards would crowd out the rest).
DEDUP_EVIDENCE_LIMIT = 6
#: Characters of each dropped and kept text a dedup evidence line quotes:
#: enough for the whole of a one-line record, since the review copy shows the
#: two side by side and the difference is often at the end ("4 hrs" vs "5 hrs").
#: The review copy marks a quote this long as cut (#1388).
DEDUP_TEXT_CHARS = 300
#: dedup_merged lists a drop `_drop_suspicion` reads as a duplicate when a
#: reader could not tell it from a separate record without seeing both: the
#: two are worded differently. On dev `500a02d6`, 7 verified HIGH losses still
#: dropped this way with no finding (an "ATLS" card beside "ATLS Instructor",
#: REIUOE-01). Not listed: Appendix page furniture, and a dropped text too
#: short to be a record.
_UNLISTED_DROP_CODE = "T"
DEDUP_LISTED_MIN_WORDS = 3


def _identity_conflicts(decision: Mapping) -> list[str]:
    """Normalised values the dropped entry filled under a name field the kept
    entry also filled with a different value. Empty when the decision carries
    no fields (a sidecar written before #666) or none conflict."""
    dropped = decision.get("dropped_fields") or {}
    kept = decision.get("kept_fields") or {}
    conflicts = []
    for key in dropped:
        if key not in kept:
            continue
        value = " ".join(_DEDUP_TOKEN_RE.findall(norm(dropped[key])))
        if value and value != " ".join(_DEDUP_TOKEN_RE.findall(norm(kept[key]))):
            conflicts.append(value)
    return conflicts


def _rendered_item_set(blocks: list[tuple[str, str]]) -> set[str]:
    """Every rendered paragraph and table cell or row, token-normalised."""
    items = set()
    for _kind, text in blocks:
        for line in text.split("\n"):
            items.add(" ".join(_DEDUP_TOKEN_RE.findall(norm(line))))
    return items


def _unrendered_identity(decision: Mapping, rendered_items: set[str]) -> str | None:
    """The first identity value the dropped entry carries that the kept entry
    does not, and that appears in the document as no paragraph or table cell
    of its own; None when the dropped record's name is on the page."""
    for value in _identity_conflicts(decision):
        if value not in rendered_items:
            return value
    return None


# What tells two occasions of one record apart, each read the way stage 6's
# dedup reads it where stage 6 has a reader (#666, EBYSBC E4). A series letter
# is read as a pair, not one text at a time (`_uncovered_letters`): it tells two
# records apart only beside another letter on the same word.
_OCCASION_MARKS = (("part", _part_numbers), ("phase", _trial_phases),
                   ("numeral", _standalone_numerals))


# A class label ("Class of 2031") names the cohort an award honours, not the
# year it was given, so two awards of one name differ when their classes do,
# and a year inside the label vouches for no award year (#666, YUYVIG
# LTTYWI-02: five of 28 yearly teaching awards dropped beside another class's).
_CLASS_YEAR_RE = re.compile(r"\bclass\s+of\s+((?:19|20)\d{2})\b", re.IGNORECASE)
_DASH = "-\u2013\u2014"
# A year that opens a range with no end year after the dash ("2031 - Board
# certified", "2031-present"), and a closed range's end year ("2020 - 2031").
_OPEN_RANGE_START_RE = re.compile(
    rf"\b((?:19|20)\d{{2}})\s*[{_DASH}](?!\s*(?:19|20)?\d{{2}}\b)")
_CLOSED_RANGE_END_RE = re.compile(rf"\b(?:19|20)\d{{2}}\s*[{_DASH}]\s*((?:19|20)\d{{2}})\b")


def _class_years(text: str) -> set[str]:
    return set(_CLASS_YEAR_RE.findall(text))


_BARE_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


def _reopened_years(dropped_text: str, kept_text: str) -> set[str]:
    """Years the dropped text opens a range at where the kept text only
    closes one: a certification renewed in 2031 and still current, beside
    the term that ended in 2031 (#666, YUYVIG HXBPCT-01). `_dates_compatible`
    reads the open start as a bare year inside the kept range. A kept text
    that also states the year on its own ("... 2031.") vouches for it."""
    kept_elsewhere = set(_BARE_YEAR_RE.findall(_CLOSED_RANGE_END_RE.sub(" ", kept_text)))
    return ((set(_OPEN_RANGE_START_RE.findall(dropped_text))
             & set(_CLOSED_RANGE_END_RE.findall(kept_text)))
            - set(_OPEN_RANGE_START_RE.findall(kept_text)) - kept_elsewhere)


def _occasion_apart(dropped_text: str, kept_text: str) -> str | None:
    """Why the dropped text names another occasion than the kept text: a
    date stated to the month or a year the kept text does not carry, another
    class label or a year it carries only inside one, a range left open where
    the kept one closes, or a part, phase, numeral or series letter it lacks.
    None when nothing tells them apart.

    The same predicate stage 6 now refuses a drop on (`_dates_compatible`,
    `_part_numbers`, `_trial_phases`), re-checked here because a sidecar may
    predate it and a record-rule or non-date-aware code skips it (DPEHSZ-01,
    KDAZOM-03, XWNZWW-03)."""
    if not _dates_compatible(dropped_text, kept_text):
        return "a date the kept entry does not carry"
    classes = _class_years(dropped_text) ^ _class_years(kept_text)
    if classes:
        return f"class of {', '.join(sorted(classes))} on one entry only"
    if not _dates_compatible(_CLASS_YEAR_RE.sub(" ", dropped_text),
                             _CLASS_YEAR_RE.sub(" ", kept_text)):
        return "a year the kept entry carries only as a class"
    reopened = _reopened_years(dropped_text, kept_text)
    if reopened:
        return f"a range open from {', '.join(sorted(reopened))} where the kept one ends"
    for mark, read in _OCCASION_MARKS:
        missing = read(dropped_text) - read(kept_text)
        if missing:
            return f"{mark} {', '.join(sorted(missing))} the kept entry lacks"
    letters = _uncovered_letters(dropped_text, kept_text)
    if letters:
        return f"letter {', '.join(sorted(letters))} the kept entry lacks"
    return None


def _entry_index_by_text(stage_5d: Mapping | None) -> dict[str, object]:
    """Whitespace-folded entry text -> its element_idx_start, for the texts
    exactly one entry carries. A dedup decision records the dropped TEXT and no
    index, so this is how a finding names the entry it is about."""
    if not stage_5d:
        return {}
    by_text: dict[str, list[object]] = {}
    for entry in _fields_entries(stage_5d):
        for text in (entry.text, entry.fields.get("formatted_citation")):
            if isinstance(text, str) and text.strip():
                by_text.setdefault(" ".join(text.split()), []).append(entry.element_idx)
    return {text: indices[0] for text, indices in by_text.items()
            if len(set(map(str, indices))) == 1}


def _drop_evidence(decision: Mapping, index_by_text: Mapping[str, object],
                   detail: str, entries: list[object] | None = None) -> str:
    """One evidence line for a drop, led by `entry N` when the dropped text
    names exactly one entry, or by every entry in `entries` when it does not,
    so the precision harness and the review copy can locate it."""
    dropped = str(decision.get("dropped_text", ""))
    index = index_by_text.get(" ".join(dropped.split()))
    if index is None and entries:
        index = ", ".join(map(str, entries))
    prefix = f"entry {index}: " if index is not None else ""
    return (f"{prefix}{decision.get('code', '?')} ({detail}): "
            f"dropped '{dropped[:DEDUP_TEXT_CHARS]}' vs kept "
            f"'{str(decision.get('kept_text', ''))[:DEDUP_TEXT_CHARS]}'")


def _named_apart(decision: Mapping, rendered_items: set[str] | None) -> bool:
    """INFO test (#666): the dropped entry's name differs from the kept one's,
    and either that name is no cell of its own on the page, or the two names
    carry different rank or qualifier words (stage 6's `_different_rank`:
    "Assistant Professor" beside "Clinical Assistant Professor", SEKQUI-01;
    an "Outreach" award beside the plain one, NDXXAD-01), which tells two
    records apart even when the dropped name renders for another year."""
    if _different_rank(decision.get("code"), decision.get("dropped_fields") or {},
                       decision.get("kept_fields") or {}):
        return True
    return rendered_items is not None and bool(_unrendered_identity(decision, rendered_items))


# Words two extracted names may differ by and still be one name ("The Example
# Journal" beside "Example Journal"), and a parenthetical, which is most often
# an acronym ("Example Society (ES)").
_NAME_FILLER_WORDS = frozenset({"a", "an", "and", "at", "for", "in", "of", "on", "the", "to"})
_PARENTHETICAL_RE = re.compile(r"\([^)]*\)")
#: The name field of a code whose entry is a bare name, so a dropped entry
#: without the field is named by its text (a journal list, YUYVIG WPJHYT-03).
_BARE_NAME_FIELD = "journal_name"


def _name_words(name: str) -> list[str]:
    """The words of an extracted name that tell it from another, in order,
    a parenthetical and filler words left out."""
    words = _DEDUP_TOKEN_RE.findall(norm(_PARENTHETICAL_RE.sub(" ", name)))
    return [word for word in words if word not in _NAME_FILLER_WORDS]


def _same_word(word: str, other: str) -> bool:
    """One word, or one the start of the other: an abbreviation ("Prof" for
    "Professor") or a plural ("Committees" beside "Committee")."""
    return word.startswith(other) or other.startswith(word)


def _words_lacking(words: list[str], other: list[str]) -> set[str]:
    """Words of `words` that no word of `other` matches (`_same_word`)."""
    return {word for word in words if not any(_same_word(word, o) for o in other)}


def _inserts_a_word(dropped: list[str], kept: list[str]) -> bool:
    """The kept name holds every dropped word with a word of its own between
    two of them, not at either end: "Example Operations Committee" beside
    "Example Committee" is a narrower body (YUYVIG BLBVPD-04), where
    "Example Society, Example Chapter" extends the same name. Each dropped word is read where it first occurs, so a kept name
    that repeats the dropped one later ("X, formerly Y") inserts nothing."""
    positions = [next((i for i, other in enumerate(kept) if _same_word(word, other)), None)
                 for word in dropped]
    if not positions or None in positions:
        return False
    return any(_words_lacking([word], dropped)
               for word in kept[min(positions) + 1:max(positions)])


def _name_pairs(decision: Mapping) -> list[tuple[str, str, str]]:
    """(field, dropped name, kept name) for each name field both entries
    fill. A bare-name code's dropped entry without the field is named by its
    text when the text is words of the kept name ("Cell" beside "Cancer
    Cell"); a text sharing none is a stray fragment ("Reviewer"), no name."""
    dropped = dict(decision.get("dropped_fields") or {})
    kept = decision.get("kept_fields") or {}
    text = str(decision.get("dropped_text") or "")
    if (_BARE_NAME_FIELD in kept and not dropped.get(_BARE_NAME_FIELD)
            and _name_words(text)
            and not _words_lacking(_name_words(text), _name_words(str(kept[_BARE_NAME_FIELD])))):
        dropped[_BARE_NAME_FIELD] = text
    return [(key, str(dropped[key]), str(kept[key]))
            for key in dropped if key in kept and str(dropped[key]).strip()]


def _distinct_name(decision: Mapping, rendered_items: set[str] | None) -> str | None:
    """The field whose dropped value names another record than the kept
    one, and that is not on the page as an item of its own: two names each
    carrying a word the other lacks (another department, another award,
    YUYVIG OKRTPJ-01, IZABPD-06), a word inserted inside the dropped name
    (a text drop only: a record rule matched the two on purpose despite
    rewording), or another bare journal name (WPJHYT-03). None otherwise."""
    field_matched = str(decision.get("metric", "")).startswith(RECORD_RULE_METRIC_PREFIX)
    for key, dropped_name, kept_name in _name_pairs(decision):
        dropped, kept = _name_words(dropped_name), _name_words(kept_name)
        if key == _BARE_NAME_FIELD:
            apart = set(dropped) != set(kept)
        else:
            apart = ((_words_lacking(dropped, kept) and _words_lacking(kept, dropped))
                     or (not field_matched and _inserts_a_word(dropped, kept)))
        on_page = (rendered_items is not None
                   and " ".join(_DEDUP_TOKEN_RE.findall(norm(dropped_name))) in rendered_items)
        if apart and not on_page and (key != _BARE_NAME_FIELD or rendered_items is not None):
            return key
    return None


#: Fields that tell two deliveries of one talk apart when its title, venue
#: and year match (YUYVIG LTTYWI-01: one talk given in three cities in 2006).
_DELIVERY_FIELDS = ("date", "location")
_CITATION_METRIC_PREFIX = "citation_"


#: The two texts stage 6 writes for a citation drop (`_citation_identity_text`):
#: the formatted citation for a `citation` match, title and year for the rest.
_CITATION_IDENTITY_KINDS = ("citation", "title_journal_year")


def _citation_copies(stage_5d: Mapping | None) -> dict[tuple[str, str], list[_FieldsEntry]]:
    """(code, identity text) -> the stage-5d entries carrying it, so a
    citation drop is checked against every copy it matched, not only the two
    the decision quotes."""
    copies: dict[tuple[str, str], list[_FieldsEntry]] = {}
    if not stage_5d:
        return copies
    for raw, entry in zip(stage_5d.get("entries", []), _fields_entries(stage_5d),
                          strict=True):
        pub = resolve_publication(raw)
        for text in {_citation_identity_text(kind, pub) for kind in _CITATION_IDENTITY_KINDS}:
            copies.setdefault((entry.code, text), []).append(entry)
    return copies


def _deliveries_apart(decision: Mapping, copies: Mapping[tuple[str, str], list[_FieldsEntry]]) -> list[object]:
    """The entries a citation drop matched on, when they state different
    dates or places, so they are deliveries of one talk, not one record
    listed twice. Empty for a non-citation drop or copies that agree."""
    if not str(decision.get("metric", "")).startswith(_CITATION_METRIC_PREFIX):
        return []
    group = copies.get((decision.get("code"), decision.get("dropped_text")), [])
    for key in _DELIVERY_FIELDS:
        values = {" ".join(_DEDUP_TOKEN_RE.findall(norm(e.fields.get(key))))
                  for e in group if isinstance(e.fields.get(key), str) and e.fields[key].strip()}
        if len(values) > 1:
            return [e.element_idx for e in group]
    return []


def _drop_suspicion(decision: Mapping, rendered_items: set[str] | None,
                    copies: Mapping) -> tuple[str, str, list[object]] | None:
    """(severity, detail, entries) for one dedup decision, or None when it
    reads as a duplicate. `entries` names the matched copies when the drop's
    own text names no single entry."""
    dropped = _alphanumeric_tokens(decision.get("dropped_text", ""))
    kept = _alphanumeric_tokens(decision.get("kept_text", ""))
    if not dropped:
        return None
    coverage = sum((dropped & kept).values()) / sum(dropped.values())
    metric = decision.get("metric", "?")
    field_matched = str(metric).startswith(RECORD_RULE_METRIC_PREFIX)
    if coverage < DEDUP_SAFE_CONTAINMENT and not field_matched:
        return "WARN", f"{metric}, {coverage:.0%} covered by kept", []
    occasion = _occasion_apart(str(decision.get("dropped_text", "")),
                               str(decision.get("kept_text", "")))
    if occasion:
        return "WARN", f"{metric}, {occasion}", []
    deliveries = _deliveries_apart(decision, copies)
    if deliveries:
        return "WARN", f"{metric}, copies differ in date or place", deliveries
    name = _distinct_name(decision, rendered_items)
    if name:
        return "WARN", f"{metric}, {name} names another record", []
    if _named_apart(decision, rendered_items):
        return "INFO", str(metric), []
    return None


def _lost_drops(report: Mapping) -> list[Mapping]:
    """The dedup decisions whose dropped entry the docx does not hold: all but
    the ones stage 6 wrote as a tracked deletion after the kept entry (#2174),
    which a reviewer sees and Reject restores, and the bare field labels it
    removed, which hold no value to lose."""
    return [d for d in report.get("dedup_decisions", [])
            if d.get("shown_as") not in (DEDUP_SHOWN_TRACKED, DEDUP_SHOWN_LABELS)]


def lint_dedup_drops(report: dict,
                     blocks: list[tuple[str, str]] | None = None,
                     stage_5d: Mapping | None = None) -> list[dict]:
    """Stage-6 dedup decisions that may have dropped a distinct record.

    WARN, one evidence line per drop with none left out (`_drop_suspicion`):
    - the dropped text is NOT near-fully contained in the kept entry, so at
      these loose similarity thresholds it is a distinct record, not a
      duplicate (#227);
    - it names another occasion than the kept entry: a date, class, open
      range, part, phase, numeral or series letter the kept text lacks
      (`_occasion_apart`, #666);
    - a citation drop whose matched copies in stage 5d state different dates
      or places (`_deliveries_apart`, needs `stage_5d`);
    - the two entries' extracted names name two records (`_distinct_name`).

    INFO (#666): the dropped text IS contained, but the two entries carry
    different names, and either the dropped name is on the page as no cell of
    its own (needs the rendered document) or the names differ by a rank or
    qualifier word (`_named_apart`). A duplicate reworded by the kept entry
    also lands here, so it stays INFO.

    A record-rule drop (`stage6/record_dedup.py`, metric
    `RECORD_RULE_METRIC_PREFIX`) matched the two records on their fields, not
    their text: a header line beside a table row shares few words with it by
    construction, so it skips the coverage test and takes the others.

    `stage_5d`, when given, names each drop's entry (`_entry_index_by_text`).
    A drop written as a tracked deletion is not lost (`_lost_drops`, #2174)."""
    suspect = []
    named_apart = []
    rendered_items = _rendered_item_set(blocks) if blocks is not None else None
    index_by_text = _entry_index_by_text(stage_5d)
    copies = _citation_copies(stage_5d)
    for d in _lost_drops(report):
        verdict = _drop_suspicion(d, rendered_items, copies)
        if verdict is None:
            continue
        severity, detail, entries = verdict
        evidence = _drop_evidence(d, index_by_text, detail, entries)
        (suspect if severity == "WARN" else named_apart).append(evidence)
    findings = []
    if suspect:
        findings.append(_finding(
            "dedup_drops", "WARN",
            f"{len(suspect)} dedup drop(s) poorly covered by the kept entry, "
            f"naming another date, class, part or numeral, or another record "
            f"by name — possible distinct records lost (#227, #666)",
            suspect))
    if named_apart:
        findings.append(_finding(
            "dedup_drops", "INFO",
            f"{len(named_apart)} dedup drop(s) fully covered by the kept entry "
            f"but named differently: another rank or qualifier, or a name that "
            f"is no cell of its own on the page — possible distinct records "
            f"lost (#666)",
            named_apart[:DEDUP_EVIDENCE_LIMIT]))
    return findings


def _merged_unlike(decision: Mapping) -> bool:
    """A drop worth listing though it reads as a duplicate: a record's worth
    of words (`DEDUP_LISTED_MIN_WORDS`), not Appendix furniture, and not the
    kept entry's own words over again."""
    dropped = _alphanumeric_tokens(decision.get("dropped_text", ""))
    kept = _alphanumeric_tokens(decision.get("kept_text", ""))
    return (decision.get("code") != _UNLISTED_DROP_CODE
            and sum(dropped.values()) >= DEDUP_LISTED_MIN_WORDS and dropped != kept)


def lint_dedup_merged(report: dict,
                      blocks: list[tuple[str, str]] | None = None,
                      stage_5d: Mapping | None = None) -> list[dict]:
    """Stage-6 dedup drops `lint_dedup_drops` gives no finding, listed (#666).

    INFO, every drop listed: a drop `_drop_suspicion` reads as a duplicate,
    worded differently from its kept entry (`_merged_unlike`). Most are one
    record the CV wrote twice, so this marks no defect and costs no score; it
    is review-copy only, where the notes show the owner what went and what
    stayed, so a separate record merged by mistake can be added back.
    `blocks` and `stage_5d` are `lint_dedup_drops`' own, so the two lints
    never name the same drop."""
    rendered_items = _rendered_item_set(blocks) if blocks is not None else None
    index_by_text = _entry_index_by_text(stage_5d)
    copies = _citation_copies(stage_5d)
    merged = [_drop_evidence(d, index_by_text, str(d.get("metric", "?")))
              for d in _lost_drops(report)
              if _drop_suspicion(d, rendered_items, copies) is None and _merged_unlike(d)]
    if not merged:
        return []
    return [_finding(
        "dedup_merged", "INFO",
        f"{len(merged)} dedup drop(s) merged into a kept entry worded differently "
        f"— most are one record listed twice; listed for the owner to check",
        merged)]


# --- stage3b_duplicate_drops -------------------------------------------------
#
# Stage 3b marks the second of two same-text entries `is_duplicate`
# (`stage3b.classify.detect_duplicates`) and stage 4 skips it, so the entry
# reaches no stage-6 receipt and neither dedup lint above. Most marks are one
# record the CV wrote twice, or filed under two headings, which renders once
# (#1435). The marks listed here are the ones a reader cannot tell from a
# second record without the lines around them: the copy sits under the kept
# entry's own headings, but in another group of the list or in another table
# (#2154, FHQBHY-06: two courses a CV lists under one programme line and again
# under a second, which stage 1b made no heading level; the second programme's
# list rendered two courses short). Over 498 stored runs re-marked on origin/dev
# `ddcd64b3` the rule lists 106 marks on 40 runs, every one read: 71 a
# separate record or a field row of one, 12 one record written twice, 23
# unclear; 48 of the 71 are one CV stored twice (S3B-DUP in
# doctor/PRECISION.md). So it marks no defect: INFO, review-copy only.

#: A citation is one work wherever the CV lists it: of the 38 S-coded marks
#: the placement test alone would list, none read as a second record.
_ONE_WORK_CODES = frozenset(PUBLICATION_CODES)
#: What a page-continuation header adds to the heading it repeats
#: ("Teaching (continued)"), as `duplicate_key` leaves it.
_CONTINUATION_KEY_SUFFIX = "continued"


class _MarkedDuplicate(NamedTuple):
    """A duplicate-marked stage-3b entry, the kept entry with its text, and
    what sets the two apart."""

    dropped: Mapping
    kept: Mapping
    apart: str


def _kept_twin(entries: list[dict], keys: list[str | None], position: int) -> int | None:
    """The kept entry a marked one repeats: the nearest before it with its
    text. Stage 3b marks the earlier copy only when it is Appendix-coded,
    and that one is never listed."""
    return next((i for i in range(position - 1, -1, -1)
                 if keys[i] == keys[position] and not entries[i].get("is_duplicate")), None)


def _repeats_its_heading(entry: Mapping) -> bool:
    """True for a heading printed again as a line under itself, with or
    without a continuation mark: page furniture stage 3b coded as a record."""
    key = duplicate_key(str(entry.get("text") or ""))
    headings = {duplicate_key(str(level)) for level in entry.get("hierarchy") or []}
    return key in headings or key.removesuffix(_CONTINUATION_KEY_SUFFIX) in headings


def _listable_pair(dropped: SourcePlacement, kept: SourcePlacement) -> bool:
    """A marked record and its kept copy under the same headings, cut from
    two separate places in the source. Not listed: an Appendix-coded or
    uncoded line, a citation, a place or label line, a copy under other
    headings (the same fact filed twice, #1435), and twins cut from one
    source element, which is one line emitted twice upstream."""
    if (not dropped.code or dropped.code.startswith(APPENDIX_TAXONOMY_PREFIX)
            or dropped.code in _ONE_WORK_CODES or not dropped.record_shaped
            or dropped.span is None or kept.span is None or dropped.hierarchy != kept.hierarchy):
        return False
    return dropped.span[1] < kept.span[0] or kept.span[1] < dropped.span[0]


def _set_apart(entries: list[dict], position: int, twin: int) -> str | None:
    """What stands between a marked entry and its kept copy, or None when
    nothing does: the two are rows of two tables, or an entry of another
    code that stage 3b kept sits between them in the list."""
    dropped, kept = source_placement(entries[position]), source_placement(entries[twin])
    if not _listable_pair(dropped, kept) or _repeats_its_heading(entries[position]):
        return None
    in_table_rows = len(dropped.span[0]) > 1 and len(kept.span[0]) > 1
    if in_table_rows and dropped.span[0][0] != kept.span[0][0]:
        return "in another table"
    for entry in entries[twin + 1:position]:
        code = entry.get("taxonomy_code")
        if not entry.get("is_duplicate") and code != dropped.code:
            return f"entry {entry.get('element_idx_start')}, {code}, between"
    return None


def _marked_duplicates_apart(entries: list[dict]) -> list[_MarkedDuplicate]:
    """Every duplicate-marked entry `_set_apart` sets apart from its kept
    copy, in list order. An entry with no text has no copy to find."""
    keys = [duplicate_key(entry["text"]) if isinstance(entry.get("text"), str) else None
            for entry in entries]
    marked = []
    for position, entry in enumerate(entries):
        if not entry.get("is_duplicate") or keys[position] is None:
            continue
        twin = _kept_twin(entries, keys, position)
        apart = _set_apart(entries, position, twin) if twin is not None else None
        if apart is not None:
            marked.append(_MarkedDuplicate(entry, entries[twin], apart))
    return marked


def lint_stage3b_duplicate_drops(stage3b: dict) -> list[dict]:
    """Stage-3b duplicate marks a reader should check, listed (#2154).

    INFO, every one listed: an entry stage 3b marked `is_duplicate`, so
    stage 4 never extracted it, whose kept copy sits under the same headings
    but in another group of the list or another table (`_set_apart`). Each
    evidence line opens with the dropped entry's element index and is worded
    as a dedup drop, so the review copy notes it as one. Silent on a repeat
    with nothing of another kind between the copies, and on a list holding
    a non-entry."""
    entries = stage3b.get("entries") or []
    if not all(isinstance(entry, dict) for entry in entries):
        return []
    evidence = [
        f"entry {mark.dropped.get('element_idx_start')}: {mark.dropped.get('taxonomy_code')} "
        f"(same text as entry {mark.kept.get('element_idx_start')}, {mark.apart}): "
        f"dropped '{str(mark.dropped.get('text'))[:DEDUP_TEXT_CHARS]}' vs kept "
        f"'{str(mark.kept.get('text'))[:DEDUP_TEXT_CHARS]}'"
        for mark in _marked_duplicates_apart(entries)]
    if not evidence:
        return []
    return [_finding(
        "stage3b_duplicate_drops", "INFO",
        f"{len(evidence)} duplicate(s) dropped before extraction, set apart from the kept "
        f"copy under one heading — most are one record listed twice; listed for the owner "
        f"to check",
        evidence)]


# --------------------------------------------------------------------------
# Records fabricated from the WCM template's own scaffolding text (#829).
#
# #959 fixed one instance of this: stage 6's board-certification writer now
# skips an F2 entry whose extracted_fields are the table's own header cells
# ("Full Name of Board", "Certificate #") read back by stage 4 as if they
# were a real certification (A5IZ6Q). That fix is local to one section --
# `stage6/sections/board_certification.py`'s own `_CERTIFICATION_HEADER_
# CELLS` -- so nothing catches the same LLM misread recurring on a
# different section's header row. This generalizes the check to every
# taxonomy code, reusing the SAME phrase set `is_template_label_line`
# already loads (`core/template_boilerplate.py`) rather than a new list.
#
# A single short matched value is not enough evidence: "Total" and "100%"
# are themselves registered template phrases (the blank %-effort table's own
# worked example), and a real, fully-filled J (Percent Effort) table
# legitimately ends in a "Total | 100%" row -- measured on A5IZ6Q's own
# effort table, whose four real percentages actually sum to 100. Two guards,
# both required, keep that row from matching: at least
# INVENTED_RECORD_MIN_VALUES populated fields, ALL of them recognized
# labels, and their combined text at least `_MIN_EXACT_LEN` chars long --
# the same distinctiveness floor `is_template_instruction`'s own exact-match
# rule uses, for the same reason (a short generic label collides with real
# content; a longer, more specific one essentially never does). Measured
# over 278 unique local stage-4 artifact sets (the rg_farm, batch-3,
# batch-4, the local _autopsy stage_4 set, src/unified_pipeline/outputs,
# and A5IZ6Q -- corpus paths listed with run_doctor.py's LINT_PREVALENCE
# comment; 149 of the 278 have a locally retained rendered docx, needed to
# evaluate this guard's render-match requirement): zero false positives,
# but the lint is not a one-incident-only detector -- it fires on 3 uids /
# 4 records total, not on A5IZ6Q alone. A5IZ6Q supplies both of the shapes
# below (its own F2 header row here, plus its F1 licensure record via part
# (b)); 976WPY (entry 48) and IO4DEA (entry 208) are two further, organic
# part-(b) hits, each the identical fabricated "New York State" F1 record
# built from the same unfilled licensure-instruction paragraph as A5IZ6Q's
# -- the same #829 misread recurring verbatim on two more CVs.
INVENTED_RECORD_MIN_VALUES = 2


# F1 is Licensure (PIPELINE_README.md) -- the one taxonomy code this lint
# also checks against the entry's raw SOURCE TEXT rather than its extracted
# fields. A5IZ6Q's invented licence extracted only one real-looking value
# (`state_country: "New York State"`, itself lifted from inside the
# instruction paragraph, not a template label) from an unfilled licensure
# PROMPT paragraph -- `_is_invented_record` cannot see a single non-label
# value, but the entry's source text is a near-verbatim copy of a known
# instruction (#829).
INVENTED_RECORD_LICENSURE_CODE = "F1"


def _nonempty_field_values(fields: dict) -> list[str]:
    """Every non-empty STRING value a stage-4 entry's extracted_fields
    holds, flattening a list-valued field. A dict-valued field
    (`additional_award`, `additional_grant`, ...) is not flattened -- an
    entry whose only values live there reports none at all, which the
    caller reads as "not enough evidence", the same precision-biased
    default `template_boilerplate.py` uses throughout."""
    values: list[str] = []
    for value in fields.values():
        items = value if isinstance(value, list) else [value]
        for item in items:
            if isinstance(item, str) and item.strip():
                values.append(item)
    return values


def _is_invented_record(fields: dict) -> bool:
    """True when a stage-4 record is built entirely from the WCM template's
    own labels rather than real CV content -- see the module comment above
    for why both guards (value count, combined length) are needed."""
    values = _nonempty_field_values(fields)
    if len(values) < INVENTED_RECORD_MIN_VALUES:
        return False
    joined = "|".join(values)
    if len(joined) < _MIN_EXACT_LEN:
        return False
    return all(is_template_label_line(v) for v in values)


def _rendered_row_value_sets(
    table_rows: list[list[list[str]]],
) -> set[frozenset[str]]:
    """The normalized, non-empty-cell VALUE SET of every rendered table row,
    across every table in the document -- order- and position-independent,
    so a fabricated row missing its trailing column (`['Full Name of
    Board', 'Certificate #', '']`) compares as a set of 2 and is never
    confused with the table's own 3-cell header row, which carries the
    columns' parentheticals and so never collides with a data row's set."""
    rows: set[frozenset[str]] = set()
    for tbl in table_rows:
        for row in tbl:
            cells = frozenset(norm(c) for c in row if c and str(c).strip())
            if cells:
                rows.add(cells)
    return rows


def lint_invented_records(stage4: dict,
                          table_rows: list[list[list[str]]]) -> list[dict]:
    """A record built from the WCM template's own scaffolding rather than
    real CV content, reaching the delivered document (#829):

    (a) a RENDERED stage-4 record whose extracted field values are all
        known template labels -- #959's board-certification header-row fix,
        generalized to every taxonomy code (`_is_invented_record`).
    (b) an F1 (Licensure) entry whose SOURCE TEXT is a known template
        instruction, exact or near-match -- A5IZ6Q's invented New York
        licence, extracted from a licensure prompt paragraph the faculty
        member never filled in.
    """
    rendered = _rendered_row_value_sets(table_rows)
    findings = []
    for e in stage4.get("entries", []):
        code = e.get("taxonomy_code")
        if code == "T":
            continue
        fields = e.get("extracted_fields") or {}
        if _is_invented_record(fields):
            values = _nonempty_field_values(fields)
            if frozenset(norm(v) for v in values) in rendered:
                findings.append(_finding(
                    "invented_records", "WARN",
                    f"entry {e.get('element_idx_start')} ({code}): every "
                    f"extracted field value is a known WCM template label, "
                    f"rendered as if it were a real record (#829)",
                    [f"{k}: {v}" for k, v in fields.items() if v]))
        if code == INVENTED_RECORD_LICENSURE_CODE:
            text = str(e.get("text", ""))
            if (is_template_instruction(text) or is_near_template_instruction(text)
                    or is_foreign_template_instruction(text)):
                findings.append(_finding(
                    "invented_records", "WARN",
                    f"entry {e.get('element_idx_start')} (F1): source text "
                    f"is a known WCM template instruction, not a real "
                    f"licence (#829)",
                    [text[:120]]))
    return findings


# --------------------------------------------------------------------------
# A wrong start date left beside an empty end date (#729, split from #556).

def lint_wrong_start_date(stage4: dict) -> list[dict]:
    """An entry whose schema declares both dates, whose `end_date` is empty,
    and whose own text carries exactly one closed 4-digit range with no
    present/ongoing marker: the range is in the source but the entry renders
    "<start>-Present". `reconcile_date_range` repairs the blank-start and
    agreeing-start shapes; what reaches this lint is the shape it
    deliberately leaves alone, chiefly the FSMB one (text "2025-2026"
    extracted as start_date=2026). WARN when the extracted start equals the
    range's END year (the model took the wrong end of the range), INFO for
    any other disagreement. A grant renders "-Present" only where its source
    leaves the start year open; otherwise stage 6 writes the bare start, so
    the lint asks stage 6's own `format_date_range` with the entry's text,
    as the grant renderer does (RCBKFG FLYBMX 157, 174, 175: 0 of 3).
    Report-only by decision (2026-09-09): the extracted value is never
    changed."""
    findings = []
    for e in stage4.get("entries", []):
        if e.get("taxonomy_code") not in DATE_RANGE_TAXONOMY_CODES:
            continue
        fields = e.get("extracted_fields") or {}
        if fields.get("end_date"):
            continue
        text = str(e.get("text", ""))
        closed_range = find_single_closed_range(text)
        if closed_range is None:
            continue
        range_start, range_end = closed_range
        start = str(fields.get("start_date") or "").strip()
        code = e.get("taxonomy_code")
        if code in GRANT_CODES and not format_date_range(start, "", code, text).endswith("Present"):
            continue
        severity = "WARN" if start == range_end else "INFO"
        findings.append(_finding(
            "wrong_start_date", severity,
            f"entry {e.get('element_idx_start')} ({e.get('taxonomy_code')}): "
            f"start_date '{start}' with an empty end_date, but the text "
            f"carries the single closed range {range_start}-{range_end} -- "
            f"renders '{start}-Present' (#729)",
            [text[:120]]))
    return findings


# --------------------------------------------------------------------------
# Field values stage 4 extracted that the document cannot show: a value filed
# under a key no renderer reads, and a year given the wrong century or taken
# from somewhere other than the entry's text. All find the value in stage 4 --
# it is already wrong or unreachable there. The year lints never read the
# docx: matching rendered text could only lose them precision (four-digit
# numbers below 1930 sit in citation page ranges). They do read the text a
# stage-5 formatter wrote for the whole entry, which is what stage 6 renders in
# place of its date fields (`_year_renders`). `offschema_fields` reads the
# docx, when the run has one, only to grade what stage 4 showed it (#1245):
# see `_grade_value`.


#: A key that names a date or a year: `date`, `start_date`, `year_certified`,
#: `dates_attended`, and the shapes `fan_out._is_date_key` (suffix-based)
#: does not see, `date_range` and `start_date_1`. Matched as a whole
#: underscore-separated word, so `candidate_name` is not a date key.
_DATE_NAMED_KEY_RE = re.compile(r"(?:^|_)(?:dates?|years?)(?:_|$)")


def _is_date_key(key: str) -> bool:
    """A date-named key (`_DATE_NAMED_KEY_RE`), or one stage 6 writes into a
    record's date cell as a further span (`EXTRA_SPAN_KEYS`): its value is a
    date of its record, never a record or a fact of its own -- even
    `additional_periods`, a list of `{start_date, end_date}` objects that
    would otherwise read as whole records (EBYSBC E22, #1245)."""
    return bool(_DATE_NAMED_KEY_RE.search(key)) or key in EXTRA_SPAN_KEYS


#: Characters of one value, and values per finding, quoted as evidence.
FIELD_EVIDENCE_VALUE_CHARS = 100
FIELD_EVIDENCE_MAX_VALUES = 3


def _evidence_value(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:FIELD_EVIDENCE_VALUE_CHARS]


# --- offschema_fields --------------------------------------------------------
#
# Stage 4 asks for JSON with no schema enforced, so the model sometimes files
# a value, or a whole second record, under a key the code's schema does not
# define (`organization_2`, `additional_entry`, `honors`, `outcome`). Every
# section renderer reads fixed keys, so the value is dropped with no warning
# (pilot batch 2026-10-02: whole records lost in TXTATQ, YOXXOH and BFSUMA, a
# fact lost in CYOFWJ, JNATFN and WIANVH). #817 is the field-level loss
# measurement this is the cheap, key-set-only slice of.

#: Codes the lint does not inspect. The text-rendered codes
#: (`fan_out._TEXT_RENDERED_CODES`, which include T): their section writes the
#: entry's text, not its fields, so a value under any key is in the document
#: already. The codes a stage-5 formatter rewrites whole from the entry's text
#: -- teaching (5c's `formatted_text`) and publications (5d's
#: `formatted_citation`): the off-schema keys stage 4 leaves on them
#: (`other_id`, `journal_or_source`, a K1 `description`) travel inside that
#: rendering. Known miss: a contribution note under S1 `notes` (PFBSNH).
#: Personal Data (A) is inspected, but only against the document (see
#: `_personal_value_withheld`).
_OFFSCHEMA_SKIPPED_CODES = (_TEXT_RENDERED_CODES | frozenset(TEACHING_CODES)
                            | frozenset(PUBLICATION_CODES))

#: Keys stage 4's own post-processing writes onto entries whose schema may
#: not declare them -- bookkeeping, not a value the model misfiled:
#: `coercion.apply_regex_post_processing` sets the identifiers on S and
#: `IDENTIFIER_TAXONOMY_CODES`, and `percent_effort` on M2*. Only what this
#: lint can see is listed: S, N4 and S0 are skipped above, and
#: `owner_name.add_target_names`' `target_name` lands only on S and on R codes
#: that either declare it (R) or have no schema at all. The `orcid` the same
#: pass sets on A is not listed: no section writes an A entry's ORCID, so it
#: is lost like any other off-schema value (SJWASY in batch EBYSBC).
_IDENTIFIER_KEYS = frozenset({"pmid", "pmcid", "doi"})
_PERCENT_EFFORT_KEY = "percent_effort"

#: The one date key the schema of a code whose section writes a single date
#: declares (H, R). A `start_date`/`end_date` range or a `dates` list on such a
#: code renames no key the schema has, and the honors renderer reads `date`
#: alone: H ranges filed that way rendered with an empty date cell (batch
#: EBYSBC class E15: KDAZOM, VVRTUC, EOSAFF, OTBUCZ). Every other code's
#: date-named keys stay out unless they hold a list (`_is_offschema_date`).
_SINGLE_DATE_KEY = "date"

#: How the rendered document bears on one off-schema value (`_grade_value`).
#: SHOWN: on a line of its own record -- not lost, so not reported. ELSEWHERE:
#: the document shows it, but not with its record. ABSENT: the document does
#: not show it where it belongs. UNGRADED: no document to grade against, or
#: a whole record, which is reported whatever the page shows (#1187).
GRADE_SHOWN = "shown"
GRADE_ELSEWHERE = "elsewhere"
GRADE_ABSENT = "absent"
GRADE_UNGRADED = "ungraded"
#: Not on the page, but offered under its record as a tracked-deleted
#: sub-point (#1205): the reader gets it by rejecting the deletion. Still
#: reported, as INFO with that note: stage 4 filed the value under a key no
#: renderer reads, which the sub-point does not fix.
GRADE_SUBPOINT = "subpoint"

#: The words of the WCM Personal Data table's address and telephone rows
#: (Office address, Office telephone, Cell phone; Home address is withheld).
#: An A value under a key carrying one as a word (`office_phone`,
#: `street_address`, `research_address`) had a row to fill, and in batch
#: EBYSBC those rows rendered empty (YYVHNN, ZCTARO). One under `fax`,
#: `website` or `orcid` had no row. Nor, in effect, did one under an email
#: key: the renderer reads every email key it knows, so an email left over
#: is a second address of a kind whose row the first one fills
#: (`secondary_email`, the low-severity AQAJHD-12). `_absence_is_a_loss`.
PERSONAL_DATA_ROW_WORDS = frozenset({"address", "phone", "telephone"})

#: Evidence for a Personal Data value, in place of the value itself: the
#: document goes to S3 with the doctor report, and the #820 PII pass, not
#: this lint, decides what of the owner's data may be shown.
PERSONAL_VALUE_EVIDENCE = "(Personal Data value, not quoted)"


class OffschemaValue(NamedTuple):
    """One non-empty value under a key no renderer reads. `records` is how
    many whole records it holds (each object of a record list), 0 for one
    fact; `grade` is `_grade_value`'s verdict; `warn` is whether it alone
    makes its finding WARN -- a whole record, or `_absence_is_a_loss`."""
    element_idx: object
    value: object
    records: int
    grade: str
    warn: bool
    personal: bool


class OutputLine(NamedTuple):
    """One rendered unit of text -- a paragraph, a table cell, a table row
    joined across its cells (`_table_lines`), or a whole form table
    (`_is_form_table`) -- in the forms a value is matched in: squashed, for a
    value whole (`_value_on_line`); its letters and digits alone, in order
    (`_alnum`), for an anchor value a renderer split across cells or
    re-punctuated (the honors renderer moves an award name's tail into the
    organization cell, XWNZWW); and its word set, for a value the document re-punctuates
    (stage 5b writes a B1 `location` of "Town, Country" into the institution
    cell as "Town City, Country": ZCTARO)."""
    squashed: str
    alnum: str
    words: frozenset[str]


class RenderedDocument(NamedTuple):
    """What `_grade_value` reads besides the entry: the document's lines and
    form tables (`OutputLine`); every stage-4 record's string values
    (`_alnum`, one set per record), which say whether an anchor value is the
    entry's alone (`_distinctive`); and the squashed values the Personal
    Data entries hold -- the owner's own contact details, which Personal
    Data renders."""
    lines: tuple[OutputLine, ...]
    record_values: tuple[frozenset[str], ...]
    owner_values: frozenset[str]
    subpoints: SubpointText | None = None


def _alnum(text: str) -> str:
    """The text's letters and digits alone, lowercased, in order."""
    return "".join(_DEDUP_TOKEN_RE.findall(norm(text)))


def _alnum_values(fields: Mapping[str, object]) -> frozenset[str]:
    return frozenset(filter(None, map(_alnum, _nonempty_field_values(dict(fields)))))


def _output_line(text: str) -> OutputLine:
    return OutputLine(squash(text), _alnum(text),
                      frozenset(_alphanumeric_tokens(text)))


def _is_form_table(kind: str, lines: list[str]) -> bool:
    """A table every joined row of which is a "Label: | value" pair: one
    record's form -- a grant, a mentee -- whose rows belong together, so a
    value in one row is shown with the name in another (ZCTARO's N3B
    `awards` in the Project/Accomplishments row of its mentee's table)."""
    rows = [line for line in lines if TABLE_ROW_JOINER in line]
    return kind == "table" and bool(rows) and all(
        row.split(TABLE_ROW_JOINER)[0].rstrip().endswith(":") for row in rows)


def _form_unit(lines: list[OutputLine]) -> OutputLine:
    """A form table's lines as one unit. Joined with `_LINE_SENTINEL`, so an
    anchor or a value still matches inside one line only -- across rows,
    "Program" ending one and "Award source:" opening the next read as a
    "Program Award" that is in neither (OTBUCZ). No word set: every word
    of the form at once would show most short values somewhere in it."""
    return OutputLine(_LINE_SENTINEL.join(line.squashed for line in lines),
                      _LINE_SENTINEL.join(line.alnum for line in lines), frozenset())


def _rendered_document(stage4: dict, blocks: list[tuple[str, str]] | None,
                       subpoints: SubpointText | None = None) -> RenderedDocument | None:
    """None without the docx: every value is then UNGRADED."""
    if blocks is None:
        return None
    units: list[OutputLine] = []
    for kind, text in blocks:
        texts = [line for line in str(text).split("\n") if line.strip()]
        lines = [_output_line(line) for line in texts]
        units.extend(lines)
        if _is_form_table(kind, texts):
            units.append(_form_unit(lines))
    entries = _fields_entries(stage4)
    owner = frozenset(value for entry in entries if entry.code == PERSONAL_DATA_CODE
                      for value in map(squash, _nonempty_field_values(dict(entry.fields))))
    return RenderedDocument(tuple(units), tuple(_alnum_values(e.fields) for e in entries),
                            owner, subpoints)


def _declared_fields() -> dict[str, frozenset[str]]:
    """Every field name each code declares in either schema definition: the
    built-in `FIELD_SCHEMAS` and the versioned config file, whatever the
    field's `extract` flag. Read here rather than through
    `load_field_schemas_from_config`, which drops `extract: false` fields by
    design -- a key declared but not extracted is #817's other half, not an
    off-schema key. A missing or corrupt config file raises, so the lint
    reports ERROR rather than flagging every config-only key (§5.5)."""
    declared = {code: set(schema.get("fields", ()))
                for code, schema in FIELD_SCHEMAS.items()}
    config = json.loads(FIELD_SCHEMA_CONFIG_PATH.read_text(encoding="utf-8"))
    for code, schema in config.get("schemas", {}).items():
        if isinstance(schema, dict):
            declared.setdefault(code, set()).update(schema.get("fields") or {})
    return {code: frozenset(names) for code, names in declared.items()}


def _stage4_bookkeeping_keys(code: str) -> frozenset[str]:
    keys: set[str] = set()
    if code in IDENTIFIER_TAXONOMY_CODES:
        keys |= _IDENTIFIER_KEYS
    if code.startswith(GRANT_EFFORT_TAXONOMY_PREFIX):
        keys.add(_PERCENT_EFFORT_KEY)
    return frozenset(keys)


def _fanned_out_keys(entry: _FieldsEntry) -> frozenset[str]:
    """The keys stage 6's fan-out splits this entry on, each record then
    rendering as its own child -- run through the same call and the same
    built-in schema `stage_6_word_template` hands it, so the doctor cannot
    disagree with the renderer about which lists render. The last of stage
    4's records counts too: when every earlier record would print the same
    row as a later one, it is the only child left (#1445)."""
    probe = {"taxonomy_code": entry.code, "text": entry.text,
             "extracted_fields": dict(entry.fields)}
    children = fan_out_multi_record_entries([probe], FIELD_SCHEMAS,
                                            records_key=STAGE4_RECORDS_KEY)
    return frozenset((child.get(FANNED_OUT_FROM) or child[LAST_STAGE4_RECORD])["key"]
                     for child in children
                     if FANNED_OUT_FROM in child or LAST_STAGE4_RECORD in child)


def _is_record_shaped(key: str, value: object, declared: frozenset[str]) -> bool:
    """A whole record rather than one fact: a list of objects, an object that
    shares a key with the code's schema, or a numbered schema field."""
    if isinstance(value, list):
        return all(isinstance(item, Mapping) for item in value)
    if isinstance(value, Mapping):
        return bool(set(value) & declared)
    numbered = NUMBERED_FIELD_RE.match(key)
    return bool(numbered and numbered.group("field") in declared)


def _record_count(key: str, value: object, declared: frozenset[str]) -> int:
    """Whole records under this key: every object of a record list, else one
    for any other record shape, 0 for one fact (#1245: XELRLZ's `appointments`
    list of three was reported as one record). A date-named key holds a date
    of its record, never a record of its own."""
    if _is_date_key(key) or not _is_record_shaped(key, value, declared):
        return 0
    return len(value) if isinstance(value, list) else 1


def _holds_a_non_date_value(entry: _FieldsEntry, keys: frozenset[str]) -> bool:
    """Whether any of `keys` other than a date-named one holds a value. When
    none does, the section renderers have no name, title or role to write and
    fall back to the entry's raw text (see `fan_out`'s module docstring). That
    text usually carries a one-fact value: on the 163-CV wave-1 farm the
    rendered docx held every string of 151 of the 169 such values. It does
    not reliably carry a record-shaped one: only 9 of the 20 there, and whole
    appointments, consultantships and degrees under an off-schema key were
    missing from the pilot's and wave-1's rendered docx (#1187). So
    `_offschema_values` uses this to drop only the one-fact values of such
    an entry."""
    return any(not _is_blank(entry.fields.get(key)) for key in keys
               if not _DATE_NAMED_KEY_RE.search(key))


def _is_offschema_date(key: str, value: object, declared: frozenset[str]) -> bool:
    """Whether a date-named key is a candidate at all. Most are left out: they
    name a date the schema declares under another name, and the renderers
    fall back to them (R reads `start_date` when `date` is empty). Two shapes
    are not renames: any date key on a code whose schema declares only
    `_SINGLE_DATE_KEY`, and a list of dates or periods on any code -- a
    second term, which no renderer reads (batch EBYSBC: VNUAHA's O
    `additional_dates`, BZZNRL's H `dates`). A key stage 6 writes as a
    record's further span (`EXTRA_SPAN_KEYS`, EBYSBC E22) is always one,
    whatever its shape: HZGJFM's P `additional_period_start` is a string,
    and the section now renders it, so a span is reported exactly when its
    years are not on its record's line."""
    if key in EXTRA_SPAN_KEYS:
        return True
    schema_dates = {name for name in declared if _DATE_NAMED_KEY_RE.search(name)}
    return schema_dates == {_SINGLE_DATE_KEY} or isinstance(value, list)


def _personal_value_withheld(key: str, value: object) -> bool:
    """A Personal Data value the withhold policy keeps out of the document
    (date or place of birth, spouse, children, home contact, ...), asked of
    the policy as the labelled line it would be ("place of birth: <value>"):
    its absence is the PII pass working, not a loss (#820, #821)."""
    label = key.replace("_", " ")
    return bool(_pii_matches(f"{label}: {' '.join(_leaf_strings(value))}",
                             SCOPE_PERSONAL_AND_APPENDIX))


def _anchor_values(entry: _FieldsEntry, keys: frozenset[str]) -> list[str]:
    """The entry's values under `keys` -- the ones its section writes -- that
    can say which line is its own: not a date, not template scaffolding."""
    return [leaf for key in keys if not _DATE_NAMED_KEY_RE.search(key)
            for leaf in _leaf_strings(entry.fields.get(key))
            if leaf.strip() and not _is_date_only_text(leaf)
            and not _piece_in_template(squash(leaf))]


def _carries(line: OutputLine, value: str) -> bool:
    """Whether the line carries an anchor value: in order, letters and
    digits alone, when it is at least `RENDERED_FIELDS_MIN_VALUE_CHARS`
    long; as words of the line when shorter ("PhD")."""
    anchor = _alnum(value)
    if len(anchor) >= RENDERED_FIELDS_MIN_VALUE_CHARS:
        return anchor in line.alnum
    words = set(_alphanumeric_tokens(value))
    return bool(words) and words <= line.words


def _distinctive(value: str, entry: _FieldsEntry, document: RenderedDocument) -> bool:
    """An anchor value at least `RENDERED_FIELDS_MIN_VALUE_CHARS` long that
    sits inside no other stage-4 record's value. Wider than
    `Stage4Evidence.shared_values`' equality on purpose: one of ZCTARO's N3A
    entries has a `site_position` that sits inside its siblings' longer
    ones ("<program>" beside "<degree>, <program> - <school>"), and their
    rows show the very institution the entry lost."""
    anchor = _alnum(value)
    if len(anchor) < RENDERED_FIELDS_MIN_VALUE_CHARS:
        return False
    holders = sum(any(anchor in held for held in values)
                  for values in document.record_values)
    return holders <= int(any(anchor in held for held in _alnum_values(entry.fields)))


def _independent_values(values: list[str]) -> list[str]:
    """`values` less any that another of them holds (`_alnum`): a
    `mentee_level` of "<degree>" beside a `site_position` of "<degree>
    Program" is one piece of evidence, not two, and on ZCTARO both sit on
    every sibling row that names the same program."""
    forms = [_alnum(value) for value in values]
    return [value for i, (value, form) in enumerate(zip(values, forms))
            if not any(form in other and (form != other or j < i)
                       for j, other in enumerate(forms) if j != i)]


def _record_lines(entry: _FieldsEntry, keys: frozenset[str],
                  document: RenderedDocument) -> list[OutputLine]:
    """The entry's own lines, wherever stage 6 put them: every line carrying
    one of its `_distinctive` anchor values; failing any, every line
    carrying more than `RENDERED_FIELDS_MAJORITY` of its anchor values, when
    it has at least `RENDERED_FIELDS_MIN_VALUES` (`_fields_rendered`'s
    co-location test: ZCTARO's B1 degree and institution, each held by other
    records too, sit together only on the degree's row). Empty when neither
    finds a line."""
    anchors = _anchor_values(entry, keys)
    distinctive = [value for value in anchors if _distinctive(value, entry, document)]
    if distinctive:
        return [line for line in document.lines
                if any(_carries(line, value) for value in distinctive)]
    anchors = _independent_values(anchors)
    if len(anchors) < RENDERED_FIELDS_MIN_VALUES:
        return []
    return [line for line in document.lines
            if sum(_carries(line, value) for value in anchors)
            > RENDERED_FIELDS_MAJORITY * len(anchors)]


def _value_leaves(value: object) -> list[str]:
    """The value's non-blank strings (`_leaf_strings`), or the value itself
    written out when it holds none (a number `_leaf_strings` does not read)."""
    return [leaf for leaf in _leaf_strings(value) if leaf.strip()] or [str(value)]


def _value_years(value: object) -> frozenset[str]:
    return frozenset(year for leaf in _leaf_strings(value)
                     for year in _FOUR_DIGIT_YEAR_RE.findall(leaf))


#: A year range on a rendered line, squashed ("2006-2010").
_LINE_YEAR_RANGE_RE = re.compile(r"((?:19|20)\d{2})[-–—]((?:19|20)\d{2})")


def _joined_years(squashed: str, years: frozenset[str]) -> set[str]:
    """The years a line shows inside a range of its own whose every year
    `years` lists: stage 6 joins a record's consecutive listed years, so
    "2006", "2007" and "2008" print "2006-2008" (#1245, BMHBJZ 211). A range
    over a year `years` lacks is an envelope and shows none of them."""
    joined: set[str] = set()
    for start, end in _LINE_YEAR_RANGE_RE.findall(squashed):
        run = {str(year) for year in range(int(start), int(end) + 1)}
        if run <= years:
            joined |= run
    return joined


def _shown_on(value: object, line: OutputLine, date_key: bool) -> bool:
    """Whether the line shows the value. A date: every four-digit year in it,
    as a word of the line or inside a range the line joined it into
    (`_joined_years`); one with none has nothing to lose. Anything else:
    every string in it, whole (`_value_on_line`) or as all of its words."""
    if date_key:
        years = _value_years(value)
        return years <= line.words | _joined_years(line.squashed, years)
    return all(_value_on_line(squash(leaf), line.squashed)
               or set(_alphanumeric_tokens(leaf)) <= line.words
               for leaf in _value_leaves(value))


def _grade_value(entry: _FieldsEntry, key: str, value: object, keys: frozenset[str],
                 document: RenderedDocument) -> str | None:
    """How the document bears on one off-schema value (`GRADE_*`), or None
    when it cannot say. A Personal Data value's own line is any line:
    Personal Data is one table of the owner's details. An owner's contact
    detail on another record (a page header's email fused into an O entry,
    MRJDWE) is SHOWN when the document shows it anywhere. A date is judged
    only on its record's lines, since its year on any other line is a
    coincidence: None when the record's line cannot be found."""
    date_key = _is_date_key(key)
    personal = entry.code == PERSONAL_DATA_CODE
    own = document.lines if personal else _record_lines(entry, keys, document)
    if any(_shown_on(value, line, date_key) for line in own):
        return GRADE_SHOWN
    if date_key:
        return GRADE_ABSENT if own else None
    shown_anywhere = any(_shown_on(value, line, False) for line in document.lines)
    if shown_anywhere and isinstance(value, str) and squash(value) in document.owner_values:
        return GRADE_SHOWN
    if shown_anywhere:
        return GRADE_ELSEWHERE
    leaves = _value_leaves(value)
    if leaves and all(offered_as_subpoint(leaf, document.subpoints, entry.element_idx)
                      for leaf in leaves):
        return GRADE_SUBPOINT
    return GRADE_ABSENT


def _absence_is_a_loss(entry: _FieldsEntry, key: str, value: object) -> bool:
    """Whether a `GRADE_ABSENT` value is CV content the document lost (WARN)
    rather than only a value the page does not carry (INFO). A date: yes --
    it was judged on its own record's line. A Personal Data value: when its
    key names a row of the Personal Data table (`PERSONAL_DATA_ROW_WORDS`).
    Anything else: when the entry's own text states it -- at least
    `RENDER_TOKEN_OVERLAP` of the words of each of its strings, not every
    word, since stage 4 rewrites a date inside a value (WIANVH's F2
    `notes`). The model's own remark on an entry (BMAMWE's N3B `note` that
    no mentee was named) is not content of the CV."""
    if _is_date_key(key):
        return True
    if entry.code == PERSONAL_DATA_CODE:
        return bool(set(key.split("_")) & PERSONAL_DATA_ROW_WORDS)
    text_words = set(_alphanumeric_tokens(entry.text))
    leaves = [set(_alphanumeric_tokens(leaf)) for leaf in _value_leaves(value)]
    return all(words and len(words & text_words) / len(words) >= RENDER_TOKEN_OVERLAP
               for words in leaves)


def _offschema_candidates(entry: _FieldsEntry, declared: frozenset[str],
                          readable: frozenset[str], graded: bool) -> dict[str, object]:
    """The entry's non-empty values under a key nothing reads: in neither
    schema, not rendered for its code, not stage-4 bookkeeping, not a record
    list stage 6 fans out, and -- for a date-named key -- one of
    `_is_offschema_date`'s shapes. A date and a Personal Data value are only
    candidates when there is a document to grade them against (`graded`):
    without it a date is far more often a rename than a loss, and a Personal
    Data value more often withheld than lost."""
    if entry.code == PERSONAL_DATA_CODE and not graded:
        return {}
    candidates: dict[str, object] = {}
    for key, value in entry.fields.items():
        if key in readable or _is_blank(value):
            continue
        if _is_date_key(key) and not (
                graded and _is_offschema_date(key, value, declared)):
            continue
        if entry.code == PERSONAL_DATA_CODE and _personal_value_withheld(key, value):
            continue
        candidates[key] = value
    for key in _fanned_out_keys(entry):
        candidates.pop(key, None)
    return candidates


def _offschema_values(entry: _FieldsEntry, declared_by_code: dict[str, frozenset[str]],
                      document: RenderedDocument | None) -> dict[str, OffschemaValue]:
    """`{key: value}` for this entry's `_offschema_candidates`, each counted
    (`_record_count`) and graded (`_grade_value`), less what the document
    shows on its record's own line. On an entry none of whose schema or
    rendered keys holds a value other than a date, a one-fact value is left
    out, because the raw text the entry renders from usually carries it; a
    record-shaped value is always reported, because that text does not
    carry a whole record (see `_holds_a_non_date_value`)."""
    if entry.code in _OFFSCHEMA_SKIPPED_CODES:
        return {}
    declared = declared_by_code.get(entry.code, frozenset())
    schema_keys = declared | _RENDERED_FIELDS.get(entry.code, frozenset())
    readable = schema_keys | _stage4_bookkeeping_keys(entry.code)
    personal = entry.code == PERSONAL_DATA_CODE
    renders_from_text = not personal and not _holds_a_non_date_value(entry, schema_keys)
    hits: dict[str, OffschemaValue] = {}
    for key, value in _offschema_candidates(entry, declared, readable,
                                            document is not None).items():
        records = _record_count(key, value, declared)
        if records:
            grade = GRADE_UNGRADED
        elif renders_from_text:
            continue
        elif document is None:
            grade = GRADE_UNGRADED
        else:
            grade = _grade_value(entry, key, value, schema_keys, document)
        if grade in (GRADE_SHOWN, None):
            continue
        warn = bool(records) or (grade == GRADE_ABSENT
                                 and _absence_is_a_loss(entry, key, value))
        hits[key] = OffschemaValue(entry.element_idx, value, records, grade, warn,
                                   personal)
    return hits


class OffschemaSummary(NamedTuple):
    """One (code, key) group's severity, message and evidence, in `_finding`'s
    positional order."""
    severity: str
    message: str
    evidence: list[str]


#: Why an off-schema value is unwritten: no renderer reads its key, or -- for
#: a further span (`EXTRA_SPAN_KEYS`) on a code whose date cell reads it
#: (`EXTRA_SPAN_CODES`) -- the span still did not reach its record's date
#: cell (EBYSBC E22). On any other code (ZDCXIV's H `additional_dates`) the
#: key is unread like any other.
_UNREAD_KEY = "no renderer reads it"
_UNREAD_SPAN = "its span did not reach the record's date cell"


def _unwritten_reason(code: str, key: str) -> str:
    """`_UNREAD_SPAN` for a span key on a code whose date cell reads it,
    `_UNREAD_KEY` otherwise."""
    return _UNREAD_SPAN if key in EXTRA_SPAN_KEYS and code in EXTRA_SPAN_CODES else _UNREAD_KEY


def _one_fact_outcome(key: str, hits: list[OffschemaValue]) -> str:
    """The message's account of one-fact values: lost without a document to
    say otherwise, or what the document showed."""
    absent = sum(hit.grade == GRADE_ABSENT for hit in hits)
    offered = sum(hit.grade == GRADE_SUBPOINT for hit in hits)
    if absent:
        where = ("not on its record's line" if _is_date_key(key)
                 else "nowhere in the document")
        return f"{absent} of them {where}"
    if offered:
        return f"{offered} of them offered as a tracked-deleted sub-point under its record"
    if all(hit.grade == GRADE_UNGRADED for hit in hits):
        return "missing from the output"
    return "the document shows it, but not with its record"


def _offschema_summary(code: str, key: str,
                       hits: list[OffschemaValue]) -> OffschemaSummary:
    """WARN when any value is a whole record or a lost fact (`OffschemaValue
    .warn`), INFO when each is one fact the document shows elsewhere, that
    no document graded, or whose absence `_absence_is_a_loss` discounts."""
    records = sum(hit.records for hit in hits)
    noun = "entry" if len(hits) == 1 else "entries"
    if records:
        lost = (f"{records} whole record{'' if records == 1 else 's'} under it, "
                f"missing from the output")
    else:
        lost = f"each holds one fact of its record, {_one_fact_outcome(key, hits)}"
    return OffschemaSummary(
        "WARN" if any(hit.warn for hit in hits) else "INFO",
        f"{len(hits)} {code} {noun}: `{key}` is outside the {code} schema and "
        f"{_unwritten_reason(code, key)} -- {lost} (#817)",
        [f"entry {hit.element_idx}: "
         f"{PERSONAL_VALUE_EVIDENCE if hit.personal else _evidence_value(hit.value)}"
         for hit in hits[:FIELD_EVIDENCE_MAX_VALUES]])


def lint_offschema_fields(stage4: dict,
                          blocks: list[tuple[str, str]] | None = None,
                          subpoints: SubpointText | None = None) -> list[dict]:
    """A non-empty stage-4 value under a key that is in neither field schema
    (built-in or config, any `extract` flag), not in `fan_out._RENDERED_FIELDS`
    for its code, not stage-4 bookkeeping, and not a record list fan-out
    splits: nothing reads it, so it never reaches the document. One finding
    per (code, key). Date-named keys are left out unless
    `_is_offschema_date` says otherwise (two-thirds of the corpus's off-schema
    keys are dates a schema names differently).

    `blocks` (optional: the rendered docx, `w:ins` text included) grades each
    one-fact value (`_grade_value`): one its record's own line shows is not
    reported, one the document shows nowhere raises the finding to WARN
    (#1245). Without it the lint reads stage 4 alone, as before, and leaves
    out dates and Personal Data. `subpoints` (optional, with `blocks`): a
    value the page lacks but a tracked-deleted sub-point of its own entry
    offers (#1205) is `GRADE_SUBPOINT`, INFO with a note, not a loss."""
    declared_by_code = _declared_fields()
    document = _rendered_document(stage4, blocks, subpoints)
    groups: dict[tuple[str, str], list[OffschemaValue]] = {}
    for entry in _fields_entries(stage4):
        for key, hit in _offschema_values(entry, declared_by_code, document).items():
            groups.setdefault((entry.code, key), []).append(hit)
    return [_finding("offschema_fields", *_offschema_summary(code, key, hits))
            for (code, key), hits in sorted(groups.items())]


# --- implausible_year --------------------------------------------------------
#
# Given a two-digit year (`m/yy`, `m/d/yy`, `m/yy-yyyy`), the stage-4 model
# sometimes picks the wrong century: dates from the 2000s came back in the
# 1900s and rendered that way (pilot batch 2026-10-02: YOXXOH, WIANVH).
# Nothing after stage 4 can see it -- stage 6's own century pivot applies
# only to a raw two-digit string, and the value is four digits by then.

#: Under `TWO_DIGIT_YEAR_PIVOT` a two-digit yy <= 30 means 20yy, so a 19yy year
#: below 1930 is exactly a year no two-digit date can produce correctly -- and
#: no faculty member's own record predates it.
IMPLAUSIBLE_YEAR_FLOOR = 1900 + TWO_DIGIT_YEAR_PIVOT

#: A record more than this many years before the owner's earliest degree year
#: is implausible too, when that degree year is known.
DEGREE_YEAR_LEAD = 10

#: Academic degrees (PIPELINE_README.md): the code the owner's earliest degree
#: year is read from.
ACADEMIC_DEGREE_CODE = "B1"

_FOUR_DIGIT_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")


class YearFloor(NamedTuple):
    """The earliest plausible year for this owner, and where it came from."""
    year: int
    reason: str


def _leaf_strings(value: object) -> list[str]:
    """Every string and integer inside a field value, lists and objects
    flattened (`dates_attended` is sometimes `{start_date, end_date}`)."""
    if isinstance(value, Mapping):
        return [s for item in value.values() for s in _leaf_strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in _leaf_strings(item)]
    if isinstance(value, (str, int)):
        return [str(value)]
    return []


def _date_field_years(fields: Mapping[str, object]) -> list[tuple[str, int]]:
    """`(key, year)` for every four-digit year in a date-named field."""
    return [(key, int(match))
            for key, value in fields.items() if _DATE_NAMED_KEY_RE.search(key)
            for leaf in _leaf_strings(value)
            for match in _FOUR_DIGIT_YEAR_RE.findall(leaf)]


def _year_in_text(year: int, text: str) -> bool:
    """The entry's own text writes this year in four digits: the value is the
    source's, whatever it says. Bounded on the left only, because a range
    whose dash the source reader dropped fuses into one digit run
    ("1985-89" read as "198589"; web200's school and degree rows)."""
    return re.search(rf"(?<!\d){year}", text) is not None


#: "1985-89", "2011-2", "1993-994", "1986,88": a range or list whose later
#: year is written as the last one to three digits of its four-digit start's.
_RANGE_SHORTHAND_RE = re.compile(r"(?<!\d)(\d{4})\s*[-\u2013\u2014,]\s*(\d{1,3})(?!\d)")

#: A two-digit year token: two digits ending a number, right after a slash
#: (stage 4's own `_TWO_DIGIT_YEAR_PREFIX` shapes, `stage4/coercion.py`,
#: widened to any slash: "3/14/06", "0415/08", "6//12"), an apostrophe
#: ("'04"), a fiscal year ("FY97"), or a dot after a digit ("5.21.09").
#: Lookbehinds, so the day of "m/d/yy" does not consume the year's prefix.
_TWO_DIGIT_YEAR_TOKEN_RE = re.compile(
    r"(?:(?<=/)|(?<=['\u2018\u2019])|(?<=FY)|(?<=FY )|(?<=\d\.))(\d{2})(?!\d)",
    re.IGNORECASE)

#: "64-66": a range of two two-digit years standing alone -- not a run of
#: dash-joined numbers, where "3-24-11-26" (Mar 2024 to Nov 2026) has no
#: year "11".
_TWO_DIGIT_RANGE_RE = re.compile(r"(?<![\d\-/.])(\d{2})\s*[-\u2013]\s*(\d{2})(?![\d\-/])")

#: A two-digit year after a season word: "(Fall Sem., 06)".
_SEASON_TWO_DIGIT_YEAR_RE = re.compile(
    r"\b(?:spring|summer|fall|autumn|winter)\b\D{0,8}?(\d{2})(?!\d)", re.IGNORECASE)

#: A letter l or capital I that a scanned source has in place of a year's
#: leading 1 ("l987").
_OCR_LEADING_ONE_RE = re.compile(r"(?<![A-Za-z])[lI](?=\d{3}(?!\d))")


def _range_shorthand_ends(text: str) -> set[int]:
    """The end years of every range shorthand in `text`: the start's
    leading digits, completed by the written tail, moved one decade or
    century on when that falls before the start ("1998-02" ends 2002)."""
    ends = set()
    for start, tail in _RANGE_SHORTHAND_RE.findall(text):
        unit = 10 ** len(tail)
        end = int(start) // unit * unit + int(tail)
        ends.add(end + unit if end < int(start) else end)
    return ends


def _two_digit_years(text: str) -> set[int]:
    """Every two-digit year (0-99) `text` writes as a date token."""
    years = {int(yy) for pattern in (_TWO_DIGIT_YEAR_TOKEN_RE, _SEASON_TWO_DIGIT_YEAR_RE)
             for yy in pattern.findall(text)}
    for first, second in _TWO_DIGIT_RANGE_RE.findall(text):
        years |= {int(first), int(second)}
    return years


def _year_written(year: int, text: str) -> bool:
    """The entry's text states this year in its century: in four digits
    (`_year_in_text`), as a two-digit year token the shared century pivot
    reads as this year, or as a range shorthand's end. "9/68" states 1968 --
    the right century, so not implausible_year's (s7ab QZWBKQ: all 7 of its
    hits were such dates) -- and "11/02" states 2002, never 1902."""
    yy = year % 100
    return (_year_in_text(year, text)
            or (expand_two_digit_year(yy) == year and yy in _two_digit_years(text))
            or year in _range_shorthand_ends(text))


#: Two-digit year shapes only `_year_in_source` reads (#1585, batch YUYVIG:
#: 40 of its 44 false positives). Looser than `_two_digit_years`, whose
#: tokens also vouch for a century in implausible_year; here a wrongly read
#: token can only silence a finding. A dash-joined m-d-yy date ("3-30-00"),
#: alone, so "3-24-11-26" (Mar 2024 to Nov 2026) still has no year "11".
_DASHED_DATE_YEAR_RE = re.compile(r"(?<![\d\-/.])\d{1,2}-\d{1,2}-\s?(\d{2})(?![\d\-/])")
#: The two-digit tails of a list after a four-digit year, its range
#: shorthand or a two-digit range: "2014,15,16", "1975, 76, 78",
#: "2005-06, 16", "98-00,02,04" (`_RANGE_SHORTHAND_RE` reads only the first).
_YEAR_LIST_TAILS_RE = re.compile(
    r"(?<!\d)(?:\d{4}(?:-\d{2})?|\d{2}-\d{2})((?:\s*,\s*\d{2}(?!\d))+)")
#: A two-digit year after a month or term word ("Oct. 98", "June 05"), not
#: a day: one a comma, a four-digit year or a word follows ("May 13,",
#: "June 05 2010", "May 13 at").
_MONTH_TWO_DIGIT_YEAR_RE = re.compile(
    rf"(?<![a-z]){MONTH_PATTERN}\s*(\d{{2}})(?!\d|\s*,|\s*\d{{4}})(?=\s*(?:$|[^\w\s]))",
    re.IGNORECASE)
#: A two-digit year opening a range left open: "16- present", "16-", not a
#: number before a dash that opens a title ("Volume 20 - Title").
_OPEN_TWO_DIGIT_YEAR_RE = re.compile(
    r"(?<![\d\-/.])(\d{2})\s*[-–—]\s*(?:present|current|now|date|today|$|\))",
    re.IGNORECASE)
_SOURCE_ONLY_TWO_DIGIT_YEAR_RES = (_DASHED_DATE_YEAR_RE, _MONTH_TWO_DIGIT_YEAR_RE,
                                   _OPEN_TWO_DIGIT_YEAR_RE)
#: A range of two month-year dates written m-yy: "6-91 to 5-94", "4-17 - 8-22"
#: (#1585, batch NECRGC: 11 false WARNs on one run's grants). Each month is
#: 1-12, and a bare dash joins the two only with a space on both sides, so a
#: run of dash-joined numbers ("3-24-11-26") still states no year.
_MONTH_YEAR_RANGE_RE = re.compile(
    r"(?<![\d\-/.])(?:0?[1-9]|1[0-2])-(\d{2})"
    r"(?:\s+(?:to|through|thru|until)\s+|\s+-\s+)"
    r"(?:0?[1-9]|1[0-2])-(\d{2})(?![\d\-/])", re.IGNORECASE)


def _source_two_digit_years(text: str) -> set[int]:
    """`_two_digit_years`, plus the shapes only `_year_in_source` reads."""
    years = _two_digit_years(text)
    years |= {int(yy) for pattern in _SOURCE_ONLY_TWO_DIGIT_YEAR_RES
              for yy in pattern.findall(text)}
    for tails in _YEAR_LIST_TAILS_RE.findall(text):
        years |= {int(yy) for yy in re.findall(r"\d{2}", tails)}
    for first, second in _MONTH_YEAR_RANGE_RE.findall(text):
        years |= {int(first), int(second)}
    return years


def _year_in_source(year: int, text: str) -> bool:
    """The entry's text states this year in any century -- whether the
    century is right is implausible_year's question: its four digits
    anywhere, a scanned "l987" included, so a year fused into a longer digit
    run on either side counts ("04/081997", "Example20232024Total"); its
    last two digits as a two-digit year token, a stand-alone two-digit
    range or one of `_source_two_digit_years`'s shapes ("5/31/34" states
    2034, "64-66" both years, "3-30-00" 2000); or a range shorthand's end
    ("2011-2"); or a list item stage 4's span reader completes
    (`_written_spans`: the 2009 of "2001-06, -09", which stage 4 writes to
    `additional_dates`, #1342). Any source hyphen reads as "-"
    (`normalise_hyphens`)."""
    text = _OCR_LEADING_ONE_RE.sub("1", normalise_hyphens(text))
    return (str(year) in text or year % 100 in _source_two_digit_years(text)
            or year in _range_shorthand_ends(text)
            or any(year in (span.first, span.last)
                   for span in _written_spans(_span_source(text))))


def _earliest_degree_year(entries: list[_FieldsEntry]) -> int | None:
    """The earliest plausible degree year a B1 entry both extracts and writes
    in its own text -- a degree year that is itself a wrong century, or that
    the text never states, cannot set the floor."""
    years = [year for entry in entries if entry.code == ACADEMIC_DEGREE_CODE
             for _, year in _date_field_years(entry.fields)
             if year >= IMPLAUSIBLE_YEAR_FLOOR and _year_written(year, entry.text)]
    return min(years, default=None)


def _year_floor(entries: list[_FieldsEntry]) -> YearFloor:
    degree_year = _earliest_degree_year(entries)
    if (degree_year is not None
            and degree_year - DEGREE_YEAR_LEAD > IMPLAUSIBLE_YEAR_FLOOR):
        return YearFloor(degree_year - DEGREE_YEAR_LEAD,
                         f"{DEGREE_YEAR_LEAD} years before the earliest degree "
                         f"year, {degree_year}")
    return YearFloor(IMPLAUSIBLE_YEAR_FLOOR,
                     "no two-digit year resolves below it")


def _formatter_texts(stage5d: dict | None) -> dict[tuple, str]:
    """{span: the text a stage-5 formatter wrote for the whole entry} from
    the stage-5d artifact, stage 6's input, which also carries 5c's
    teaching prose. A span two entries share is dropped, as in
    `_stage4_evidence`; no artifact is no texts."""
    entries = (stage5d or {}).get("entries", [])
    span_counts = Counter(_span(e) for e in entries)
    texts = {}
    for e in entries:
        fields = e.get("extracted_fields")
        if not isinstance(fields, Mapping) or span_counts[_span(e)] != 1:
            continue
        text = " ".join(str(fields[key]) for key in _FORMATTED_KEYS if fields.get(key))
        if text:
            texts[_span(e)] = text
    return texts


def _year_renders(year: int, entry: _FieldsEntry,
                  formatted: Mapping[tuple, str]) -> bool:
    """Whether a stage-4 year can reach the page: not when a stage-5
    formatter rewrote the whole entry without it, since stage 6 renders that
    text and not the date field (EBYSBC MIFYLG 234: stage 4 wrote a 1900
    date the text does not have, 5c wrote the text's own year, and the docx
    shows 5c's)."""
    text = formatted.get((entry.element_idx, entry.element_idx_end))
    return text is None or _year_in_text(year, text)


#: A year above this is no date a CV record can carry: no grant, term or
#: appointment ends in the 22nd century. Fixed, not "now + N", so a run's
#: findings do not depend on the day it is doctored (§7.4); a typo just past
#: the current year ("2091") is not caught.
IMPLAUSIBLE_YEAR_CEILING = 2100


def _ceiling_finding(entry: _FieldsEntry, above: list[tuple[str, int]]) -> dict:
    """INFO when the entry's text writes every such year -- a source typo
    stage 4 copied faithfully, which a reviewer should still see (EBYSBC
    VNUAHA 175: an end year mistyped by its first digit) -- WARN when stage
    4 wrote one the text does not."""
    typo = all(_year_in_text(year, entry.text) for _, year in above)
    return _finding(
        "implausible_year", "INFO" if typo else "WARN",
        f"entry {entry.element_idx} ({entry.code}): "
        f"{', '.join(f'{key}={year}' for key, year in above)} -- after "
        f"{IMPLAUSIBLE_YEAR_CEILING}, no year a record can carry; "
        + ("the entry's text writes it, a source typo" if typo
           else "not written in the entry's text"),
        [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]])


def _page_text(blocks: list[tuple[str, str]] | None) -> str | None:
    """The rendered document's text, every paragraph and table, or None
    without a render."""
    return None if blocks is None else "\n".join(str(text or "") for _kind, text in blocks)


def _year_on_page(year: int, page: str | None) -> bool:
    """Whether a wrong-century year reaches the page in four digits. Stage 6
    writes a grant's duration as mm/yy when it has the month, so stage 4's
    "1916-03" for a source "3-16" renders "03/16", which a reader takes as
    2016 (#1585, NECRGC YIXQFB 2642, 2664, 2669, 2674, 2684). A year written
    anywhere on the page counts, so a hit elsewhere keeps the finding; no
    render is no evidence either way."""
    return page is None or _year_in_text(year, page)


def lint_implausible_year(stage4: dict, stage5d: dict | None = None,
                          blocks: list[tuple[str, str]] | None = None) -> list[dict]:
    """A year in a stage-4 date-named field that is below the owner's floor
    (`YearFloor`) and that the entry's own text never states
    (`_year_written`): a two-digit year given the wrong century, rendered as
    extracted. WARN, one finding per entry. Also a year above
    `IMPLAUSIBLE_YEAR_CEILING` (`_ceiling_finding`). A year a stage-5
    formatter replaced is not judged (`_year_renders`; optional `stage5d`),
    nor one the rendered document never prints (`_year_on_page`; optional
    `blocks`). Report-only: the value is not repaired. Code A is skipped,
    since its dates are personal data, not records."""
    entries = _fields_entries(stage4)
    floor = _year_floor(entries)
    formatted = _formatter_texts(stage5d)
    page = _page_text(blocks)
    findings = []
    for entry in entries:
        if entry.code == PERSONAL_DATA_CODE:
            continue
        years = [(key, year) for key, year in _date_field_years(entry.fields)
                 if _year_renders(year, entry, formatted)]
        bad = [f"{key}={year}" for key, year in years
               if year < floor.year and not _year_written(year, entry.text)
               and _year_on_page(year, page)]
        if bad:
            findings.append(_finding(
                "implausible_year", "WARN",
                f"entry {entry.element_idx} ({entry.code}): {', '.join(bad)} -- "
                f"before {floor.year} ({floor.reason}) and not written in the "
                f"entry's text; most likely a two-digit year given the wrong "
                f"century",
                [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]]))
        above = [(key, year) for key, year in years if year > IMPLAUSIBLE_YEAR_CEILING]
        if above:
            findings.append(_ceiling_finding(entry, above))
    return findings


# --- year_not_in_source -------------------------------------------------------
#
# The stage-4 model sometimes writes a year the entry never states, inside the
# plausible band implausible_year leaves alone, so it renders looking right:
# the start year of the entry before it in the same batch (EBYSBC VVRTUC
# 43/45: an open-ended "Month YYYY -" start), or a misread short date
# (HFAJCC 392: an mm/dd/yy start; YYVHNN 480: an M-YY-MM-YY range). Stage
# 4 now repairs part of this itself: the century repair (#1267) moves a 19yy
# year whose two digits the text carries, and `repair_year_not_in_source`
# (stage4/coercion.py, #1348) re-derives a dated year from a source date in
# the same month, which fixes HFAJCC 392 and VVRTUC 43 on new runs. This lint
# is the safety net for what those repairs cannot reach: bare years, M-YY-MM-
# YY runs (YYVHNN 480), and a dated value whose month the text gives no date
# for.

#: Codes year_not_in_source does not judge: code A (personal data, as in
#: implausible_year), and the publication codes. A citation's year renders
#: through stage 5d's citation and stage 5's PubMed record, and on the
#: 63-run EBYSBC farm none of the 8 publication hits was a wrong year: each
#: was a citation split across entries (its year on the next one), a
#: corrected source typo (a dropped or transposed digit) or a bare two-digit
#: year.
_YEAR_NOT_IN_SOURCE_SKIPPED_CODES = frozenset({PERSONAL_DATA_CODE, *PUBLICATION_CODES})


def lint_year_not_in_source(stage4: dict, stage5d: dict | None = None) -> list[dict]:
    """A year in a stage-4 date-named field, from the owner's floor up to
    `IMPLAUSIBLE_YEAR_CEILING` (implausible_year reports the years outside
    that band), that the entry's text does not state (`_year_in_source`):
    stage 4 took it from somewhere else. WARN, one finding per entry.
    Skipped: `_YEAR_NOT_IN_SOURCE_SKIPPED_CODES`, a year a stage-5
    formatter replaced (`_year_renders`), and the entry's group year, which
    the line the group opens with states (#1435). Report-only."""
    entries = _fields_entries(stage4)
    floor = _year_floor(entries)
    formatted = _formatter_texts(stage5d)
    findings = []
    for entry in entries:
        if entry.code in _YEAR_NOT_IN_SOURCE_SKIPPED_CODES:
            continue
        bad = [f"{key}={year}" for key, year in _date_field_years(entry.fields)
               if floor.year <= year <= IMPLAUSIBLE_YEAR_CEILING
               and not _year_in_source(year, entry.text)
               and str(year) != entry.group_year
               and _year_renders(year, entry, formatted)]
        if bad:
            findings.append(_finding(
                "year_not_in_source", "WARN",
                f"entry {entry.element_idx} ({entry.code}): {', '.join(bad)} -- "
                f"the entry's text states no such year, in four digits or as "
                f"a two-digit year; stage 4 took it from elsewhere",
                [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- multi_record_coverage ---------------------------------------------------
#
# Stage 4 asks for one record per entry. An entry whose text holds several --
# two dated roles in one society, two talks run together in one paragraph, a
# hospital post with the concurrent faculty rank in the next cell, three
# mentees on one line -- comes back as ONE record with no `stage4_records`,
# and nothing renders the rest (#1243; batch EBYSBC, 2026-10-02, class E1: 19
# verified findings on 17 CVs). `unrendered_records` cannot see it: it splits
# an entry on newlines, and these records share a line. This lint cuts the
# entry's text into record-shaped clauses, takes the clause the record covers
# best as the one it stands for, and looks for every other clause in the
# rendered document. A clause whose words the record holds is the record's
# own unless it writes a span the record lacks: a committee membership kept
# only as the office held inside it (X6, 2026-10-04: RINASX-10's three
# entries; VPMMFM-10, an entry stage 4 split into its two offices). That
# shape is the one judged on an entry stage 4 split into `stage4_records`.
# Report-only: nothing is split or asked again.

#: A clause the record does not stand for carries at least this many words
#: or years the record lacks, and they make up at least this share of the
#: clause's own words and years. Below either, the clause is the record's own
#: detail (a city, a second date), not another record. Tuned on the 63-run
#: EBYSBC/s7ab/pilot farm: a 0.5 share missed two verified losses whose second
#: clause repeats most of the first one's words (a national term after a
#: regional one in the same office, a second search committee in the same
#: department).
MULTI_RECORD_MIN_NEW = 2
MULTI_RECORD_NEW_SHARE = 0.4

#: How a left-out clause was found; the message names every shape but the
#: first. CLAUSE_NEW_WORDS: it carries words or years the record lacks.
#: CLAUSE_SPAN_OUTSIDE: the record holds each of its words, but it writes a
#: year outside every span the record's dates cover. That is a committee's
#: membership span with an office inside it, where stage 4 kept the office
#: ("<committee>, 2011-2016, Chair 2014-15"; X6 RINASX-10, three entries), or
#: an entry stage 4 split into its offices only (X6 VPMMFM-10). On a one-record
#: entry the clause the record stands for must also name a role the left-out
#: clause lacks: the same role written again at another time stays
#: unreported, as it is when its only new words are years.
CLAUSE_NEW_WORDS = "new_words"
CLAUSE_SPAN_OUTSIDE = "span_outside_record"
#: Codes CLAUSE_SPAN_OUTSIDE and the dated-event clause (`_is_dated_event`)
#: do not judge: a grant writes its own period beside the owner's role
#: period inside it, and its credit line beside its award line, and neither
#: is a second record (BMHBJZ 668, NTCULM 62, web31 455 on the farms).
_GRANT_CODES_UNJUDGED = frozenset(code for code, _title in _FUNDING_SECTIONS)

#: A year as written in a date: 1900-2099, not inside a longer number (a
#: patent or licence number).
_CLAUSE_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
#: The same, with a one- or two-digit end year ("1996-98", "2009-11") kept
#: in the date rather than opening the next clause. Two more shapes write a
#: year in two digits: a month and year ("7/05", "10/08"; not a day of
#: "m/d/yy", and not one run of slashed numbers) and an apostrophe year
#: ("Jul '96", with a straight or curly mark). RCBKFG CAOACN 32 and 64 date
#: every record that way, so the lint read no clause at all. Only in an entry
#: that writes no four-digit year: one that does dates its records that way,
#: and its two-digit dates are notes on the record ("no-cost extension
#: through 06/09", "Degree conferred 6/83", "the aftermath of 9/11"; three
#: false positives on the 126-run farm/batch corpus).
_DATE_YEAR_RE = re.compile(
    r"(?<!\d)(?P<year>(?:19|20)\d{2})(?:\s*[-–—]\s*\d{1,2})?(?!\d)"
    r"|(?<![\d/])(?:0?[1-9]|1[0-2])/(?P<slash_yy>\d{2})(?![\d/])"
    r"|(?<!\w)['\u2018\u2019](?P<apostrophe_yy>\d{2})(?!\d)")
#: Where a source table cell, line or pipe-joined cell ends: one part of an
#: entry holds one record or a run of them, never half of one.
_STRONG_SEPARATOR_RE = re.compile(r"\t|\n|\s\|\s")
#: The same, plus ';', for undated parts named by a title and an institution.
_SOFT_SEPARATOR_RE = re.compile(r"\t|\n|;|\s\|\s")
#: An undated part names a record when it carries a role or rank
#: (`TITLE_WORD_RE`) and an institution.
_INSTITUTION_WORD_RE = re.compile(
    r"\b(?:university|college|hospital|institute|school|cent(?:er|re)|society"
    r"|association|academy|foundation|council|committee|board|department|clinic"
    r"|program|agency|organization)\b", re.IGNORECASE)
#: A bracketed note ("[6 CME credits]") qualifies its record.
_BRACKET_NOTE_RE = re.compile(r"\[[^\]]*\]")
#: A label opening a part ("Role:", "Location:") names a field, not a value.
_PART_LABEL_RE = re.compile(r"(?:^|[\t\n;|])\s*([^\W\d_]+(?:\s+[^\W\d_]+)?)\s*:")
#: Words that say how the owner took part, or what happened to a record later,
#: never which record it is: a clause whose new words are only these is the
#: record's own detail ("Invited Speaker", "renewed <year>").
_NOT_A_RECORD_WORDS = frozenset({
    "invited", "speaker", "keynote", "presenter", "presented", "presentation",
    "nominated", "selected", "recognized", "renewal", "renewed", "recertified",
    "recertification", "expires", "expiration", "expired", "maintenance",
    "published", "edition"})
#: Connectives long enough to be a distinctive token ("through", "between").
_CLAUSE_CONNECTIVES = frozenset({
    "through", "about", "after", "before", "under", "while", "within", "which",
    "their", "there", "these", "those", "where", "other", "since", "until",
    "among", "between", "including", "during"})

#: The field a mentee code's record names its mentee in, and a person's name
#: there: two or more capitalised words ("Jane Q. Doe", "Ana Ruiz-Lee").
MENTEE_NAME_FIELD = "mentee_name"
_PERSON_NAME_RE = re.compile(r"^[A-Z][\w'’.-]*(?:\s+[A-Z][\w'’.-]*)+$")
_NAME_LIST_SEPARATOR_RE = re.compile(r";|,|\band\b|&")
#: The field a degree record files its year under.
DEGREE_YEAR_FIELD = "year"
#: The field each numbered credential's record files its one number under,
#: and such a number: five or more digits in a row.
_IDENTIFIER_FIELDS = MappingProxyType({"F1": "license_number", "M2D": "patent_number"})
_IDENTIFIER_NUMBER_RE = re.compile(r"\d{5,}")


class YearSpan(NamedTuple):
    """The first and last year one stage-4 record's values write."""
    first: int
    last: int


class RecordWords(NamedTuple):
    """The distinctive words and the years of a stage-4 record's values, and
    the year span of each record: one span, or one per `stage4_records`
    child that writes a year."""
    words: frozenset[str]
    years: frozenset[str]
    spans: tuple[YearSpan, ...]


class UncoveredClause(NamedTuple):
    """A clause the record does not stand for, the words the render check
    looks for (its words the record lacks when there are enough of them,
    else all its words), and which shape found it: CLAUSE_NEW_WORDS, or
    CLAUSE_SPAN_OUTSIDE for a clause whose words the record holds."""
    text: str
    years: frozenset[str]
    words: frozenset[str]
    shape: str = CLAUSE_NEW_WORDS


class OutputLines(NamedTuple):
    """Per rendered line, its distinctive words and its years."""
    words: list[set[str]]
    years: list[set[str]]


class MultiRecordVerdict(NamedTuple):
    """One entry's severity, message and evidence, in `_finding`'s positional
    order."""
    severity: str
    message: str
    evidence: list[str]


def _anchor_year(match: re.Match[str]) -> str:
    """The four-digit year a `_DATE_YEAR_RE` match writes; a two-digit year
    takes the shared century pivot, as stage 4 reads it."""
    if match.group("year"):
        return match.group("year")
    two_digits = match.group("slash_yy") or match.group("apostrophe_yy")
    return str(expand_two_digit_year(int(two_digits)))


def _date_anchors(text: str, two_digit_years: bool) -> list[DateAnchor]:
    """Each written date of the text: a run of years joined by date-only
    gaps (`join_date_anchors`), reading two-digit years only when
    `two_digit_years`. A month or day written before a year stays in the
    text around it; `has_payload` and `_clause_words` read past date words."""
    return join_date_anchors(text, (
        DateAnchor(match.start(), match.end(), frozenset({_anchor_year(match)}))
        for match in _DATE_YEAR_RE.finditer(text)
        if match.group("year") or two_digit_years))


def _names_title_and_institution(part: str) -> bool:
    return bool(TITLE_WORD_RE.search(part) and _INSTITUTION_WORD_RE.search(part))


def _is_dated_event(part: str, record_words: frozenset[str] | None) -> bool:
    """A part that writes a year and MULTI_RECORD_MIN_NEW or more distinctive
    words, none of them the record's: an event beside a role ("<committee>
    member; <named> Symposium in March, 2019", X6 RVTAQT-08). A part that
    shares a word with the record is the record's own head (a mentee's name
    and degree year, a residency's dates beside its director's line).
    `record_words` None judges no part an event."""
    if record_words is None or not _CLAUSE_YEAR_RE.search(part):
        return False
    words = _clause_words(part)
    return len(words) >= MULTI_RECORD_MIN_NEW and not words & record_words


def _record_clauses(text: str, record_words: frozenset[str] | None) -> list[Clause]:
    """The record-shaped clauses of an entry's text: its dated clauses when
    there are two or more, else its parts that each name a title and an
    institution or are a dated event (see `_is_dated_event`). A text with
    fewer than two dated clauses holds at most one dated event, so an event
    is a clause only beside a named part. Fewer than two means the text
    reads as one record."""
    two_digit_years = not _CLAUSE_YEAR_RE.search(text)
    dated = [clause for part in _STRONG_SEPARATOR_RE.split(text)
             for clause in date_clauses(part, _date_anchors(part, two_digit_years))]
    if len(dated) >= 2:
        return dated
    return [Clause(part, frozenset(_CLAUSE_YEAR_RE.findall(part)))
            for part in _SOFT_SEPARATOR_RE.split(text)
            if _names_title_and_institution(part) or _is_dated_event(part, record_words)]


def _clause_words(text: str) -> set[str]:
    """A clause's distinctive words (the render lints' 5+-letter tokens) less
    date words, connectives, a part's opening label and a bracketed note."""
    text = _BRACKET_NOTE_RE.sub(" ", text)
    labels = {token for match in _PART_LABEL_RE.finditer(text)
              for token in _long_word_tokens(match.group(1))}
    return {token for token in _long_word_tokens(text)
            if token not in labels and token not in _CLAUSE_CONNECTIVES
            and not DATE_WORD_RE.match(token)}


def _years_of(value: object) -> frozenset[str]:
    return frozenset(year for leaf in _leaf_strings(value)
                     for year in _CLAUSE_YEAR_RE.findall(leaf))


def _year_span(years: frozenset[str]) -> YearSpan | None:
    return YearSpan(int(min(years)), int(max(years))) if years else None


def _split_records(fields: Mapping[str, object]) -> list[Mapping[str, object]]:
    """Each `stage4_records` child that is a mapping, or the record itself
    when stage 4 did not split it."""
    children = fields.get(STAGE4_RECORDS_KEY)
    if isinstance(children, list) and children:
        return [child for child in children if isinstance(child, Mapping)]
    return [fields]


def _record_spans(fields: Mapping[str, object]) -> tuple[YearSpan, ...]:
    """The record's year span, or each `stage4_records` child's."""
    return tuple(span for span in map(_year_span, map(_years_of, _split_records(fields))) if span)


def _record_words(fields: Mapping[str, object]) -> RecordWords:
    leaves = _leaf_strings(fields)
    return RecordWords(
        frozenset(token for leaf in leaves for token in _long_word_tokens(leaf)),
        _years_of(fields), _record_spans(fields))


def _outside_every_span(years: frozenset[str], spans: tuple[YearSpan, ...]) -> bool:
    return bool(spans) and any(
        not any(span.first <= int(year) <= span.last for span in spans) for year in years)


def _dated_own_clause(clauses: list[Clause], words: list[set[str]],
                      record: RecordWords) -> int | None:
    """The clause the record's dates stand for: of the clauses whose years
    the record holds, the one sharing most words with it. It can differ from
    the clause sharing most words: a committee's membership span shares more
    words with the record than the office inside it whose dates the record
    holds ("<committee>, 2011-2016, Chair 2014-15")."""
    dated = [i for i, clause in enumerate(clauses)
             if clause.years and clause.years <= record.years]
    return max(dated, key=lambda i: len(words[i] & record.words)) if dated else None


def _span_outside(clause: Clause, clause_words: set[str], own_words: set[str] | None,
                  record: RecordWords) -> bool:
    """CLAUSE_SPAN_OUTSIDE for a clause whose words the record holds; on a
    one-record entry (`own_words` given) the clause the record's dates stand
    for names a role this one lacks."""
    return (bool(clause_words) and _outside_every_span(clause.years, record.spans)
            and not is_prose(clause.text)
            and (own_words is None or any(TITLE_WORD_RE.fullmatch(word)
                                          for word in own_words - clause_words)))


def _uncovered_clauses(clauses: list[Clause], record: RecordWords,
                       judge_spans: bool) -> list[UncoveredClause]:
    """The clauses other than the one the record covers best that carry enough
    of their own (see MULTI_RECORD_MIN_NEW) and are not prose; and, when
    `judge_spans`, the clauses other than the one the record's dates stand
    for whose words the record holds but whose span it lacks
    (CLAUSE_SPAN_OUTSIDE)."""
    words = [_clause_words(clause.text) for clause in clauses]
    own = max(range(len(clauses)), key=lambda i: len(words[i] & record.words))
    dated_own = _dated_own_clause(clauses, words, record) if judge_spans else None
    uncovered = []
    for i, clause in enumerate(clauses):
        new_words = words[i] - record.words
        if not new_words:
            if dated_own is not None and _span_outside(
                    clause, words[i], words[dated_own], record):
                uncovered.append(UncoveredClause(
                    clause.text, clause.years, frozenset(words[i]), CLAUSE_SPAN_OUTSIDE))
            continue
        if i == own or not new_words - _NOT_A_RECORD_WORDS:
            continue
        new = len(new_words) + len(clause.years - record.years)
        if (new < MULTI_RECORD_MIN_NEW
                or new < MULTI_RECORD_NEW_SHARE * (len(words[i]) + len(clause.years))
                or is_prose(clause.text)):
            continue
        checked = new_words if len(new_words) >= MULTI_RECORD_MIN_NEW else words[i]
        uncovered.append(UncoveredClause(clause.text, clause.years, frozenset(checked)))
    return uncovered


def _split_uncovered_clauses(clauses: list[Clause],
                             record: RecordWords) -> list[UncoveredClause]:
    """On an entry stage 4 split into `stage4_records`, the clauses whose
    words the records hold and that write a year outside every record's
    span (CLAUSE_SPAN_OUTSIDE). A clause with words of its own is not judged
    here: stage 4 splits an entry by its records, and leaves a record's
    detail words unfiled."""
    uncovered = []
    for clause in clauses:
        words = _clause_words(clause.text)
        if not words - record.words and _span_outside(clause, words, None, record):
            uncovered.append(UncoveredClause(
                clause.text, clause.years, frozenset(words), CLAUSE_SPAN_OUTSIDE))
    return uncovered


def _output_lines(blocks: list[tuple[str, str]]) -> OutputLines:
    lines = [line for _, text in blocks for line in str(text).split("\n") if line.strip()]
    return OutputLines([_long_word_tokens(line) for line in lines],
                       [set(_CLAUSE_YEAR_RE.findall(line)) for line in lines])


def _clause_rendered(clause: UncoveredClause, output: OutputLines) -> bool:
    """Whether one rendered line carries the clause: RENDER_TOKEN_OVERLAP of
    its words and, for a dated clause, every year it writes -- the same words
    beside other years are the same title held at another time, a different
    record."""
    return any(len(clause.words & words) >= RENDER_TOKEN_OVERLAP * len(clause.words)
               and clause.years <= years
               for words, years in zip(output.words, output.years))


def _clause_evidence(clauses: list[UncoveredClause]) -> list[str]:
    return [clause.text.strip(" \t,;.)-–—")[:FIELD_EVIDENCE_VALUE_CHARS]
            for clause in clauses[:FIELD_EVIDENCE_MAX_VALUES]]


def _shape_note(clauses: list[UncoveredClause]) -> str:
    """The shapes other than CLAUSE_NEW_WORDS that found these clauses, as a
    message suffix."""
    shapes = sorted({clause.shape for clause in clauses} - {CLAUSE_NEW_WORDS})
    return f" [{', '.join(shapes)}]" if shapes else ""


def _clause_verdict(entry: _FieldsEntry, output: OutputLines) -> MultiRecordVerdict | None:
    """WARN when a clause the record (or, on a split entry, each of its
    records) does not stand for is on no rendered line, INFO when each is
    on one (rendered by another entry, or fused into the record's row)."""
    record = _record_words(entry.fields)
    judged = entry.code not in _GRANT_CODES_UNJUDGED
    clauses = _record_clauses(entry.text, record.words if judged else None)
    if len(clauses) < 2:
        return None
    children = entry.fields.get(STAGE4_RECORDS_KEY)
    if children:
        uncovered = _split_uncovered_clauses(clauses, record) if judged else []
        records = f"{len(children)} stage-4 records"
    else:
        uncovered = _uncovered_clauses(clauses, record, judge_spans=judged)
        records = "one stage-4 record"
    if not uncovered:
        return None
    absent = [clause for clause in uncovered if not _clause_rendered(clause, output)]
    head = (f"entry {entry.element_idx} ({entry.code}): {len(clauses)} record-shaped "
            f"clauses, {records}")
    if absent:
        return MultiRecordVerdict(
            "WARN", f"{head}; {len(absent)} other clause(s) on no line of the output "
            f"(#1243){_shape_note(absent)}", _clause_evidence(absent))
    return MultiRecordVerdict(
        "INFO", f"{head}; the other clause(s) are in the output (#1243){_shape_note(uncovered)}",
        _clause_evidence(uncovered))


def _person_names(value: object) -> list[str]:
    """The items of a `mentee_name` value that read as a person's name."""
    if not isinstance(value, str):
        return []
    return [item for item in _NAME_LIST_SEPARATOR_RE.split(value)
            if _PERSON_NAME_RE.match(item.strip())]


def _identifier_numbers(text: str) -> set[str]:
    return set(_IDENTIFIER_NUMBER_RE.findall(text))


def _fused_values_verdict(entry: _FieldsEntry, head: str,
                          absent: list[str]) -> MultiRecordVerdict:
    """WARN when a value the one record fuses is on no rendered line, INFO
    when each is on one."""
    evidence = [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]]
    if absent:
        return MultiRecordVerdict(
            "WARN", f"{head}; {len(absent)} on no line of the output (#1243)", evidence)
    return MultiRecordVerdict(
        "INFO", f"{head}; each is on a line of the output (#1243)", evidence)


def _identifier_verdict(entry: _FieldsEntry, head: str,
                        output_digits: str) -> MultiRecordVerdict | None:
    """Two or more licence or patent numbers in the text of an F1/M2D entry
    whose number field holds fewer: WARN when one is in neither the record
    nor the document."""
    number_field = _IDENTIFIER_FIELDS.get(entry.code)
    if not number_field:
        return None
    numbers = _identifier_numbers(entry.text)
    filed = _identifier_numbers(str(entry.fields.get(number_field) or ""))
    if len(numbers) < 2 or len(filed) >= len(numbers):
        return None
    held = {n for leaf in _leaf_strings(entry.fields) for n in _identifier_numbers(leaf)}
    lost = [n for n in numbers - held if n not in output_digits]
    return MultiRecordVerdict(
        "WARN" if lost else "INFO",
        f"{head} for {len(numbers)} numbers; {len(lost)} in neither the record nor "
        f"the output (#1243)", [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]])


def _mentee_verdict(entry: _FieldsEntry, head: str,
                    output: OutputLines) -> MultiRecordVerdict | None:
    """Two or more mentees in one record's `mentee_name`. A mentee is on the
    output when one rendered line carries RENDER_TOKEN_OVERLAP of their
    name's 5+-letter words; a name with none cannot be checked and counts as
    on it."""
    names = _person_names(entry.fields.get(MENTEE_NAME_FIELD))
    if len(names) < 2:
        return None
    absent = [name for name in names if not _clause_rendered(
        UncoveredClause(name, frozenset(), frozenset(_long_word_tokens(name))), output)]
    return _fused_values_verdict(entry, f"{head} naming {len(names)} mentees", absent)


def _degree_year_verdict(entry: _FieldsEntry, head: str,
                         output: OutputLines) -> MultiRecordVerdict | None:
    """Two or more years in a degree record's `year`. A year is on the output
    when one rendered line carries it and RENDER_TOKEN_OVERLAP of the
    record's other words (its degree, institution, discipline)."""
    if entry.code != ACADEMIC_DEGREE_CODE:
        return None
    years = sorted(set(_CLAUSE_YEAR_RE.findall(str(entry.fields.get(DEGREE_YEAR_FIELD) or ""))))
    if len(years) < 2:
        return None
    words = frozenset(token for key, value in entry.fields.items() if key != DEGREE_YEAR_FIELD
                      for leaf in _leaf_strings(value) for token in _long_word_tokens(leaf))
    absent = [year for year in years
              if not _clause_rendered(UncoveredClause(year, frozenset({year}), words), output)]
    return _fused_values_verdict(entry, f"{head} for {len(years)} degree years", absent)


def _fused_verdict(entry: _FieldsEntry, output: OutputLines,
                   output_digits: str) -> MultiRecordVerdict | None:
    """One record that holds several in its values: licence or patent
    numbers, mentees, or degree years. WARN when one of them is on no line
    of the rendered document, INFO when they render fused into the record."""
    head = f"entry {entry.element_idx} ({entry.code}): stage 4 returned one record"
    return (_identifier_verdict(entry, head, output_digits)
            or _mentee_verdict(entry, head, output)
            or _degree_year_verdict(entry, head, output))


#: Codes the multi-record lint does not judge: offschema_fields' set, plus
#: Personal Data named on its own, so the lint keeps skipping A's contact lines
#: even if offschema_fields starts judging A (#1245).
_MULTI_RECORD_SKIPPED_CODES = _OFFSCHEMA_SKIPPED_CODES | frozenset({PERSONAL_DATA_CODE})


def lint_multi_record_coverage(stage4: dict, blocks: list[tuple[str, str]]) -> list[dict]:
    """A stage-4 entry whose text holds several records while stage 4
    returned one record and no `stage4_records` (#1243): two or more dated
    clauses, or parts that each name a title and an institution (with any
    dated event beside them), of which the record stands for one; or one
    record holding several mentees, degree years or licence/patent numbers.
    On an entry with `stage4_records`, only a clause whose words the records
    hold and whose year lies outside every record's span (CLAUSE_SPAN_OUTSIDE).
    One finding per entry; WARN when
    a clause it left out, or one of the values it fused, is on no line of the
    rendered document (track changes included), INFO otherwise. Skips the
    codes `offschema_fields` skips (the section writes the entry's text, a
    stage-5 formatter rewrites it whole, or it is personal data). An entry
    stage 6's fan-out splits needs no skip of its own: fan-out splits a
    record list only when the list's values hold every word of the entry's
    text, so every clause is covered; it also splits `stage4_records`,
    whose clauses the span shape reads against the rows fan-out renders."""
    output = _output_lines(blocks)
    output_digits = _LINE_SENTINEL.join(
        re.sub(r"\D", "", line) for _, text in blocks for line in str(text).split("\n"))
    findings = []
    for entry in _fields_entries(stage4):
        if not entry.code or entry.code in _MULTI_RECORD_SKIPPED_CODES or not entry.fields:
            continue
        verdict = _clause_verdict(entry, output)
        if not verdict and not entry.fields.get(STAGE4_RECORDS_KEY):
            verdict = _fused_verdict(entry, output, output_digits)
        if verdict:
            findings.append(_finding("multi_record_coverage", *verdict))
    return findings


# --- grant_boundary ----------------------------------------------------------
#
# Stage 2 cuts a grant list into records, and a cut one line or row off makes
# every grant after it carry the next grant's title, or the PI, effort and
# period of the grant before it (#1226; batch EBYSBC, 2026-10-02, class E5: 11
# CVs). Each record still extracts and renders, so no loss lint sees it. The
# shapes below are what the cut leaves in the stage-4 entries of one grant
# list. Report-only: nothing is re-cut.

#: The codes stage 6 renders as grants, in the funding subsections' order.
GRANT_CODES = tuple(code for code, _title in _FUNDING_SECTIONS)
#: A label opening an entry's first line or cell ("Agency:", "Grant Title:",
#: "P.I.:", "% Effort:", "Current position:"), and the same label anywhere a
#: line or cell starts. Shared by `grant_boundary` and `record_boundary`.
#: The label cannot run across a tab, newline or " | ", so matching the
#: whole text reads only its first line or cell.
_ENTRY_LABEL = r"[\s*]*([A-Za-z%][A-Za-z.%#/ ]{0,24}?)\s*:"
_ENTRY_HEAD_LABEL_RE = re.compile(rf"^{_ENTRY_LABEL}")
_ENTRY_LINE_LABEL_RE = re.compile(rf"(?:^|\t|\n|\s\|\s){_ENTRY_LABEL}")
#: Labels that name a grant's people or effort. A grant record opens with its
#: sponsor, number, title or dates; an entry whose first line is one of these
#: holds the tail of the record before it (EBYSBC CXRYCF, CTWLTR).
GRANT_PERSONNEL_LABELS = frozenset({
    "pi", "p.i.", "pi name", "personnel", "percent effort", "% effort", "effort"})
#: The fields that name a grant's sponsor, its title, and its period.
GRANT_SOURCE_FIELDS = ("agency", "grant_number")
GRANT_TITLE_FIELD = "title"
GRANT_DATE_FIELDS = ("start_date", "end_date")
#: The fields that hold a record's detail rather than name it.
GRANT_DETAIL_FIELDS = ("pi_name", "pi_role", "percent_effort", *GRANT_DATE_FIELDS,
                       "total_funding", "total_funding_requested")
#: A grant list's record shape is its first entry's opening label, carried by
#: at least GRANT_HEAD_LABEL_MIN_COUNT entries and GRANT_HEAD_LABEL_MIN_SHARE
#: of the list. A list this long can end in a title its record lost. On the 63-run EBYSBC/s7ab/pilot
#: farm a drifted list keeps under half its entries on the first label (ZCTARO:
#: 12 of 26), so the share is a third.
GRANT_LIST_MIN_ENTRIES = 3
GRANT_HEAD_LABEL_MIN_COUNT = 2
GRANT_HEAD_LABEL_MIN_SHARE = 1 / 3
#: An entry after the first of its list that names no sponsor, number or title
#: is a record's stray tail when it carries this many words (a description
#: paragraph) or this many detail fields; shorter, it is a year or a
#: sub-heading line ("Funded Training Grants").
GRANT_ORPHAN_MIN_WORDS = 12
GRANT_ORPHAN_MIN_DETAIL_FIELDS = 2
#: A list's line-order shape is a sponsor or number line, then the title,
#: held by as many entries as a label shape needs. Any entry may hold it, not
#: the first only: RVTAQT's first grant is a whole record of another order.
#: A title is found by its first GRANT_TITLE_PREFIX_CHARS characters with
#: whitespace dropped, and only when it has GRANT_TITLE_MIN_CHARS: stage 4
#: trims or re-punctuates a long title's tail, not its opening words.
GRANT_TITLE_PREFIX_CHARS = 20
GRANT_TITLE_MIN_CHARS = 8
#: A sponsor or number shorter than this ("VA", "NIH") is found inside too
#: many titles to place a line.
GRANT_SOURCE_MIN_CHARS = 3
#: A line or cell break inside an entry's text: tab, newline, or " | ".
_GRANT_SEGMENT_RE = re.compile(r"\t|\n|\s\|\s")


class ListEntry(NamedTuple):
    """One stage-4 entry of a heading's list as the boundary lints read it
    (`grant_boundary` over the grant lists, `record_boundary` over the
    others): its first line's label (lowercased, '' when it opens with none)
    and every label that starts one of its lines or cells."""
    element_idx: object
    code: str
    text: str
    fields: Mapping[str, object]
    head_label: str
    line_labels: frozenset[str]


def _normalized_label(label: str) -> str:
    return " ".join(label.lower().split())


def _list_entry(raw: dict) -> ListEntry:
    text = str(raw.get("text") or "")
    fields = raw.get("extracted_fields")
    head = _ENTRY_HEAD_LABEL_RE.match(text.strip())
    return ListEntry(
        raw.get("element_idx_start"), str(raw.get("taxonomy_code") or ""), text,
        fields if isinstance(fields, Mapping) else {},
        _normalized_label(head.group(1)) if head else "",
        frozenset(_normalized_label(m.group(1)) for m in _ENTRY_LINE_LABEL_RE.finditer(text)))


def _heading_lists(stage4: dict, grants: bool) -> list[list[ListEntry]]:
    """Runs of consecutive entries filed under one heading, the lists stage 2
    cut into records: of grant codes when `grants`, else of every other code.
    An entry of the other kind closes a run."""
    lists: list[list[ListEntry]] = []
    heading = None
    for raw in stage4.get("entries", []):
        code = raw.get("taxonomy_code")
        if not code or (code in GRANT_CODES) != grants:
            heading = None
            continue
        this = tuple(raw.get("hierarchy") or [])
        if heading is None or this != heading:
            lists.append([])
        heading = this
        lists[-1].append(_list_entry(raw))
    return lists


def _grant_lists(stage4: dict) -> list[list[ListEntry]]:
    return _heading_lists(stage4, grants=True)


def _filled(fields: Mapping[str, object], keys: tuple[str, ...] | str) -> bool:
    keys = (keys,) if isinstance(keys, str) else keys
    return any(fields.get(key) not in (None, "", [], {}) for key in keys)


def _source_half(fields: Mapping[str, object]) -> bool:
    """A sponsor or number with no title and no period: half a record."""
    return (_filled(fields, GRANT_SOURCE_FIELDS) and not _filled(fields, GRANT_TITLE_FIELD)
            and not _filled(fields, GRANT_DATE_FIELDS))


def _title_half(fields: Mapping[str, object]) -> bool:
    return _filled(fields, GRANT_TITLE_FIELD) and not _filled(fields, "agency")


def _split_pairs(grants: list[ListEntry]) -> dict[int, str]:
    """Two neighbours, one holding a sponsor or number with no title or
    period, the other a title with no sponsor: one record cut in two."""
    reasons = {}
    for i, (first, second) in enumerate(zip(grants, grants[1:])):
        if ((_source_half(first.fields) and _title_half(second.fields))
                or (_title_half(first.fields) and _source_half(second.fields))):
            reasons[i] = (f"it and entry {second.element_idx} split one record: one has "
                          f"the sponsor or number, the other the title")
    return reasons


def _personnel_heads(grants: list[ListEntry]) -> dict[int, str]:
    return {i: f"its first line is the '{grant.head_label}' line, which closes a record"
            for i, grant in enumerate(grants) if grant.head_label in GRANT_PERSONNEL_LABELS}


def _head_label_drift(grants: list[ListEntry]) -> dict[int, str]:
    """In a list whose records open with the first entry's label, an entry
    that opens instead with a label those records carry mid-record."""
    first = grants[0].head_label
    if not first:
        return {}
    opening = [grant for grant in grants if grant.head_label == first]
    if len(opening) < max(GRANT_HEAD_LABEL_MIN_COUNT, GRANT_HEAD_LABEL_MIN_SHARE * len(grants)):
        return {}
    inner = frozenset().union(*(grant.line_labels for grant in opening)) - {first}
    return {i: (f"its records open with '{first}:', this entry with '{grant.head_label}:', "
                f"a label from inside them")
            for i, grant in enumerate(grants) if grant.head_label in inner}


class GrantLineOrder(NamedTuple):
    """Where a grant entry's own values sit among its lines: does its first
    line hold its title, its sponsor or number, and does a later line hold
    the title or a sponsor or number."""
    title_first: bool
    source_first: bool
    title_later: bool
    source_later: bool


def _grant_line_order(grant: ListEntry) -> GrantLineOrder:
    raw_segments = _GRANT_SEGMENT_RE.split(grant.text.strip())
    segments = [squash(segment) for segment in raw_segments]
    head = _ENTRY_HEAD_LABEL_RE.match(raw_segments[0])
    first = squash(raw_segments[0][head.end():]) if head else segments[0]
    rest = "".join(segments[1:])
    title = squash(grant.fields.get(GRANT_TITLE_FIELD) or "")[:GRANT_TITLE_PREFIX_CHARS]
    if len(title) < GRANT_TITLE_MIN_CHARS:
        title = ""
    sources = [squash(grant.fields.get(key) or "") for key in GRANT_SOURCE_FIELDS]
    sources = [source for source in sources if len(source) >= GRANT_SOURCE_MIN_CHARS]
    return GrantLineOrder(
        bool(title) and first.startswith(title),
        any(source in segments[0] for source in sources),
        bool(title) and title in rest,
        any(source in rest for source in sources))


def _titleless(grant: ListEntry) -> bool:
    return (_filled(grant.fields, GRANT_SOURCE_FIELDS)
            and not _filled(grant.fields, GRANT_TITLE_FIELD))


def _line_order_drift(grants: list[ListEntry]) -> dict[int, str]:
    """In a list whose records open with a sponsor or number line and carry
    the title on a later line, a run of entries that each open with a title
    and then a sponsor or number line, starting right after an entry that
    names a sponsor or number but no title: the cut gave each title to the
    next record's sponsor (X6 RVTAQT-01). The titleless entry is the record
    whose title opens the run; an entry of that order with no titleless
    record before the run is a record of its own."""
    orders = [_grant_line_order(grant) for grant in grants]
    shaped = sum(order.source_first and order.title_later for order in orders)
    if shaped < max(GRANT_HEAD_LABEL_MIN_COUNT, GRANT_HEAD_LABEL_MIN_SHARE * len(grants)):
        return {}
    reasons = {}
    for i, order in enumerate(orders[1:], start=1):
        if not (order.title_first and order.source_later and not order.source_first):
            continue
        if i - 1 in reasons:
            reasons[i] = ("its records open with a sponsor or number line; this entry, like "
                          "the one before it, opens with a title and then a sponsor line")
        elif _titleless(grants[i - 1]):
            reasons[i - 1] = f"it holds no title, and entry {grants[i].element_idx} opens with one"
            reasons[i] = ("its records open with a sponsor or number line, this entry with a "
                          "title and then a sponsor line: the title of the record before it")
    return reasons


def _orphans(grants: list[ListEntry]) -> dict[int, str]:
    """An entry after the first that names no sponsor, number or title but
    carries a record's detail; and a list's last entry, when it holds only a
    title while its siblings name a sponsor, number or period: the title its
    record lost."""
    reasons = {}
    for i, grant in enumerate(grants[1:], start=1):
        if _filled(grant.fields, (*GRANT_SOURCE_FIELDS, GRANT_TITLE_FIELD)):
            continue
        details = sum(_filled(grant.fields, key) for key in GRANT_DETAIL_FIELDS)
        if (len(grant.text.split()) >= GRANT_ORPHAN_MIN_WORDS
                or details >= GRANT_ORPHAN_MIN_DETAIL_FIELDS):
            reasons[i] = "it names no sponsor, number or title: another record's tail"
    last = grants[-1]
    if (len(grants) >= GRANT_LIST_MIN_ENTRIES
            and {key for key in last.fields if _filled(last.fields, key)} == {GRANT_TITLE_FIELD}
            and any(_filled(grant.fields, (*GRANT_SOURCE_FIELDS, *GRANT_DATE_FIELDS))
                    for grant in grants[:-1])):
        reasons.setdefault(len(grants) - 1,
                           "the list's last entry holds only a title, which its record lost")
    return reasons


def _grant_boundary_reasons(grants: list[ListEntry]) -> dict[int, list[str]]:
    """Every shape `grant_boundary` finds in one grant list, by the entry's
    position in it, in the order its finding names them. Pure, so
    `record_cut_in_two` can leave the entries named here to this lint."""
    reasons: dict[int, list[str]] = {}
    for shape in (_split_pairs, _personnel_heads, _head_label_drift, _line_order_drift,
                  _orphans):
        for i, reason in shape(grants).items():
            reasons.setdefault(i, []).append(reason)
    return reasons


def lint_grant_boundary(stage4: dict) -> list[dict]:
    """A grant list stage 2 cut one line or row off (#1226; EBYSBC class E5):
    neighbours that split one record between them (`_split_pairs`), an entry
    whose first line is a PI or effort line (`_personnel_heads`), an entry
    opening with a label its siblings carry mid-record (`_head_label_drift`),
    or a stray tail or title (`_orphans`). WARN, one finding per entry,
    naming every shape it shows. Reads stage 4 only: the grants render, with
    each other's values. Not judged: a list cut at a stage-2 batch boundary
    as such, since stage 2 records no batch cuts."""
    findings = []
    for grants in _grant_lists(stage4):
        reasons = _grant_boundary_reasons(grants)
        for i in sorted(reasons):
            grant = grants[i]
            findings.append(_finding(
                "grant_boundary", "WARN",
                f"entry {grant.element_idx} ({grant.code}): grant record boundary off -- "
                f"{'; '.join(reasons[i])} (#1226)",
                [grant.text[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- record_boundary ---------------------------------------------------------
#
# The same stage-2 cut outside the grant lists: an entry that opens with a
# labelled line ("Current position:", "Description:", "Inventors:") its list's
# records carry inside them holds the tail of the record before it (X6 IEUPKK
# 438/444/466/467, a mentee's current position opening the next mentee's
# entry, class E5). The record before renders without that line, or both
# render with it. Report-only. Grant lists are `grant_boundary`'s.

#: A label is a list's inner line when this many of its other entries carry
#: it after their first line, and this share of the list, and at least twice
#: as many as open with it (a mentee list that drifted twice: 6 carry it,
#: 2 open with it).
RECORD_INNER_LABEL_MIN_COUNT = 2
RECORD_INNER_LABEL_MIN_SHARE = 1 / 3
RECORD_INNER_LABEL_MIN_RATIO = 2


def _inner_label_heads(entries: list[ListEntry]) -> dict[int, str]:
    reasons = {}
    for i, entry in enumerate(entries[1:], start=1):
        label = entry.head_label
        others = [other for j, other in enumerate(entries) if j != i]
        carriers = sum(label in other.line_labels and other.head_label != label
                       for other in others)
        openers = sum(other.head_label == label for other in others)
        if (carriers >= max(RECORD_INNER_LABEL_MIN_COUNT,
                            RECORD_INNER_LABEL_MIN_SHARE * len(entries))
                and carriers >= RECORD_INNER_LABEL_MIN_RATIO * openers):
            reasons[i] = (f"it opens with '{label}:', a line {carriers} of its list's records "
                          f"carry inside them: the tail of the record before it")
    return reasons


def lint_record_boundary(stage4: dict) -> list[dict]:
    """A non-grant list stage 2 cut one line off (X6 class E5): an entry after
    the first that opens with a labelled line its siblings carry mid-record.
    WARN, one finding per entry. Reads stage 4 only. Not judged: an
    unlabelled line on the wrong side of a cut (IEUPKK 113, 924), whose
    field-order test measured mostly false positives (doctor/PRECISION.md,
    X6-grant)."""
    findings = []
    for entries in _heading_lists(stage4, grants=False):
        for i, reason in sorted(_inner_label_heads(entries).items()):
            entry = entries[i]
            findings.append(_finding(
                "record_boundary", "WARN",
                f"entry {entry.element_idx} ({entry.code}): record boundary off -- {reason}",
                [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- record_cut_in_two ------------------------------------------------------------
#
# The same stage-2 cut with no label to read: one record's lines cut into two
# neighbouring entries, so each renders as a partial record (#1226). Its two
# shapes: the halves of one record, each filling some of the fields the
# list's other records carry and together nearly all of them, and a record's
# closing sentence filed as a record of its own. The dates do not move and
# every line renders whole, so neither `record_date_shift` nor the coverage
# lints can see it, and no labelled line opens the second half, which is
# what `record_boundary` reads. Report-only: nothing is re-cut.

#: One finding's severity, set in one place. WARN: 17 of 23 held-out hits
#: were judged true, blind (CUT-1 in doctor/PRECISION.md).
RECORD_CUT_SEVERITY = "WARN"
#: A heading's records of one kind: the grant codes pool (a split grant's
#: halves can be coded M2A and M2B), and any other code groups with the
#: codes that share its first two characters (N3A with N3B, M2D alone).
_GRANT_FAMILY = "grant"
_FAMILY_PREFIX_CHARS = 2
#: A family judged has this many entries in its list: with fewer, the other
#: records cannot say which fields a record carries.
RECORD_CUT_MIN_FAMILY = 4
#: Prose fields: a record's sentences, which a half may hold either way.
RECORD_CUT_PROSE_KEYS = frozenset({"notes", "description", "narrative"})
#: The list's usual fields are those this share of the family's other
#: entries fill, and at least this many of them (with RECORD_CUT_MIN_FAMILY
#: entries, the share alone already asks for two).
RECORD_CUT_USUAL_SHARE = 0.6
RECORD_CUT_USUAL_MIN_HOLDERS = 2
#: A list judged carries at least this many usual fields: the fewer there
#: are, the more often two small whole records fill complementary ones. At
#: four the prototype fired on 47 runs of its 191-run corpus, at five on 23,
#: before leaving entries to the boundary lints (2026-10-19).
RECORD_CUT_MIN_USUAL_FIELDS = 5
#: Two halves of one record: the smaller fills at most this share of the
#: usual fields, the two share at most this many, and together they leave
#: at most this many unfilled.
RECORD_CUT_FRAGMENT_MAX_SHARE = 0.5
RECORD_CUT_MAX_SHARED_FIELDS = 1
RECORD_CUT_MAX_UNFILLED_FIELDS = 1
#: A list whose other records open the same way, on at least this share of
#: them, starts a record with each such line: a second half opening that
#: way is a record of its own.
RECORD_CUT_OPENING_SHARE = 2 / 3
#: A closing sentence fills at most this many fields, prose aside, and
#: follows a record filling at least this share of the usual fields.
RECORD_CUT_TAIL_MAX_FIELDS = 1
RECORD_CUT_TAIL_HEAD_MIN_SHARE = 0.5
#: A sentence has at least this many words; one that neither opens with a
#: sentence opener nor ends in sentence punctuation reads as a title, and
#: one with fewer than this share of its 4+-letter words lowercase reads as
#: a title or a name list.
RECORD_CUT_TAIL_MIN_WORDS = 12
RECORD_CUT_TAIL_LOWERCASE_SHARE = 0.6
_SENTENCE_OPENERS = frozenset({"this", "these", "to"})
_SENTENCE_ENDS = (".", "!", "?")
#: Closing quotes, brackets and whitespace after a sentence's last mark.
_TRAILING_CLOSERS_RE = re.compile(r"[\s\"'\u201d\u2019)\]]+$")
#: How an entry's first line opens: a date (a year, "9/2004", "Sept. 2004",
#: "May 3, 2004", "Fall 04"), a list number ("3." or "(3)"), a label
#: (`ListEntry.head_label`), or none of them.
_DATE_OPENING_RE = re.compile(
    rf"^\(?(?:(?:19|20)\d{{2}}\b|\d{{1,2}}[/.\-]\d{{1,4}}"
    rf"|{MONTH_PATTERN}\s*,?\s*(?:\d{{1,2}},?\s*)?(?:19|20)?\d{{2}})",
    re.IGNORECASE)
_NUMBERED_OPENING_RE = re.compile(r"^(?:\d{1,3}\.|\(\d{1,3}\))\s")
OPENING_DATE = "date"
OPENING_NUMBERED = "numbered"
OPENING_OTHER = "other"
_OPENING_LABEL_PREFIX = "label:"


class FamilyEntry(NamedTuple):
    """One entry of a family in a heading list, as `record_cut_in_two` reads it:
    its position in the list (neighbours are one apart), its position among
    stage 4's entries (the findings' order), and the fields it fills less
    stage-4 bookkeeping and prose."""
    entry: ListEntry
    slot: int
    order: int
    fields: frozenset[str]


class CutFragment(NamedTuple):
    """An entry `record_cut_in_two` reports, the neighbour it was cut from, and
    the finding's message."""
    order: int
    fragment: ListEntry
    partner: ListEntry
    message: str


def _hierarchy_runs(stage4: dict) -> list[list[tuple[int, ListEntry]]]:
    """Runs of consecutive stage-4 entries with one heading path, whatever
    their codes, each entry with its position among stage 4's entries."""
    runs: list[list[tuple[int, ListEntry]]] = []
    heading: tuple | None = None
    for order, raw in enumerate(stage4.get("entries", [])):
        this = tuple(raw.get("hierarchy") or [])
        if not runs or this != heading:
            runs.append([])
        heading = this
        runs[-1].append((order, _list_entry(raw)))
    return runs


def _record_family(code: str) -> str | None:
    # The codes `multi_record_coverage` skips, for the same reasons: a
    # section that renders the entry's text, a formatter that rewrites it
    # whole, and Personal Data, whose entries are one value each.
    if not code or code in _MULTI_RECORD_SKIPPED_CODES:
        return None
    return _GRANT_FAMILY if code in GRANT_CODES else code[:_FAMILY_PREFIX_CHARS]


def _record_fields(entry: ListEntry) -> frozenset[str]:
    unread = {STAGE4_RECORDS_KEY, *_stage4_bookkeeping_keys(entry.code), *RECORD_CUT_PROSE_KEYS}
    return frozenset(key for key in entry.fields
                     if key not in unread and _filled(entry.fields, key))


def _code_families(run: list[tuple[int, ListEntry]]) -> list[list[FamilyEntry]]:
    """A heading list's families of at least RECORD_CUT_MIN_FAMILY entries."""
    families: dict[str, list[FamilyEntry]] = {}
    for slot, (order, entry) in enumerate(run):
        family = _record_family(entry.code)
        if family:
            families.setdefault(family, []).append(
                FamilyEntry(entry, slot, order, _record_fields(entry)))
    return [members for members in families.values() if len(members) >= RECORD_CUT_MIN_FAMILY]


def _usual_fields(members: list[FamilyEntry], left_out: tuple[int, ...]) -> frozenset[str]:
    """The fields the family's entries other than `left_out` carry."""
    others = [member.fields for i, member in enumerate(members) if i not in left_out]
    counts = Counter(key for fields in others for key in fields)
    floor = max(RECORD_CUT_USUAL_MIN_HOLDERS, RECORD_CUT_USUAL_SHARE * len(others))
    return frozenset(key for key, holders in counts.items() if holders >= floor)


def _record_opening(entry: ListEntry) -> str:
    text = entry.text.strip()
    if _DATE_OPENING_RE.match(text):
        return OPENING_DATE
    if _NUMBERED_OPENING_RE.match(text):
        return OPENING_NUMBERED
    if entry.head_label:
        return _OPENING_LABEL_PREFIX + entry.head_label
    return OPENING_OTHER


def _opens_own_record(members: list[FamilyEntry], first: int) -> bool:
    """The second of the pair at `first` opens the way the family's other
    entries mostly do, so it starts a record of its own."""
    openings = [_record_opening(member.entry) for i, member in enumerate(members)
                if i not in (first, first + 1)]
    shared = Counter(opening for opening in openings if opening != OPENING_OTHER).most_common(1)
    return bool(shared) and (shared[0][1] >= RECORD_CUT_OPENING_SHARE * len(openings)
                             and _record_opening(members[first + 1].entry) == shared[0][0])


def _splits_usual_fields(part: frozenset[str], rest: frozenset[str],
                         usual: frozenset[str]) -> bool:
    """`part` and `rest`, the usual fields two neighbours fill, are the halves
    of one record. That `part` fills a usual field `rest` lacks also means
    that `rest` does not fill them all and that the fragment fills a field."""
    return (len(part) <= RECORD_CUT_FRAGMENT_MAX_SHARE * len(usual)
            and len(part & rest) <= RECORD_CUT_MAX_SHARED_FIELDS
            and len(part | rest) >= len(usual) - RECORD_CUT_MAX_UNFILLED_FIELDS
            and bool(part - rest))


def _field_list(fields: frozenset[str]) -> str:
    return ", ".join(sorted(fields))


def _complement_fragment(members: list[FamilyEntry], first: int) -> CutFragment | None:
    """The pair at `first` and `first + 1` holds one record's halves: report
    the half filling fewer usual fields (the first, on a tie)."""
    usual = _usual_fields(members, (first, first + 1))
    if len(usual) < RECORD_CUT_MIN_USUAL_FIELDS:
        return None
    fragment, whole = members[first], members[first + 1]
    if len(whole.fields & usual) < len(fragment.fields & usual):
        fragment, whole = whole, fragment
    part, rest = fragment.fields & usual, whole.fields & usual
    if (not _splits_usual_fields(part, rest, usual)
            or fragment.entry.text.rstrip().endswith(":")
            or _opens_own_record(members, first)):
        return None
    return CutFragment(fragment.order, fragment.entry, whole.entry, (
        f"entry {fragment.entry.element_idx} ({fragment.entry.code}): one record split over "
        f"two entries -- it holds {_field_list(part)}, entry {whole.entry.element_idx} holds "
        f"{_field_list(rest - part)}; together they fill {len(part | rest)} of the "
        f"{len(usual)} fields this list's records carry, and each renders as a partial "
        f"record (#1226)"))


def _reads_as_sentence(text: str) -> bool:
    """A record's closing sentence rather than a title: long enough, and
    opening with "This", "These" or "To", or ending in sentence punctuation
    with its 4+-letter words mostly lowercase."""
    text = text.strip()
    words = text.split()
    if len(words) < RECORD_CUT_TAIL_MIN_WORDS or text.endswith(":"):
        return False
    if words[0].lower() in _SENTENCE_OPENERS:
        return True
    long_words = PROSE_WORD_RE.findall(text)
    lowercase = sum(word[0].islower() for word in long_words)
    return (_TRAILING_CLOSERS_RE.sub("", text).endswith(_SENTENCE_ENDS) and bool(long_words)
            and lowercase >= RECORD_CUT_TAIL_LOWERCASE_SHARE * len(long_words))


def _tail_fragment(members: list[FamilyEntry], second: int) -> CutFragment | None:
    """The entry at `second` is a sentence cut off the record before it."""
    head, tail = members[second - 1], members[second]
    usual = _usual_fields(members, (second,))
    if (len(usual) < RECORD_CUT_MIN_USUAL_FIELDS
            or len(tail.fields) > RECORD_CUT_TAIL_MAX_FIELDS
            or len(head.fields & usual) < RECORD_CUT_TAIL_HEAD_MIN_SHARE * len(usual)
            or not _reads_as_sentence(tail.entry.text)):
        return None
    return CutFragment(tail.order, tail.entry, head.entry, (
        f"entry {tail.entry.element_idx} ({tail.entry.code}): a sentence split off the record "
        f"before it (entry {head.entry.element_idx}) -- it fills {len(tail.fields & usual)} of "
        f"the {len(usual)} fields this list's records carry and renders as a record of its own "
        f"(#1226)"))


def _family_fragments(members: list[FamilyEntry]) -> list[CutFragment]:
    """Every fragment one family shows: halves first, then closing sentences,
    each over the pairs of entries next to each other in the list."""
    pairs = [i for i in range(len(members) - 1) if members[i + 1].slot == members[i].slot + 1]
    found = [_complement_fragment(members, i) for i in pairs]
    found += [_tail_fragment(members, i + 1) for i in pairs]
    return [fragment for fragment in found if fragment]


def _boundary_named(stage4: dict) -> frozenset[tuple[object, str]]:
    """The entries `grant_boundary` or `record_boundary` already report."""
    named = {(grants[i].element_idx, grants[i].text)
             for grants in _grant_lists(stage4) for i in _grant_boundary_reasons(grants)}
    named |= {(entries[i].element_idx, entries[i].text)
              for entries in _heading_lists(stage4, grants=False)
              for i in _inner_label_heads(entries)}
    return frozenset(named)


def lint_record_cut_in_two(stage4: dict) -> list[dict]:
    """One record stage 2 cut into two neighbouring entries of a list (#1226),
    read off the fields stage 4 filled: two neighbours of one code family
    that together fill all but at most one of the fields the list's other
    records carry and share at most one, the smaller filling at most half of
    them and the larger not all, unless the second opens the way the list's
    records do (IZABPD 832, JFGZFT 92, VYRDHN 286, WWSEWY 193); or a sentence
    of twelve or more words filling at most one field, after a record filling
    at least half of them (XYXIQJ 193, 246). WARN, one finding per fragment
    entry, quoting it and its partner. Reads stage 4 only, so it also runs on
    a PDF upload and without the docx. Leaves to `grant_boundary` and
    `record_boundary` the entries they report, but not a fragment whose
    partner they report: it adds the other half. Not judged: a list whose
    records carry fewer than five usual fields, a stub that fills no usual
    field its partner lacks, a sentence repeating two of the record's
    fields, and which neighbour a fragment belongs to: a fragment that halves
    a record with either neighbour names the one before it."""
    named = _boundary_named(stage4)
    fragments: dict[int, CutFragment] = {}
    for run in _hierarchy_runs(stage4):
        for members in _code_families(run):
            for fragment in _family_fragments(members):
                if (fragment.fragment.element_idx, fragment.fragment.text) not in named:
                    fragments.setdefault(fragment.order, fragment)
    return [_finding("record_cut_in_two", RECORD_CUT_SEVERITY, fragment.message,
                     [fragment.fragment.text[:FIELD_EVIDENCE_VALUE_CHARS],
                      fragment.partner.text[:FIELD_EVIDENCE_VALUE_CHARS]])
            for _order, fragment in sorted(fragments.items())]


# --- grant_bucket ------------------------------------------------------------
#
# Stage 6 files a grant under Current, Past (Completed) or Pending from its
# code, status, heading and end date (`research_support.py`). Two filings
# still contradict the grant's own record (#1343; EBYSBC class E7): an
# application under a heading that says so, rendered as an award (ZDCXIV: 15
# grants under an "applied" heading), and a Current grant whose end date stage
# 6 cannot read but that ended (KYOPUV 589: a one-digit end year).
# `lint_bucket_status` judges the status field; this judges the heading and
# the end date. Report-only.

#: Codes rendered as awards: an application filed under one is credited as a
#: grant the CV says was only applied for.
_AWARD_BUCKETS = frozenset({"M2A", "M2B"})
_CURRENT_BUCKET, _PAST_BUCKET, _PENDING_BUCKET = GRANT_CODES
#: A trailing one- or two-digit year after a date separator ("8/30/1"),
#: read looser than `grant_end_year`, which takes a one-digit year only in
#: an mm/dd/y date and only when given the start date.
_SHORT_END_YEAR_RE = re.compile(r"[-/.](\d{1,2})\s*$")
#: "Not funded" names an application, so its "funded" is no award word.
_NOT_FUNDED_RE = re.compile(r"\b(?:not|non)[\s-]?funded\b")


def _application_heading(hierarchy: list[str]) -> bool:
    """The heading names applications and names no award bucket -- 3b's
    own vocabulary (`grant_status_corrector`), so the two cannot drift."""
    heading = " > ".join(hierarchy).lower()
    return (bool(_PENDING_HEADING_RE.search(heading))
            and not _AWARDED_HEADING_RE.search(_NOT_FUNDED_RE.sub(" ", heading)))


def _short_end_year(end_date: str, start_date: str, current_year: int) -> int | None:
    """A truncated end year read as the first year at or after the start year
    that ends in its digits ("9/1/07" to "8/30/1" is 2011); None without a
    start year."""
    short = _SHORT_END_YEAR_RE.search(end_date)
    start = grant_end_year(start_date, current_year)
    if not short or start is None:
        return None
    return year_at_or_after(short.group(1), start)


def _ended_year(fields: Mapping[str, object], current_year: int) -> int | None:
    """The year a grant's end date names, when it is before `current_year`."""
    end_date = str(fields.get("end_date") or "").strip()
    year = grant_end_year(end_date, current_year)
    if year is None:
        year = _short_end_year(end_date, str(fields.get("start_date") or ""), current_year)
    return year if year is not None and year < current_year else None


def _bucket_contradiction(entry: dict, buckets: set[str], current_year: int | None) -> str | None:
    """The contradiction's reason, or None. A None `current_year` judges the
    heading only, never the end date."""
    hierarchy = [str(level) for level in entry.get("hierarchy") or []]
    if (buckets & _AWARD_BUCKETS and _PENDING_BUCKET not in buckets
            and _application_heading(hierarchy)):
        return (f"rendered as an award ({'/'.join(sorted(buckets))}) under the heading "
                f"'{hierarchy[-1]}', which files applications")
    if current_year is None:
        return None
    fields = entry.get("extracted_fields")
    ended = _ended_year(fields if isinstance(fields, Mapping) else {}, current_year)
    if _CURRENT_BUCKET in buckets and _PAST_BUCKET not in buckets and ended is not None:
        return f"rendered under Current, but its end date reads as {ended}, before {current_year}"
    return None


def lint_grant_bucket(stage4: dict, blocks: list[tuple[str, str]],
                      current_year: int | None = None, *,
                      check_end_date: bool = True) -> list[dict]:
    """A grant rendered in a funding subsection its own record contradicts
    (#1343): an award subsection (Current or Past) under a heading that
    files applications, or Current with an end date before `current_year`,
    a truncated end year read against the start year. WARN, one finding per
    grant; a grant too short to locate in the document is not judged.
    `current_year` defaults to this year, as stage 6's own rebucket does, so
    re-doctoring an old render can newly flag a grant that ended since.
    `check_end_date=False` judges the heading only, the shape the quality
    score's grant-bucket cap read until #1595 retired it; no caller in the
    pipeline passes it now."""
    year = None
    if check_end_date:
        year = current_year if current_year is not None else datetime.now().year
    rendered = _funding_haystacks(blocks)
    shared = _shared_entry_pieces(stage4.get("entries", []))
    findings = []
    for entry in stage4.get("entries", []):
        if entry.get("taxonomy_code") not in GRANT_CODES:
            continue
        buckets = {bucket for bucket, hay in rendered.items()
                   if _entry_rendered(entry.get("text"), hay.text, hay.tokens, shared)}
        reason = _bucket_contradiction(entry, buckets, year)
        if reason:
            findings.append(_finding(
                "grant_bucket", "WARN",
                f"entry {entry.get('element_idx_start')} ({entry.get('taxonomy_code')}): "
                f"{reason} (#1343)",
                [str(entry.get("text", ""))[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- span_count --------------------------------------------------------------
#
# Stage 4 sometimes writes a record of separate years or terms ("2003, 2013",
# "1982-86, 1989-1995, 2004-2012") as one start_date-end_date pair, their
# min-max, and the row renders a continuous range the CV does not claim
# (batch RCBKFG, UYFRTL 33/34/48/49; #1245). Stage 6 shows the separate spans
# when stage 4 also kept them under a further-span key (`envelope_date_spans`),
# but not when it kept only the envelope, and no other lint compares the
# source's spans with the row's. Report-only. The written-span reader is stage
# 4's (`stage4.coercion`), whose `derive_listed_spans` writes those spans from
# the same reading, so the repair and this lint cannot disagree.

#: Codes whose line names the mentee's own milestones ("M.S. 1982; Ph.D.
#: 1986") rather than the record's span: the row's range is the mentorship.
_SPAN_COUNT_SKIPPED_PREFIXES = ("N",)


def _renders_only_the_envelope(line: OutputLine, envelope: tuple[int, int]) -> bool:
    """Whether the line's one span inside `envelope` is the envelope itself."""
    inside = {(span.first, span.last) for span in _written_spans(_span_source(line.squashed))
              if envelope[0] <= span.first and span.last <= envelope[1]}
    return inside == {envelope}


def _span_text(envelope: tuple[int, int]) -> str:
    last = "present" if envelope[1] == _SPAN_OPEN_END else str(envelope[1])
    return f"{envelope[0]}-{last}"


def lint_span_count(stage4: dict, blocks: list[tuple[str, str]]) -> list[dict]:
    """A record whose source lists separate years or terms ("2003, 2013")
    while its rendered row shows one continuous range over them, their
    min-max (#1245, batch RCBKFG: UYFRTL 33/34/48/49). The row is the
    record's own line (`_record_lines`); the source is the entry's text,
    whose spans must be written as a list (`_SPAN_LIST_SEPARATOR_RE`) and
    leave a year of the range uncovered. Skips the codes `multi_record_coverage`
    skips except teaching, whose rows stage 5c rewrites from the same dates,
    and mentoring codes (`_SPAN_COUNT_SKIPPED_PREFIXES`). WARN, one finding
    per entry: 111 of 118 hits real on 245 stored runs (doctor/PRECISION.md,
    RCB-SC)."""
    document = _rendered_document(stage4, blocks)
    declared_by_code = _declared_fields()
    skipped = _MULTI_RECORD_SKIPPED_CODES - frozenset(TEACHING_CODES)
    findings = []
    for entry in _fields_entries(stage4):
        if (not entry.code or entry.code in skipped or not entry.fields
                or entry.code.startswith(_SPAN_COUNT_SKIPPED_PREFIXES)):
            continue
        found = _envelope_of_separate_spans(entry.text)
        if found is None:
            continue
        envelope, count = found
        keys = declared_by_code.get(entry.code, frozenset()) | _RENDERED_FIELDS.get(
            entry.code, frozenset())
        if any(_renders_only_the_envelope(line, envelope)
               for line in _record_lines(entry, keys, document)):
            findings.append(_finding(
                "span_count", "WARN",
                f"entry {entry.element_idx} ({entry.code}): the source lists {count} "
                f"separate dates, the row shows one range {_span_text(envelope)} (#1245)",
                [f"entry {entry.element_idx}: {count} source spans, 1 rendered"]))
    return findings


# --- role_consistency --------------------------------------------------------
#
# Stage 6 renders a grant's "Your role:" cell from `pi_role` (or `role`). When
# the grant's own text names the CV owner under a PI label and `pi_role` says
# co-investigator, or the reverse, the table credits the owner with the wrong
# role (#1403; batch RCBKFG, KUUKNJ 243 and 247: "PIs: <owner>, <other>,
# co-Is: ..." rendered co-I, "PI: <other>, co-Is: ..., <owner>" rendered PI).
# Every value renders, so no loss lint sees it. Report-only.

#: A role label in a grant's text. A co-PI is neither the PI nor a co-I, so
#: it names no role this lint judges; "Co PI" with a space is one too (farm
#: web26 705). Nor does a subcontract PI, who leads a subaward rather than
#: the grant: "(PI: <other>, Subcontract PI: <owner>)" over "Role:
#: Co-Investigator" is consistent (farm web241 150).
_ROLE_LABEL = (r"(?<![\w-])(subcontract pis?|co[- ]?pis?|co-?is?|co-?investigators?|mpis?|pis?"
               r"|principal investigators?)(?![\w-])")
#: A label that opens a list of names: "PIs: A, B" or "co-Is: C, D".
_ROLE_LIST_LABEL_RE = re.compile(_ROLE_LABEL + r"\s*:")
#: A label right after a name: "<name>, PI" or "<name> (co-I)", allowing a
#: few initials or a credential between them. Not a label that opens the
#: next list: in "PIs: Other B, <owner> C, co-Is: ..." the "co-Is:" names
#: the people after it.
_ROLE_AFTER_NAME_RE = re.compile(
    r"[\w .]{0,12}?(?:,\s*|\s*\(\s*)" + _ROLE_LABEL + r"(?!\s*:)")
#: A grant's text splits into cells and lines here; a label never reaches
#: across one.
_GRANT_CELL_SPLIT_RE = re.compile(r"\t|\n| \| ")
ROLE_PI = "PI"
ROLE_CO_I = "co-I"
#: `pi_role` values read as each role, after `norm` and dropping '-' and '.'.
_PI_ROLE_VALUE_RE = re.compile(r"pi|mpi|multi ?pi|contact pi|principal investigator")
_CO_I_ROLE_VALUE_RE = re.compile(r"(?:co ?i|co ?investigator|coinvestigator)s?")


def _label_role(label: str) -> str | None:
    """The role a matched label names, or None for a co-PI or a subcontract PI."""
    bare = label.replace("-", "").replace(" ", "")
    if bare.startswith(("copi", "subcontract")):
        return None
    return ROLE_CO_I if bare.startswith("co") else ROLE_PI


def _stated_role(value: object) -> str | None:
    """The role a `pi_role` value states: PI, co-I, or None for any other
    (empty, a co-PI, "Mentor", "Site PI (subcontract)")."""
    bare = norm(str(value or "")).replace("-", "").replace(".", "")
    if _PI_ROLE_VALUE_RE.fullmatch(bare):
        return ROLE_PI
    if _CO_I_ROLE_VALUE_RE.fullmatch(bare):
        return ROLE_CO_I
    return None


def _owner_roles_in_cell(cell: str, owner: frozenset[str]) -> set[str]:
    """The roles one normalised cell gives an owner surname word: the label
    right after the name, else the nearest list label before it."""
    roles: set[str] = set()
    for word in owner:
        for match in re.finditer(rf"(?<!\w){re.escape(word)}(?!\w)", cell):
            after = _ROLE_AFTER_NAME_RE.match(cell, match.end())
            before = list(_ROLE_LIST_LABEL_RE.finditer(cell, 0, match.start()))
            label = after or (before[-1] if before else None)
            role = _label_role(label.group(1)) if label else None
            if role:
                roles.add(role)
    return roles


def _source_owner_role(text: str, owner: frozenset[str]) -> str | None:
    """The one role the grant's text gives the owner, or None when it gives
    none or both."""
    roles: set[str] = set()
    for cell in _GRANT_CELL_SPLIT_RE.split(text):
        roles |= _owner_roles_in_cell(norm(cell), owner)
    return roles.pop() if len(roles) == 1 else None


# --- role_consistency: the #1410 shapes (EOAHMI recheck) --------------------
#
# Four more ways a grant table misstates who led the grant, each a #1410
# regression the EOAHMI recheck verified and no lint flagged (#1403):
#
# - pi_cell_empty: "Your role:" says PI and "Name of Principal Investigator:"
#   is empty (JIJRSN 516 and 10 sibling trials). Read off the render, since
#   stage 6 fills that cell from the owner on a PI role (#1446) and stage 4's
#   empty `pi_name` is not what the reader sees.
# - pi_also_co_i: `pi_name` is one of the people `co_investigators` lists, so
#   the table names one person as both (JIJRSN 156, which the next shape
#   reports first; farm KDAZOM 380, MQSUIC 153).
# - pi_from_collaborator: `pi_name` is a person the text names only as a
#   "with Dr. X" collaborator, where no role label names anyone and no role is
#   stated for the owner (JIJRSN 148-156).
# - owner_lead_as_co_i: an unlabelled author-list grant whose first or only
#   name is the owner, rendered with an empty PI cell and the owner among the
#   co-investigators (QTATUP 529, 533, 537).
#
# Five more from the X6 batch autopsy (class E32, wrong-field values on
# grants), each verified there and missed by the dev-246 doctor:
#
# - owner_also_co_i: the owner is listed under Co-Investigators while the
#   role row states a lead role (a PI of any kind, a director or a mentor)
#   and no co-I role (IEUPKK 257-342: Co-PI or Mentor), or states none and
#   the owner's own co-investigator item carries a lead role ("<owner> (Site
#   PI)", RVTAQT 223).
# - role_in_title: `title` holds the owner's roles as list items ("<project>,
#   Director <unit>, Mentor <subproject>") and no role is stated (RINASX 405).
# - owner_pi_role_empty: the rendered PI cell names the owner and "Your
#   role:" is empty (RVTAQT 260, 273).
# - owner_pi_other_role: the rendered PI cell names only the owner beside a
#   role that makes the owner someone other than the grant's PI: a co-,
#   site- or sub-PI, or a co-I (KJJVVO 168-178, the stage-6 PI auto-fill
#   #1457 stopped). A mentor is spared: that role does not say who the PI is.
# - pi_cell_from_title: the rendered PI cell is a run of the project title's
#   own words (RINASX 396: "<title words>, PI" read as a PI label, the
#   parse #1418 stopped).
#
# One more from the YUYVIG batch (#1571, SLYBST and DYLJXC):
#
# - pi_cell_not_a_person: the rendered PI cell is sponsor, award or role
#   text, not a person ("Society. Research Scholar Award", "Acme
#   Foundation"): stage 6 read the text before the owner's own "(PI)" or ",
#   Principal Investigator" label as the PI's name. It also catches a role
#   cell the pipe-row fallback took as the PI (batch-4 web210: "Principal
#   Investigator"). A part of the cell fails stage 6's own
#   `_is_person_name_capture` (a SPONSOR_OR_AWARD_WORDS word or a sentence
#   break), so the lint and the stage-6 veto (#1608) share one word list.
#
# The last three are regression guards on current dev: the stage-6 causes are
# fixed, and they fire on documents rendered before the fix.

ROLE_SHAPE_CONTRADICTED = "contradicted"
ROLE_SHAPE_PI_CELL_EMPTY = "pi_cell_empty"
ROLE_SHAPE_PI_ALSO_CO_I = "pi_also_co_i"
ROLE_SHAPE_PI_FROM_COLLABORATOR = "pi_from_collaborator"
ROLE_SHAPE_OWNER_LEAD_AS_CO_I = "owner_lead_as_co_i"
ROLE_SHAPE_OWNER_ALSO_CO_I = "owner_also_co_i"
ROLE_SHAPE_ROLE_IN_TITLE = "role_in_title"
ROLE_SHAPE_OWNER_PI_ROLE_EMPTY = "owner_pi_role_empty"
ROLE_SHAPE_OWNER_PI_OTHER_ROLE = "owner_pi_other_role"
ROLE_SHAPE_PI_CELL_FROM_TITLE = "pi_cell_from_title"
ROLE_SHAPE_PI_CELL_NOT_A_PERSON = "pi_cell_not_a_person"
#: Each shape's severity, from its measured precision (RC-ROLE2 and X6-role
#: in doctor/PRECISION.md): WARN at 80% or more on 10 or more hand-checked
#: hits, INFO below either bar.
ROLE_SHAPE_SEVERITY = MappingProxyType({
    ROLE_SHAPE_CONTRADICTED: "WARN",
    ROLE_SHAPE_PI_CELL_EMPTY: "WARN",
    ROLE_SHAPE_PI_ALSO_CO_I: "INFO",
    ROLE_SHAPE_PI_FROM_COLLABORATOR: "INFO",
    ROLE_SHAPE_OWNER_LEAD_AS_CO_I: "INFO",
    ROLE_SHAPE_OWNER_ALSO_CO_I: "WARN",
    ROLE_SHAPE_ROLE_IN_TITLE: "INFO",
    ROLE_SHAPE_OWNER_PI_ROLE_EMPTY: "WARN",
    ROLE_SHAPE_OWNER_PI_OTHER_ROLE: "WARN",
    ROLE_SHAPE_PI_CELL_FROM_TITLE: "INFO",
    ROLE_SHAPE_PI_CELL_NOT_A_PERSON: "INFO",
})

#: Any word that labels a role on a grant, in normalised text: "PI", "P.I.",
#: "PD/PI", "MPI", "co-I", "Investigator", "Role", "Director". Broader than
#: `_ROLE_LABEL` on purpose: the two shapes that read an unlabelled grant
#: stay quiet on any text that labels anyone.
_ANY_ROLE_WORD_RE = re.compile(
    r"(?<![a-z])(?:p\.?\s?i|pis|mpi|pd|co-?is?|investigators?|role|director)(?![a-z])")
#: "with Dr. X", "with Drs. X and Y": X is a collaborator, not a PI.
_WITH_COLLABORATOR_RE = re.compile(
    r"(?<![a-z])with\s+(?:(?:drs?|mr|mrs|ms|prof|professor)\.?\s+)?(?P<names>[^;:$()]{1,80})")
#: The fewest words a PI cell read as a run of the title needs: one word of
#: a title is as often a person's surname ("The Lee Cohort").
_PI_FROM_TITLE_MIN_WORDS = 2
#: Splits a `co_investigators` value or a rendered PI cell into one name per
#: person. A slash joins co-PIs ("<owner>/<other>"): unsplit, the pair reads
#: as one person who is the owner (X6-role verification, BYFQBG 322). It also
#: cuts a slash inside a co_investigators item ("<owner> (Co-I/PI)"), leaving
#: the owner's item the role before the slash: a co-I named first then spares
#: `_owner_also_co_i`, as a stated "Co-I/PI" role does.
_PERSON_SPLIT_RE = re.compile(r"\s*(?:;|,|&|/|\band\b)\s*")
#: Words in a person's name that do not identify them.
_NAME_NOISE_WORDS = frozenset({"drs", "prof", "professor", "phd", "mph", "msc", "pharmd",
                               "dds", "dmd", "facp", "student"})


def _person_key(name: str) -> frozenset[str]:
    """The words that identify one named person, for comparing two names."""
    return frozenset(word for word in _NAME_WORD_RE.findall(norm(name))
                     if len(word) >= OWNER_SURNAME_MIN_CHARS and word not in _NAME_NOISE_WORDS)


def _co_investigator_keys(fields: Mapping[str, object]) -> list[frozenset[str]]:
    """One `_person_key` per person `co_investigators` lists, in its order."""
    keys = (_person_key(name)
            for name in _PERSON_SPLIT_RE.split(str(fields.get("co_investigators") or "")))
    return [key for key in keys if key]


def _first_index(text: str, key: frozenset[str]) -> int | None:
    """Where the earliest word of `key` occurs in normalised `text`."""
    hits = [match.start() for word in key
            for match in [re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text)] if match]
    return min(hits) if hits else None


def _pi_also_co_i(fields: Mapping[str, object], pi_key: frozenset[str],
                  owner: frozenset[str]) -> bool:
    """`pi_name` is one of the people `co_investigators` lists, and the two
    values differ, so stage 6 renders both rows (it drops a Co-Investigators
    value identical to the PI). Not an author list headed by the PI that also
    names the owner ("<pi>, G., <owner>"): that is the source's own line
    copied whole, and the PI cell still names the right person (farm web204,
    30 grants)."""
    co_text = norm(str(fields.get("co_investigators") or ""))
    keys = _co_investigator_keys(fields)
    if not pi_key or co_text == norm(str(fields.get("pi_name") or "")) or pi_key not in keys:
        return False
    return not (keys[0] == pi_key and any(key & owner for key in keys[1:]))


def _pi_from_collaborator(text: str, fields: Mapping[str, object],
                          pi_key: frozenset[str]) -> bool:
    """`pi_name` is named only after "with", the text labels no role, and no
    role is stated for the owner."""
    if not pi_key or fields.get("pi_role") or fields.get("role") or _ANY_ROLE_WORD_RE.search(text):
        return False
    return any(pi_key <= _person_key(match.group("names"))
               for match in _WITH_COLLABORATOR_RE.finditer(text))


def _owner_lead_as_co_i(text: str, fields: Mapping[str, object],
                        owner: frozenset[str]) -> bool:
    """No `pi_name`, no stated role, no role label, and the owner is the first
    person `co_investigators` lists and the first of them the text names. A
    stated role (a program title that is not a lead role, NDXXAD 411) is what
    renders, so the owner is not shown as only a co-investigator."""
    keys = _co_investigator_keys(fields)
    if fields.get("pi_name") or fields.get("pi_role") or fields.get("role"):
        return False
    if not keys or _ANY_ROLE_WORD_RE.search(text):
        return False
    owner_at = _first_index(text, keys[0] & owner)
    others = [_first_index(text, key) for key in keys[1:] if not key & owner]
    return owner_at is not None and all(at is None or owner_at < at for at in others)


#: A lead role on the owner's own co-investigator item: "(Site PI)", "PI",
#: "Co-PI", "Principal Investigator", "Director", "Mentor". Not a co-I or a
#: bare "Investigator", which is what the Co-Investigators row says anyway.
_LEAD_ROLE_WORD_RE = re.compile(
    r"(?<![a-z])(?:p\.?\s?i|pis|mpi|principal investigators?|director|mentor)(?![a-z])")
#: A co-investigator role anywhere in a stated role ("Mentor/Co-I", an
#: investigator who also directs a unit, IZJADE 433): the owner then
#: belongs in the Co-Investigators row.
_CO_I_ROLE_WORD_RE = re.compile(
    r"(?<![a-z])(?:co-?(?:investigators?|is?)|(?<!principal )investigators?)(?![a-z])")
#: A list item of a title that is a role, not part of the project's name:
#: ", Director Unit C", "; Mentor Track 2", ", Co-Investigator". Not
#: "Investigator-Initiated", which names a kind of trial, nor a bare "PI",
#: which a title uses to name a subproject's PI (", PI <other>)", XELRLZ 138).
_TITLE_ROLE_ITEM_RE = re.compile(
    r"[,;]\s*(?:co-?)?(?:director|mentor|principal investigator|investigator"
    r"|project leader|core leader)(?![\w-])")


#: A role that makes the owner someone other than the grant's PI: a co-,
#: site- or sub-PI, or a co-investigator.
_NOT_THE_PI_ROLE_RE = re.compile(
    r"(?<![a-z])(?:(?:co|site|sub|subcontract)[\s-]*(?:p\.?\s?i|principal investigator)"
    r"|principal investigator of (?:an? |the )?sub-?contract"
    r"|co-?investigators?|co-?is?)(?![a-z])")
#: A PI-equivalent role left once the qualified forms are cut out: "PI",
#: "MPI", "PD/PI", "Program Director", "Principle Investigator". With one,
#: the owner in the PI cell is right ("co-investigator; PI of project 2").
_PI_EQUIVALENT_ROLE_RE = re.compile(
    r"(?<![a-z])(?:p\.?\s?i|mpi|pd|principa?le? investigators?|program director)(?![a-z])")


def _role_not_the_pi(role: str) -> bool:
    """`role` names the owner as a co-, site- or sub-PI or a co-I, and as no
    kind of PI besides."""
    text = norm(role)
    if not _NOT_THE_PI_ROLE_RE.search(text):
        return False
    return not _PI_EQUIVALENT_ROLE_RE.search(_NOT_THE_PI_ROLE_RE.sub(" ", text))


def _stated_role_text(fields: Mapping[str, object]) -> str:
    """The role stage 6 renders in "Your role:" (`pi_role or role`)."""
    return str(fields.get("pi_role") or fields.get("role") or "").strip()


def _owner_also_co_i(fields: Mapping[str, object], pi_key: frozenset[str],
                     owner: frozenset[str]) -> bool:
    """The owner is one of the people `co_investigators` lists, while the
    stated role is a lead role (a PI of any kind, a director, a mentor), or
    no role is stated and the owner's own item names one. Another stated role
    (a program title that is not a lead role, NDXXAD 411) may share the row
    with its co-holders. Not a list headed by the PI (the source's author line
    copied whole, farm web204), which `_pi_also_co_i` spares too."""
    items = [item for item in _PERSON_SPLIT_RE.split(str(fields.get("co_investigators") or ""))
             if _person_key(item) & owner]
    keys = _co_investigator_keys(fields)
    if not items or (pi_key and keys and keys[0] == pi_key):
        return False
    stated = norm(_stated_role_text(fields))
    if stated:
        return (_LEAD_ROLE_WORD_RE.search(stated) is not None
                and not _CO_I_ROLE_WORD_RE.search(stated) and ":" not in stated)
    return any(_LEAD_ROLE_WORD_RE.search(norm(item)) for item in items)


def _role_in_title(fields: Mapping[str, object]) -> bool:
    """No role is stated and the title carries a role as a list item."""
    title = norm(str(fields.get("title") or ""))
    return not _stated_role_text(fields) and _TITLE_ROLE_ITEM_RE.search(title) is not None


def _entry_role_shape(entry: Mapping[str, object], fields: Mapping[str, object],
                      owner: frozenset[str]) -> tuple[str, str] | None:
    """The first role shape one grant entry shows, as (shape, what it says),
    or None."""
    text = norm(str(entry.get("text") or ""))
    stated = _stated_role(fields.get("pi_role") or fields.get("role"))
    source = _source_owner_role(str(entry.get("text") or ""), owner)
    if stated and source and stated != source:
        return (ROLE_SHAPE_CONTRADICTED,
                f"the source names the CV owner as {source}, but the rendered role is {stated}")
    pi_key = _person_key(str(fields.get("pi_name") or ""))
    if pi_key & owner:
        return None
    if _pi_from_collaborator(text, fields, pi_key):
        return (ROLE_SHAPE_PI_FROM_COLLABORATOR,
                "the PI is a person the source names only as a 'with' collaborator")
    if _pi_also_co_i(fields, pi_key, owner):
        return (ROLE_SHAPE_PI_ALSO_CO_I, "the PI is also listed as a co-investigator")
    if owner and _owner_lead_as_co_i(text, fields, owner):
        return (ROLE_SHAPE_OWNER_LEAD_AS_CO_I,
                "the CV owner is the first name on an unlabelled grant but renders only "
                "as a co-investigator, with no PI")
    if _owner_also_co_i(fields, pi_key, owner):
        return (ROLE_SHAPE_OWNER_ALSO_CO_I,
                "the CV owner is listed as a co-investigator, but the owner's role is "
                f"{_stated_role_text(fields) or 'a lead role the co-investigator row carries'}")
    if _role_in_title(fields):
        return (ROLE_SHAPE_ROLE_IN_TITLE,
                "the project title carries the owner's role, and 'Your role:' is empty")
    return None


def _grant_tables(table_rows: list[list[list[str]]]) -> list[tuple[int, dict[str, str]]]:
    """Each rendered grant table (a table with a PI row) as its index among
    the document's tables and {row label: value}."""
    tables = []
    for at, table in enumerate(table_rows):
        cells = {row[0]: (row[1] if len(row) > 1 else "") for row in table if row}
        if PI_NAME_LABEL in cells:
            tables.append((at, cells))
    return tables


def _grant_entries_by_title(stage4: dict) -> dict[str, list[Mapping[str, object]]]:
    """Every grant entry per normalised title, in stage-4 order."""
    by_title: dict[str, list[Mapping[str, object]]] = {}
    for entry in stage4.get("entries", []):
        fields = entry.get("extracted_fields")
        if entry.get("taxonomy_code") in GRANT_CODES and isinstance(fields, Mapping):
            title = norm(str(fields.get("title") or fields.get("study_title") or ""))
            if title:
                by_title.setdefault(title, []).append(entry)
    return by_title


def _table_entries(stage4: dict,
                   tables: list[dict[str, str]]) -> list[Mapping[str, object]]:
    """The grant entry each rendered table renders, matched by title. Several
    entries can share a title (an organisation's name as the title of each
    of its grants, YUYVIG SQMWHM: seven), and stage 6 renders them in date
    order, so each table takes the first entry with its title it has not
    already matched, preferring one whose stated role is the table's "Your
    role:" cell. A table left with no unmatched entry (more tables than
    entries) falls back to the first entry with its title, and to {} when
    no entry has it."""
    by_title = _grant_entries_by_title(stage4)
    matched: set[int] = set()
    resolved = []
    for cells in tables:
        candidates = by_title.get(norm(cells.get(PROJECT_TITLE_LABEL, "")), [])
        free = [entry for entry in candidates if id(entry) not in matched]
        role = norm(cells.get(YOUR_ROLE_LABEL, ""))
        same_role = [entry for entry in free
                     if norm(_stated_role_text(entry["extracted_fields"])) == role]
        entry = (same_role or free or candidates or [{}])[0]
        matched.add(id(entry))
        resolved.append(entry)
    return resolved


def _table_role_shape(cells: Mapping[str, str], owner: frozenset[str],
                      extracted_pi: str) -> tuple[str, str] | None:
    """The first role shape one rendered grant table shows, as (shape, what
    it says), or None: pi_cell_empty, then the three render shapes the X6
    batch added, then pi_cell_not_a_person (#1571). The owner is read off
    the PI cell by surname word, the way `_entry_role_shape` reads
    `pi_name`. `extracted_pi` is the table's entry's `pi_name`: a PI cell
    stage 4 extracted as a person is not a title run, even where the title
    names that person (a fellowship titled after its holder, NDMRSO CAGLNY
    118)."""
    pi_cell, role = cells[PI_NAME_LABEL], cells.get(YOUR_ROLE_LABEL, "")
    if not pi_cell:
        if _stated_role(role) == ROLE_PI:
            return (ROLE_SHAPE_PI_CELL_EMPTY,
                    f"'Your role:' is {role}, but 'Name of Principal Investigator:' is empty")
        return None
    pi_keys = [key for key in map(_person_key, _PERSON_SPLIT_RE.split(pi_cell)) if key]
    names_owner = [bool(key & owner) for key in pi_keys]
    if any(names_owner) and not role:
        return (ROLE_SHAPE_OWNER_PI_ROLE_EMPTY,
                "'Name of Principal Investigator:' names the CV owner, and 'Your role:' is empty")
    if names_owner and all(names_owner) and _role_not_the_pi(role):
        return (ROLE_SHAPE_OWNER_PI_OTHER_ROLE,
                f"'Name of Principal Investigator:' names only the CV owner, but 'Your role:' "
                f"is {role}")
    title = norm(cells.get(PROJECT_TITLE_LABEL, ""))
    pi_text = norm(pi_cell)
    if (not any(names_owner) and pi_text != norm(extracted_pi)
            and len(pi_text.split()) >= _PI_FROM_TITLE_MIN_WORDS
            and re.search(rf"(?<!\w){re.escape(pi_text)}(?!\w)", title)):
        return (ROLE_SHAPE_PI_CELL_FROM_TITLE,
                "'Name of Principal Investigator:' is a run of the project title's words")
    if not all(map(_is_person_name_capture, _PERSON_SPLIT_RE.split(pi_cell))):
        return (ROLE_SHAPE_PI_CELL_NOT_A_PERSON,
                "'Name of Principal Investigator:' is sponsor, award or role text, "
                "not a person")
    return None


class _TableRoleHit(NamedTuple):
    """One rendered grant table the lint reports: its index among the
    document's tables, its entry's index, its shape and what it says, and
    its title."""
    table: int
    idx: object
    shape: tuple[str, str]
    title: str


def _table_role_hits(stage4: dict, table_rows: list[list[list[str]]],
                     owner: frozenset[str], reported: set[object]) -> list[_TableRoleHit]:
    """Each rendered grant table that shows a role shape (each table matched
    to its entry by `_table_entries`). A table whose entry already has an
    entry finding counts only for pi_cell_empty, which predates the others
    and was always reported beside them."""
    tables = _grant_tables(table_rows)
    hits = []
    for (at, cells), entry in zip(tables, _table_entries(stage4, [cells for _, cells in tables])):
        fields = entry.get("extracted_fields", {})
        shape = _table_role_shape(cells, owner, str(fields.get("pi_name") or ""))
        idx = entry.get("element_idx_start")
        if not shape or (idx in reported and shape[0] != ROLE_SHAPE_PI_CELL_EMPTY):
            continue
        hits.append(_TableRoleHit(at, idx, shape, cells.get(PROJECT_TITLE_LABEL, "")))
    return hits


def _table_role_groups(hits: list[_TableRoleHit]) -> dict[tuple[object, tuple[str, str], str],
                                                          list[_TableRoleHit]]:
    """The hits one finding reports: those whose tables still resolve to one
    entry and show one shape (#1590), keyed by entry index, shape and title."""
    groups: dict[tuple[object, tuple[str, str], str], list[_TableRoleHit]] = {}
    for hit in hits:
        groups.setdefault((hit.idx, hit.shape, hit.title), []).append(hit)
    return groups


def _table_role_message(idx: object, shape: tuple[str, str], tables_hit: int) -> str:
    """What the finding for one group of `_table_role_groups` says."""
    where = f"entry {idx}" if idx is not None else "a grant table"
    count = f" in {tables_hit} grant tables" if tables_hit > 1 else ""
    return f"{where}: {shape[1]}{count} ({shape[0]}, #1403)"


def _table_role_findings(stage4: dict, table_rows: list[list[list[str]]],
                         owner: frozenset[str], reported: set[object]) -> list[dict]:
    """A finding per grant entry whose rendered table shows a role shape.
    Tables that still resolve to one entry and show one shape give one
    finding that counts them (#1590)."""
    groups = _table_role_groups(_table_role_hits(stage4, table_rows, owner, reported))
    return [_finding("role_consistency", ROLE_SHAPE_SEVERITY[shape[0]],
                     _table_role_message(idx, shape, len(group)),
                     [title[:FIELD_EVIDENCE_VALUE_CHARS]])
            for (idx, shape, title), group in groups.items()]


def lint_role_consistency(stage4: dict,
                          table_rows: list[list[list[str]]] | None = None) -> list[dict]:
    """A grant table that misstates who led the grant (#1403). One finding
    per grant entry, for the first shape it shows (see the shapes above),
    plus, only when the docx was read, one per grant entry and render shape
    its rendered tables show, counting the tables (`_table_role_findings`,
    #1590). The owner is
    `cv_owner.last_name`; with none, no shape that names the owner fires.
    Not judged from stage 4: an empty `pi_role` against the source's label
    (the render shape owner_pi_role_empty reads that off the table), a
    co-PI, or text that gives the owner both roles."""
    owner = _owner_surname_words(stage4)
    shaped = _entry_role_shapes(stage4, owner)
    findings = [_finding(
        "role_consistency", ROLE_SHAPE_SEVERITY[shape[0]],
        f"entry {entry.get('element_idx_start')} ({entry.get('taxonomy_code')}): "
        f"{shape[1]} ({shape[0]}, #1403)",
        [str(entry.get("text", ""))[:FIELD_EVIDENCE_VALUE_CHARS]]) for entry, shape in shaped]
    if table_rows is not None:
        reported = {entry.get("element_idx_start") for entry, _ in shaped}
        findings.extend(_table_role_findings(stage4, table_rows, owner, reported))
    return findings


def _entry_role_shapes(stage4: dict, owner: frozenset[str]) -> list[tuple[dict, tuple[str, str]]]:
    """Each grant entry whose stage-4 fields show a role shape, with the shape."""
    shaped = []
    for entry in stage4.get("entries", []):
        fields = entry.get("extracted_fields")
        if entry.get("taxonomy_code") not in GRANT_CODES or not isinstance(fields, Mapping):
            continue
        shape = _entry_role_shape(entry, fields, owner)
        if shape:
            shaped.append((entry, shape))
    return shaped


def owner_pi_role_empty_tables(stage4: dict, table_rows: list[list[list[str]]]) -> dict[int, str]:
    """The grant tables lint_role_consistency reports as owner_pi_role_empty
    (the PI cell names the CV owner and "Your role:" is empty), by their
    index among the document's top-level tables, each with the message of
    the finding that reports it. The review copy suggests "PI" there as a
    tracked insertion (#1591): the shape's certain fix. A finding can
    report several tables, so its comment goes only once all are fixed."""
    owner = _owner_surname_words(stage4)
    reported = {entry.get("element_idx_start") for entry, _ in _entry_role_shapes(stage4, owner)}
    groups = _table_role_groups(_table_role_hits(stage4, table_rows, owner, reported))
    return dict(sorted((hit.table, _table_role_message(idx, shape, len(group)))
                       for (idx, shape, _), group in groups.items()
                       if shape[0] == ROLE_SHAPE_OWNER_PI_ROLE_EMPTY for hit in group))


# --- grant_facts ----------------------------------------------------------------
#
# #1588's first fact-accounting slice: the grant numbers and dollar amounts a
# grant entry's text states, against the grant table stage 6 renders for that
# entry. Stage 4 extracts the grants of one code in one call, and an entry can
# come back carrying another entry's values (#1575: YUYVIG UVZNIC 592, an R01
# rendered with entry 603's amount and dates, its own amount nowhere in the
# document). year_not_in_source flagged that entry only because the borrowed
# values carried a year; a borrowed amount or grant number passes every other
# lint. Three shapes, at most one finding of each per entry:
#
#   value_not_in_source  a grant number or amount on the entry's rendered table
#                        (its Award Source, title and costs rows, the rows stage
#                        4's fields fill) that the entry's own text does not
#                        state in any format. The message names the other grant
#                        entries whose text does: the #1575 copy.
#   value_missing        a grant number or amount the entry's text states that
#                        is neither on its rendered table nor anywhere outside
#                        the other grants' tables (the Appendix, a sub-point, a
#                        note), so the reader never sees it.
#   wrong_slot           an amount the entry's text states, on the costs row of
#                        the other kind (#1672): under "Total award:" or "Total
#                        requested:" though labelled per year (yearly_as_total,
#                        CKDDEG 110, AOJEQD 429), or under "Annual direct
#                        costs:" though labelled as the whole award
#                        (total_as_annual, ASRNQM). The label is read beside
#                        the amount in the rendered cell ("$250,000/yr") and in
#                        the entry's text.
#
# A value matches through reformatting: an amount by its dollars ("$1.5M",
# "$1,500,000", "1500000"), within half the last digit it states, and a grant
# number by its identity (an NIH number by institute and serial, "5R01
# CA012345-01A1" = "CA-12345"; another format by its letters and digits).
# Report-only, INFO, and a review-copy comment only (doctor/PRECISION.md, GF-1
# and GF-2).

#: The finding's shapes, named in its message (`precision.finding_precision`).
GRANT_FACT_NOT_IN_SOURCE = "value_not_in_source"
GRANT_FACT_MISSING = "value_missing"
GRANT_FACT_WRONG_SLOT = "wrong_slot"
#: wrong_slot's two cases, named in its message.
WRONG_SLOT_YEARLY_AS_TOTAL = "yearly_as_total"
WRONG_SLOT_TOTAL_AS_ANNUAL = "total_as_annual"
#: Values a finding's message lists; it counts the rest.
GRANT_FACTS_MAX_LISTED = 4
#: The rendered rows value_not_in_source reads: the ones stage 4's fields
#: fill. A goals row can carry another entry's prose by design (#958), so it
#: is read only as somewhere a stated value reaches the reader.
_FACT_AMOUNT_ROWS = frozenset({ANNUAL_COSTS_LABEL, TOTAL_AWARD_LABEL,
                               TOTAL_REQUESTED_LABEL, SHARE_LABEL})
_FACT_NUMBER_ROWS = frozenset({AWARD_SOURCE_LABEL, PROJECT_TITLE_LABEL})
#: The costs rows that show a grant's whole award; wrong_slot reads them, and
#: the yearly row, ANNUAL_COSTS_LABEL.
_TOTAL_AMOUNT_ROWS = frozenset({TOTAL_AWARD_LABEL, TOTAL_REQUESTED_LABEL})
#: The stage-4 fields that say which of several same-titled entries a rendered
#: table came from: stage 6 renders them newest first, not in stage-4 order.
_PRODUCER_AMOUNT_KEYS = ("annual_direct_costs", "annual_funding", "total_funding",
                         "total_funding_requested", "share_total")
_PRODUCER_DATE_KEYS = ("start_date", "end_date")

#: A dollar amount: "$123,456", "$1.5M", "$250K", "US$ 40,000", "USD 12,345",
#: "$2 million", and "$12, 345" as a PDF conversion spaces it. The currency
#: mark is optional, but a number without one must not continue a word or
#: another number ("R01", "1.5").
_AMOUNT_RE = re.compile(
    r"(?:(?P<cur>US\$|\$|USD)\s?|(?<![\w.,$]))"
    r"(?P<int>\d{1,3}(?:,\s?\d{3}(?!\d))+|\d+)(?:\.(?P<frac>\d+))?"
    r"(?:\s?(?P<mult>(?i:million|thousand|mil|mm|k|m))(?![A-Za-z]))?")
_AMOUNT_MULTIPLIERS = MappingProxyType({
    "k": 1_000, "thousand": 1_000, "m": 1_000_000, "mm": 1_000_000,
    "mil": 1_000_000, "million": 1_000_000})
#: How far apart two amounts written in whole dollars or cents may be and
#: still be one amount: stage 6 rounds cents away ("$1,200.50" -> "$1,201").
AMOUNT_ROUNDING_DOLLARS = Decimal(1)
#: Decimals that may instead be a thousands group ("$123.000").
THOUSANDS_DOT_DIGITS = 3

#: An NIH-style grant number: an optional application type, an activity code
#: ("R01", "K08", "UL1", "RO1" as typed), the institute and the serial, with
#: an optional year and suffix ("5R01 CA012345-01A1", "P30-CA90001",
#: "NIH-R01 #NS90002-01", "HL-90003"). Without an activity code the institute
#: must touch its serial or join it by a hyphen, so a ZIP code ("NY 10001")
#: is not read as one.
_NIH_GRANT_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[1-9][\s-]?)?"
    r"(?:(?P<activity>[A-Z][0-9O]{2}|[A-Z]{2}[0-9])(?:\s?/\s?[A-Z][0-9]{2})?[\s-]*#?\s*)?"
    r"(?P<ic>[A-Z]{2})(?P<sep>[\s-]?)(?P<serial>\d{5,6})(?:-\d{2}(?:[A-Z]\d)?)?(?![0-9])")
#: The other sponsors' formats seen on the EBYSBC/s7ab/pilot and YUYVIG
#: farms, matched by their letters and digits: a ClinicalTrials.gov id, a DoD
#: or ONR award ("W81XWH-99-1-0001", "DAMD17-99-1-0002", "N000149910003"), an
#: NSF award by its directorate ("DMS-9900001"; a two-letter word before a
#: bare NSF number is a role, "PI 9900002"), a VA HSR&D project ("IIR 99-001") and an AHA or
#: foundation award ("99SDG9000001").
_OTHER_GRANT_ID_RES = (
    re.compile(r"(?<![A-Za-z0-9])NCT\s?\d{8}(?![0-9])"),
    re.compile(r"(?<![A-Za-z0-9])(?:W81XWH|DAMD17|HU0001|N00014)-?\d{2}-?\d-?\d{4}(?![0-9])"),
    re.compile(r"(?<![A-Za-z0-9])[A-Z]{3,4}[ -]\d{7}(?![0-9])"),
    re.compile(r"(?<![A-Za-z0-9])(?:IIR|PPO|SDR|CDA|RRP|QUE)[\s-]?\d{2}-\d{3}(?![0-9])"),
    re.compile(r"(?<![A-Za-z0-9])\d{2}[A-Z]{2,5}\d{5,8}(?![0-9])"),
)


#: A letter a PDF's text layer types for a digit, when beside one.
_OCR_DIGIT_RE = re.compile(r"(?<=\d)[lO]|[lO](?=\d)")
_OCR_DIGITS = MappingProxyType({"l": "1", "O": "0"})


class GrantFact(NamedTuple):
    """One grant number or dollar amount: as written, and as compared."""
    text: str
    key: str = ""                  # a grant number's identity; "" for an amount
    # An amount's dollars, each way it can be read ("$123.000": 123 or
    # 123,000); empty for a grant number.
    readings: tuple[Decimal, ...] = ()
    tolerance: Decimal = AMOUNT_ROUNDING_DOLLARS


class FactHaystack(NamedTuple):
    """Every grant number and amount a body of text holds, in any format."""
    amounts: tuple[GrantFact, ...]
    grant_keys: frozenset[str]
    alnum: str


class _EntryFacts(NamedTuple):
    """One grant entry (every stage-4 entry sharing its first element) as
    grant_facts reads it: its text, and the rendered tables matched to it."""
    idx: object
    code: str
    text: str
    tables: list[dict[str, str]]
    #: Per table, the fewest months its stage-4 record states the grant
    #: runs (`_stage4_span_months`), or None.
    stage4_months: list[int | None]


def _amount_fact(match: re.Match[str]) -> GrantFact:
    """One `_AMOUNT_RE` match as an amount. A number with three decimals and
    no multiplier is read both ways, since a CV may write "$123.000" for
    $123,000."""
    frac = match["frac"] or ""
    multiplier = Decimal(_AMOUNT_MULTIPLIERS[match["mult"].lower()] if match["mult"] else 1)
    value = Decimal(re.sub(r"[,\s]", "", match["int"]) + (f".{frac}" if frac else "")) * multiplier
    # "$1.5M" states the hundred thousands: anything within 50,000 is it.
    tolerance = (Decimal(1).scaleb(-len(frac)) * multiplier / 2 if match["mult"]
                 else AMOUNT_ROUNDING_DOLLARS)
    dotted = len(frac) == THOUSANDS_DOT_DIGITS and not match["mult"]
    return GrantFact(match.group(0).strip(),
                     readings=(value, value * 1000) if dotted else (value,),
                     tolerance=tolerance)


def _amounts(text: str, *, marked_only: bool) -> list[GrantFact]:
    """The dollar amounts in ``text``; with ``marked_only``, only those
    written with a currency mark, which is what makes a number an amount."""
    return [_amount_fact(match) for match in _AMOUNT_RE.finditer(text)
            if match["cur"] or not marked_only]


def _grant_ids(text: str) -> list[GrantFact]:
    """The grant numbers in ``text``, each format once per span. A
    lowercase "l" or a capital "O" beside a digit is read as the digit, as a
    PDF's text layer can type them ("U0l AI90l23" for U01 AI90123)."""
    text = _OCR_DIGIT_RE.sub(lambda match: _OCR_DIGITS[match.group(0)], text)
    found, taken = [], []
    for match in _NIH_GRANT_ID_RE.finditer(text):
        if match["activity"] or not match["sep"].isspace():
            found.append(GrantFact(match.group(0).strip(),
                                   key=f"{match['ic']}{int(match['serial'])}"))
            taken.append(match.span())
    for pattern in _OTHER_GRANT_ID_RES:
        for match in pattern.finditer(text):
            if not any(lo < match.end() and match.start() < hi for lo, hi in taken):
                found.append(GrantFact(match.group(0).strip(), key=_alnum(match.group(0)).upper()))
                taken.append(match.span())
    return found


def _fact_haystack(texts: Iterable[str]) -> FactHaystack:
    """What ``texts`` hold. Read also upper-cased: a sub-point's text comes
    lowercased (`SubpointText`)."""
    text = "\n".join(texts)
    return FactHaystack(tuple(_amounts(text, marked_only=False)),
                        frozenset(fact.key for fact in [*_grant_ids(text), *_grant_ids(text.upper())]),
                        _alnum(text))


def _same_amount(one: GrantFact, other: GrantFact) -> bool:
    """Whether two amounts are one, within the looser of their tolerances."""
    return any(abs(mine - theirs) <= max(one.tolerance, other.tolerance)
               for mine in one.readings for theirs in other.readings)


def _holds_fact(haystack: FactHaystack, fact: GrantFact) -> bool:
    """Whether ``haystack`` holds ``fact``, however reformatted."""
    if fact.readings:
        return any(_same_amount(fact, amount) for amount in haystack.amounts)
    return fact.key in haystack.grant_keys or _alnum(fact.text) in haystack.alnum


def _distinct(facts: Iterable[GrantFact]) -> list[GrantFact]:
    """``facts`` with each amount and grant number once, first spelling kept."""
    seen: set[object] = set()
    kept = []
    for fact in facts:
        identity = fact.key or fact.readings
        if identity not in seen:
            seen.add(identity)
            kept.append(fact)
    return kept


def _stated_facts(text: str) -> list[GrantFact]:
    """The grant numbers and currency-marked amounts an entry's text states."""
    return _distinct([*_grant_ids(text), *_amounts(text, marked_only=True)])


def _rendered_facts(cells: Mapping[str, str]) -> list[GrantFact]:
    """The grant numbers and amounts on a rendered grant table's
    stage-4-filled rows. A costs row holds only amounts, so its numbers count
    without a currency mark."""
    facts: list[GrantFact] = []
    for label, value in cells.items():
        if label in _FACT_NUMBER_ROWS:
            facts.extend(_grant_ids(value))
        if label in _FACT_AMOUNT_ROWS:
            facts.extend(_amounts(value, marked_only=False))
    return _distinct(facts)


def _listed(facts: list[GrantFact]) -> str:
    shown = ", ".join(fact.text for fact in facts[:GRANT_FACTS_MAX_LISTED])
    rest = len(facts) - GRANT_FACTS_MAX_LISTED
    return f"{shown} and {rest} more" if rest > 0 else shown


def _producer_score(fields: Mapping[str, object], cells: Mapping[str, str]) -> int:
    """How many of an entry's amounts, grant numbers and years a rendered
    grant table shows: the table came from the entry that scores highest."""
    shown = _fact_haystack(cells.values())
    duration = cells.get(DURATION_LABEL, "")
    amounts = [fact for key in _PRODUCER_AMOUNT_KEYS
               for fact in _amounts(str(fields.get(key) or ""), marked_only=False)]
    numbers = _grant_ids(str(fields.get("grant_number") or ""))
    years = [year for key in _PRODUCER_DATE_KEYS for year in _value_years(fields.get(key))]
    return (sum(_holds_fact(shown, fact) for fact in [*amounts, *numbers])
            + sum(year in duration or f"/{year[2:]}" in duration for year in years))


def _table_producers(rendered: list[dict], tables: list[dict[str, str]]) -> list[dict | None]:
    """The entry each rendered grant table was rendered from, or None. A
    table's title names its candidates (`_grant_entries_by_title`), and of
    those not yet taken, the one whose amounts, number and years the table
    shows best (`_producer_score`): role_consistency's title-and-role match
    (`_table_entries`) pairs same-titled renewals in stage-4 order, which on
    the EBYSBC farm read four correct pairs as swapped values."""
    by_title = _grant_entries_by_title({"entries": rendered})
    taken: set[int] = set()
    producers: list[dict | None] = []
    for cells in tables:
        candidates = by_title.get(norm(cells.get(PROJECT_TITLE_LABEL, "")), [])
        free = [entry for entry in candidates if id(entry) not in taken] or candidates
        producer = max(free, key=lambda entry: _producer_score(entry["extracted_fields"], cells),
                       default=None)
        if producer is not None:
            taken.add(id(producer))
        producers.append(producer)
    return producers


def _text_outside_grant_tables(blocks: list[tuple[str, str]] | None,
                               grant_tables: set[int]) -> list[str]:
    """Every rendered block but the grant tables: paragraphs (the Appendix
    among them) and other tables. Block tables and `table_rows` both list the
    document's top-level tables in body order, so the n-th table block is
    table n."""
    texts, table_at = [], 0
    for kind, text in blocks or ():
        if kind == "table":
            if table_at not in grant_tables:
                texts.append(text)
            table_at += 1
        else:
            texts.append(text)
    return texts


def _grant_fact_entries(stage4: dict, table_rows: list[list[list[str]]]
                        ) -> tuple[list[_EntryFacts], list[dict[str, str]]]:
    """Each grant entry with the rendered tables it produced, and the grant
    tables matched to no entry (`_table_producers`), over the entries stage 6
    renders: stage 4's records fanned out, so a table rendered from one of an
    entry's records is the entry's."""
    entries = [entry for entry in stage4.get("entries", [])
               if entry.get("taxonomy_code") in GRANT_CODES
               and isinstance(entry.get("extracted_fields"), Mapping)]
    tables = _grant_tables(table_rows)
    rendered = fan_out_multi_record_entries(entries, FIELD_SCHEMAS, records_key=STAGE4_RECORDS_KEY)
    owned: dict[object, list[dict[str, str]]] = {}
    months: dict[object, list[int | None]] = {}
    unmatched = []
    for (_, cells), entry in zip(tables, _table_producers(rendered, [cells for _, cells in tables]),
                                 strict=True):
        if entry is not None:
            owned.setdefault(entry.get("element_idx_start"), []).append(cells)
            months.setdefault(entry.get("element_idx_start"), []).append(_stage4_span_months(entry))
        else:
            unmatched.append(cells)
    texts: dict[object, list[str]] = {}
    codes: dict[object, str] = {}
    for entry in entries:
        idx = entry.get("element_idx_start")
        texts.setdefault(idx, []).append(str(entry.get("text") or ""))
        codes.setdefault(idx, str(entry.get("taxonomy_code")))
    return ([_EntryFacts(idx, codes[idx], "\n".join(dict.fromkeys(parts)), owned.get(idx, []),
                         months.get(idx, []))
             for idx, parts in texts.items()], unmatched)


# wrong_slot (#1672). The words that label an amount: those before it, back
# to the break after the amount before it (to the start of its cell for the
# first), and those after it, up to the next break. An amount labelled only
# "direct" on a multi-year grant (ZASOTV 898) is read neither way: whether it
# is a yearly figure is an open owner question on #1672.

#: An amount's label says per year: "per year", "/yr", "yearly", "per annum",
#: "each year", "annual" or "annually" (but not an annual meeting, report or
#: award, though an "annual award amount" is), or one numbered year, "Year
#: 3" or "Yr 3" ("Year 1-5" is a span).
_PER_YEAR_RE = re.compile(
    r"\bper[\s-]+(?:year|yr|annum|budget\s+(?:year|period))\b|/\s*y(?:ea)?r\b|\byearly\b"
    r"|\beach\s+year\b|\bannual(?:ly)?\b(?!\s+(?:meeting|conference|symposium|congress|session"
    r"|review|report|award(?!\s+amount)))|\by(?:ea)?r\s*\d{1,2}\b(?!\s*(?:-|–|to)\s*\d)",
    re.IGNORECASE)
#: A fiscal year ("FY 2022", "FY22"): one year's figure on a grant longer
#: than a budget year, the whole award on one that is not, so it reads as per
#: year only on a rendered span longer than ONE_BUDGET_YEAR_MAX_MONTHS.
_FISCAL_YEAR_RE = re.compile(r"\bFY\s*'?\d{2,4}\b|\bfiscal\s+year\b", re.IGNORECASE)
#: An amount's label says the whole award: "total", "overall", "cumulative",
#: "over 5 years", "for the project period". A date range beside an amount
#: says neither: it is the grant's dates.
_WHOLE_AWARD_RE = re.compile(
    r"\btotal\b|\boverall\b|\bcumulative\b|\bproject\s+period\b|\bentire\s+(?:award|project|period)\b"
    r"|\b(?:over|for)\s+(?:the\s+)?(?:\d+|two|three|four|five|six|seven|eight|nine|ten)\s+years?\b",
    re.IGNORECASE)
#: Where the text between two amounts splits: what comes before the first
#: break labels the amount before it, the rest the amount after it.
_LABEL_BREAK_RE = re.compile(r"[,;\t\n]|\.(?=\s)|\)\s")
_CELL_BREAK_RE = re.compile(r"[\t\n]")
#: A sentence break: an amount's label is in its own sentence ("Renewed
#: annually for a decade. Overall: $X" labels a whole award).
_SENTENCE_BREAK_RE = re.compile(r"[.!?]\s+(?=[A-Z])")
LABEL_LEAD_CHARS = 80
LABEL_TRAIL_CHARS = 40
#: An unmarked number this large, and not a year, is an amount to cut label
#: windows around ("Total costs 1,250,000"); a smaller one is a day, a month
#: or a year number.
UNMARKED_AMOUNT_MIN_DOLLARS = Decimal(1000)
_YEAR_NUMBER_RE = re.compile(r"(?:19|20)\d\d")
#: A grant this long or shorter is one budget year (12 months, with a
#: month's slack), whose yearly figure is also its whole award.
ONE_BUDGET_YEAR_MAX_MONTHS = 13
#: A rendered "Duration of support:" span: "08/17-07/21", "2017-2021".
_DURATION_SPAN_RE = re.compile(
    r"(?:(?P<m1>\d{1,2})/)?(?P<y1>\d{4}|\d{2})\s*[-–]\s*(?:(?P<m2>\d{1,2})/)?(?P<y2>\d{4}|\d{2})")
_DURATION_YEAR_RE = re.compile(r"\d{4}")
#: A stage-4 date: "2023-11-07", "2023-11", "11/2023", "2023".
_STAGE4_DATE_RE = re.compile(r"(?:(?P<m1>\d{1,2})/)?(?P<y>(?:19|20)\d\d)(?:-(?P<m2>\d{1,2})\b)?")
#: A grant's length stated after a duration label: "Duration of support: |
#: 1 year", "Duration: 6 months".
_STATED_LENGTH_RE = re.compile(
    r"\bduration\b[^:\n]{0,30}:[\s|]*(?P<count>\d{1,2}|one|two|three|four|five|six|seven|eight"
    r"|nine|ten|eleven|twelve)\s*(?P<unit>years?|yrs?|months?|mos?)\b", re.IGNORECASE)
_NUMBER_WORDS = MappingProxyType({word: at for at, word in enumerate(
    ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
     "twelve"), start=1)})
#: A rendered Duration that is a length of time, not dates: "1 year",
#: "6 months" (#2094).
_DURATION_LENGTH_RE = re.compile(
    r"(?P<n>\d+(?:\.\d+)?)[\s-]*(?:(?P<years>years?|yrs?\.?)|months?|mos?\.?)", re.IGNORECASE)
MONTHS_PER_YEAR = 12


class _LabelledAmount(NamedTuple):
    """An amount in a body of text, with the words that label it."""
    fact: GrantFact
    label: str


class _AmountLabels(NamedTuple):
    """What the labels of one rendered amount say, in its cell and in the
    entry's text."""
    per_year: bool
    whole_award: bool
    stated: bool        # the entry's text states the amount


def _first_clause(text: str) -> str:
    """``text`` up to its first break."""
    cut = _LABEL_BREAK_RE.search(text)
    return text[:cut.start()] if cut else text


def _split_gap(gap: str) -> tuple[str, str]:
    """The text between two amounts, as the words after the first and the
    words before the second. An open parenthesis that the second amount sits
    in labels the second ("$X (annual direct costs $Y)"); otherwise the gap
    splits at its first break."""
    opened = gap.rfind("(")
    if opened >= 0 and ")" not in gap[opened:]:
        return _first_clause(gap[:opened]), gap[opened + 1:]
    cut = _LABEL_BREAK_RE.search(gap)
    return (gap[:cut.start()], gap[cut.end():]) if cut else (gap, "")


def _lead_label(lead: str) -> str:
    """The words before an amount, within its cell (or the cell before, when
    the amount opens its cell: "Annual Direct Costs<TAB>$X") and its sentence."""
    cells = _CELL_BREAK_RE.split(lead)
    lead = f"{cells[-2]} {cells[-1]}" if len(cells) > 1 and not cells[-1].strip() else cells[-1]
    return _SENTENCE_BREAK_RE.split(lead)[-1][-LABEL_LEAD_CHARS:]


def _labelled_amounts(text: str) -> list[_LabelledAmount]:
    """The amounts in ``text``, each with its label: every currency-marked
    amount, and every unmarked one of UNMARKED_AMOUNT_MIN_DOLLARS or more
    that is not a year."""
    found = [(match, _amount_fact(match)) for match in _AMOUNT_RE.finditer(text)]
    found = [(match, fact) for match, fact in found
             if match["cur"] or (min(fact.readings) >= UNMARKED_AMOUNT_MIN_DOLLARS
                                 and not _YEAR_NUMBER_RE.fullmatch(fact.text))]
    spans = [match.span() for match, _ in found]
    gaps = [_split_gap(text[end:start]) for (_, end), (start, _) in itertools.pairwise(spans)]
    labelled = []
    for at, (_, fact) in enumerate(found):
        lead = gaps[at - 1][1] if at else text[:spans[0][0]]
        trail = gaps[at][0] if at < len(gaps) else _first_clause(text[spans[at][1]:])
        labelled.append(_LabelledAmount(fact, f"{_lead_label(lead)} {trail[:LABEL_TRAIL_CHARS]}"))
    return labelled


def _shortest_span_months(duration: str) -> int | None:
    """The fewest months a rendered "Duration of support:" can span: a year
    with no month starts in December or ends in January ("2017-2018" is 2),
    and a year alone is 1; a length of time is its months ("1 year" is 12).
    None for an open or start-only duration."""
    duration = duration.strip()
    if _DURATION_YEAR_RE.fullmatch(duration):
        return 1
    length = _DURATION_LENGTH_RE.fullmatch(duration)
    if length:
        months = round(float(length["n"]) * (MONTHS_PER_YEAR if length["years"] else 1))
        return months if months > 0 else None
    span = _DURATION_SPAN_RE.fullmatch(duration)
    if not span:
        return None
    start = int(span["y1"]) if len(span["y1"]) == 4 else expand_two_digit_year(int(span["y1"]))
    end = int(span["y2"]) if len(span["y2"]) == 4 else year_at_or_after(span["y2"], start)
    months = (end - start) * 12 + int(span["m2"] or 1) - int(span["m1"] or 12) + 1
    return months if months > 0 else None


def _stage4_date(value: object) -> str | None:
    """A stage-4 date field as a rendered duration writes it, "m/yyyy" or
    "yyyy" ("2023-11-07" -> "11/2023"); None for a value with no year."""
    match = _STAGE4_DATE_RE.search(str(value or ""))
    if not match:
        return None
    month = match["m1"] or match["m2"]
    return f"{int(month)}/{match['y']}" if month else match["y"]


def _stage4_span_months(record: Mapping) -> int | None:
    """The fewest months a grant's stage-4 record states it runs: from its
    start and end dates as `_shortest_span_months` reads a rendered span,
    else from a stated length after a duration label in its text ("Duration
    of support: 1 year"), which stage 6 renders blank (MQZMMA, held-out
    replay 2026-11-05). None when it states neither."""
    fields = record.get("extracted_fields")
    fields = fields if isinstance(fields, Mapping) else {}
    start, end = _stage4_date(fields.get("start_date")), _stage4_date(fields.get("end_date"))
    if start and end:
        return _shortest_span_months(f"{start}-{end}")
    stated = _STATED_LENGTH_RE.search(str(record.get("text") or ""))
    if not stated:
        return None
    count = stated["count"].lower()
    count_value = int(count) if count.isdigit() else _NUMBER_WORDS[count]
    return count_value * (12 if stated["unit"].lower().startswith("y") else 1)


def _reads_per_year(label: str, multi_year: bool) -> bool:
    """Whether ``label`` gives its amount for one year; a fiscal year counts
    only on a grant longer than a budget year."""
    return bool(_PER_YEAR_RE.search(label) or (multi_year and _FISCAL_YEAR_RE.search(label)))


def _amount_labels(shown: _LabelledAmount, stated: list[_LabelledAmount],
                   multi_year: bool) -> _AmountLabels:
    """What labels a rendered amount: its cell's words and those beside each
    place the entry's text states it. A label with a per-year word is per
    year even when it also says total ("Total Costs per Year")."""
    in_text = [amount.label for amount in stated if _same_amount(amount.fact, shown.fact)]
    labels = [shown.label, *in_text]
    per_year = [_reads_per_year(label, multi_year) for label in labels]
    whole_award = [bool(_WHOLE_AWARD_RE.search(label)) and not yearly
                   for label, yearly in zip(labels, per_year, strict=True)]
    return _AmountLabels(any(per_year), any(whole_award), stated=bool(in_text))


def _wrong_slot_row(value: str, stated: list[_LabelledAmount], multi_year: bool, *,
                    total_row: bool) -> list[GrantFact]:
    """The amounts on one rendered costs row, when every one of them is
    stated in the entry's text and labelled only for the other row: per year
    on a total row, the whole award on the yearly row. A row that also shows
    any other amount shows a figure of its own kind, and is left alone."""
    shown = _labelled_amounts(value)
    for amount in shown:
        labels = _amount_labels(amount, stated, multi_year)
        other_kind_only = (labels.per_year and not labels.whole_award if total_row
                           else labels.whole_award and not labels.per_year)
        if not (labels.stated and other_kind_only):
            return []
    return [amount.fact for amount in shown]


def _wrong_slots(entry: _EntryFacts) -> dict[str, list[GrantFact]]:
    """wrong_slot's amounts on ``entry``'s rendered tables, per costs row
    label. A table whose duration is one budget year is skipped: its yearly
    figure is also its whole award. A table whose Duration renders blank is
    read by its stage-4 record's (`_stage4_span_months`)."""
    stated = _labelled_amounts(entry.text)
    found: dict[str, list[GrantFact]] = {}
    for cells, stage4_months in zip(entry.tables, entry.stage4_months, strict=True):
        duration = cells.get(DURATION_LABEL, "")
        months = _shortest_span_months(duration) if duration.strip() else stage4_months
        if months is not None and months <= ONE_BUDGET_YEAR_MAX_MONTHS:
            continue
        multi_year = months is not None and months > ONE_BUDGET_YEAR_MAX_MONTHS
        for label, value in cells.items():
            if label not in _TOTAL_AMOUNT_ROWS and label != ANNUAL_COSTS_LABEL:
                continue
            amounts = _wrong_slot_row(value, stated, multi_year, total_row=label in _TOTAL_AMOUNT_ROWS)
            if amounts:
                found.setdefault(label, []).extend(amounts)
    return found


def _wrong_slot_message(entry: _EntryFacts, rows: Mapping[str, list[GrantFact]]) -> str:
    parts = []
    for label, amounts in rows.items():
        if label == ANNUAL_COSTS_LABEL:
            kind = f"as the whole award ({WRONG_SLOT_TOTAL_AS_ANNUAL})"
        else:
            kind = f"per year ({WRONG_SLOT_YEARLY_AS_TOTAL})"
        parts.append(f'{_listed(_distinct(amounts))} under "{label}", which is labelled {kind}')
    return f"entry {entry.idx} ({entry.code}): {GRANT_FACT_WRONG_SLOT}: {'; '.join(parts)} (#1672)"


def _not_in_source_message(entry: _EntryFacts, foreign: list[GrantFact],
                           sources: Mapping[object, FactHaystack]) -> str:
    """value_not_in_source for ``entry``, naming the grant entries whose own
    text states one of its foreign values."""
    others = [idx for idx, haystack in sources.items()
              if idx != entry.idx and any(_holds_fact(haystack, fact) for fact in foreign)]
    named = ", ".join(f"entry {idx}" for idx in others[:GRANT_FACTS_MAX_LISTED])
    origin = f"; it is in the text of {named}" if others else ""
    return (f"entry {entry.idx} ({entry.code}): {GRANT_FACT_NOT_IN_SOURCE}: {_listed(foreign)} "
            f"on its rendered grant table, which the entry's own text does not state{origin} (#1588)")


def _missing_message(entry: _EntryFacts, missing: list[GrantFact]) -> str:
    return (f"entry {entry.idx} ({entry.code}): {GRANT_FACT_MISSING}: {_listed(missing)}, stated "
            f"in the entry's text, is neither on its rendered grant table nor anywhere outside "
            f"the other grants' tables (#1588)")


def _fact_anchor(entry: _EntryFacts) -> list[str]:
    """A finding's evidence: the title of the entry's first rendered table,
    which the review copy comments on, else the entry's text."""
    title = entry.tables[0].get(PROJECT_TITLE_LABEL) if entry.tables else None
    return [title or entry.text[:FIELD_EVIDENCE_VALUE_CHARS]]


def lint_grant_facts(stage4: dict, table_rows: list[list[list[str]]],
                     blocks: list[tuple[str, str]] | None = None,
                     subpoints: SubpointText | None = None) -> list[dict]:
    """Grant numbers and dollar amounts, source against render (#1588): per
    grant entry, a value_not_in_source finding for the values its rendered
    table shows that its text lacks, a value_missing finding for the
    values its text states that the reader sees nowhere, and a wrong_slot
    finding for the amounts on the costs row of the other kind (#1672; see
    the shapes above). `blocks` and `subpoints` widen where a stated value
    may still reach the reader; without them, only its table counts. INFO."""
    entries, unmatched = _grant_fact_entries(stage4, table_rows)
    grant_tables = {at for at, _ in _grant_tables(table_rows)}
    outside = _fact_haystack([
        *_text_outside_grant_tables(blocks, grant_tables),
        *(value for cells in unmatched for value in cells.values()),
        subpoints.text if subpoints else ""])
    sources = {entry.idx: _fact_haystack([entry.text]) for entry in entries}
    findings = []
    for entry in entries:
        foreign = _distinct(fact for cells in entry.tables for fact in _rendered_facts(cells)
                            if not _holds_fact(sources[entry.idx], fact))
        if foreign:
            findings.append(_finding("grant_facts", "INFO",
                                     _not_in_source_message(entry, foreign, sources),
                                     _fact_anchor(entry)))
        shown = _fact_haystack(value for cells in entry.tables for value in cells.values())
        missing = [fact for fact in _stated_facts(entry.text)
                   if not _holds_fact(shown, fact) and not _holds_fact(outside, fact)]
        if missing:
            findings.append(_finding("grant_facts", "INFO", _missing_message(entry, missing),
                                     _fact_anchor(entry)))
        wrong_slots = _wrong_slots(entry)
        if wrong_slots:
            findings.append(_finding("grant_facts", "INFO", _wrong_slot_message(entry, wrong_slots),
                                     _fact_anchor(entry)))
    return findings


# --- orphaned_fragments ------------------------------------------------------
#
# Stage 3b's fragment pass tags a short line `is_fragment` with the neighbour
# it belongs to, and stage 4 skips every fragment, so a fragment whose text is
# not in that neighbour's text reaches no record (#1256: JNATFN's title tail,
# BFSUMA's assignee, MQJAVH's examiner sessions). `stage3b.fragment_merge`
# folds the text in at the end of stage 3b and leaves a header, column label
# or organisation sub-heading out on purpose; those report INFO. Any other
# fragment left outside its parent is content lost, WARN. Reads stage 3b only:
# stage 4 extracts from the 3b text, so a line missing there is missing from
# every field.

#: Merge-skip reasons that leave a line out on purpose: a structural label, or
#: an organisation sub-heading left to #985's context stamp.
INTENDED_FRAGMENT_SKIPS = frozenset({SKIP_LABEL, SKIP_ORGANIZATION})


def lint_orphaned_fragments(stage3b: dict) -> list[dict]:
    """One finding per `is_fragment` entry whose text is not in its parent's
    text: INFO when stage 3b left it out on purpose, else WARN. Silent on a
    list holding a non-entry: `fragment_of` indexes the list as written."""
    entries = stage3b.get("entries") or []
    if not all(isinstance(e, dict) for e in entries):
        return []
    findings = []
    for idx, entry in enumerate(entries):
        if not entry.get("is_fragment") or fragment_text_in_parent(entries, idx):
            continue
        reason = merge_skip_reason(entries, idx) or "never merged"
        severity = "INFO" if reason in INTENDED_FRAGMENT_SKIPS else "WARN"
        findings.append(_finding(
            "orphaned_fragments", severity,
            f"entry {entry.get('element_idx_start')}: fragment of list index "
            f"{entry.get('fragment_of')} whose text no record holds ({reason})",
            [str(entry.get("text", ""))[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- appointment_title_overlong ----------------------------------------------
#
# Section D's schema has no description field, so stage 4 can write an
# appointment's duties into `title`, and the appointments table's Title column
# then carries the role plus a paragraph (#1205: YUYVIG DYLJXC 661/668, 310
# and 433 characters, which nothing flagged). Stage 6 moves the duty prose to
# a row under the appointment when it can find where the role ends
# (`split_appointment_title`); this lint reports the title either way, since
# the stage-4 record is wrong whether or not the render recovered from it.

#: An appointment role longer than this is not a role (#1205, owner decision
#: 2026-10-08). Measured on 1,763 D1-D3 titles over six farms (YUYVIG,
#: EBYSBC, NDMRSO, X6, EOAHMI, the 66-CV local farm): 6 are longer, and the
#: three a ';'-list of roles explains (EBYSBC QNZADH 0/35/39: a rank, a
#: deanship and a directorship, each under 100 characters) are judged by
#: their longest role instead, which is under it.
APPOINTMENT_TITLE_WARN_CHARS = 150

#: CVs list several concurrent roles in one title with this separator.
_APPOINTMENT_ROLE_SEPARATOR = ";"


def lint_appointment_title_overlong(stage4: dict) -> list[dict]:
    """A D1-D3 `title` one of whose ';'-separated roles is over
    `APPOINTMENT_TITLE_WARN_CHARS`: duty prose stage 4 packed into the role.
    WARN, one finding per entry. Says whether stage 6 can move the duties
    under the row or renders the title whole in the Title column."""
    findings = []
    for entry in _fields_entries(stage4):
        if entry.code not in POSITION_TAXONOMY_CODES:
            continue
        title = str(entry.fields.get("title") or "").strip()
        longest = max(len(role.strip()) for role in title.split(_APPOINTMENT_ROLE_SEPARATOR))
        if longest <= APPOINTMENT_TITLE_WARN_CHARS:
            continue
        role, duties = split_appointment_title(title)
        outcome = (f"stage 6 shows '{role[:FIELD_EVIDENCE_VALUE_CHARS]}' in the Title "
                   f"column and the rest on a row under it" if duties
                   else "rendered whole in the Title column")
        findings.append(_finding(
            "appointment_title_overlong", "WARN",
            f"entry {entry.element_idx} ({entry.code}): title is {len(title)} "
            f"characters, its longest '{_APPOINTMENT_ROLE_SEPARATOR}' part {longest}, "
            f"over {APPOINTMENT_TITLE_WARN_CHARS} -- duty prose in the role "
            f"field; {outcome}",
            [title[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- search_committee_role ---------------------------------------------------
#
# A search committee line names the post it recruits for: "Chair of Surgery
# Search Committee", "Search Committee for Dean", "Search Committee, Section
# Chief". Stage 4 can take that post as the owner's `role` on the committee,
# so the committees table says the owner was a Chair or a Director when they
# sat on the committee that hired one (#1573; HFQYOM KYRYIJ-06: "Chair of
# Surgery Search Committee" rendered with role Chair). The lint reports a
# record whose role names a title the entry text writes only as such a post.
# "Chair, Search Committee for Dean" is quiet: its "Chair" is not the post.

#: Codes whose `role` renders as the owner's role on a committee or in a
#: society: institutional committees (P) and the Q service rows.
SEARCH_COMMITTEE_ROLE_CODES = frozenset({"P", "Q1", "Q2", "Q3"})
#: Titles a search committee recruits for. A role naming none of them (a
#: Member, a Representative) cannot be a recruited post.
_RECRUITED_TITLES = ("chair", "chairman", "chairwoman", "chairperson", "dean", "director",
                     "chief", "president", "provost", "head", "chancellor", "officer",
                     "editor", "manager", "administrator")
_RECRUITED_TITLE_RE = re.compile(rf"\b(?:{'|'.join(_RECRUITED_TITLES)})\b", re.IGNORECASE)
_SEARCH_COMMITTEE = r"search\s+committees?"
#: "Search Committee for <post>", "Search Committee to recruit <post>": the
#: span after the connector, up to a comma, a dash or other break, so the
#: owner's own role after a dash ("... for Chief of Surgery - Chair") is not
#: read as part of the post. A hyphen inside a word ("Vice-Chair") is kept.
_COMMITTEE_FOR_RE = re.compile(
    rf"{_SEARCH_COMMITTEE}\s+(?:for|to\s+(?:recruit|select|hire|find|identify))\b"
    r"(?:(?!\s-\s)[^,;|.()\t–—])*",
    re.IGNORECASE)
#: "Search Committee, <unit>, <post>", "Search Committees<tab><post> <year>":
#: the list after the committee's lead-in (group 1), up to a sentence or
#: cell break. The lead-in is not part of the list: in "Search Committee -
#: Chair" the item is "Chair", the committee's own officer.
_COMMITTEE_LIST_RE = re.compile(rf"{_SEARCH_COMMITTEE}\s*[,:\t–—-]([^;|.()]*)", re.IGNORECASE)
#: What splits a committee list into its items: a comma, a colon, a tab, an
#: en or em dash, or a hyphen with a space on each side.
_COMMITTEE_LIST_BREAK_RE = re.compile(r"[,:\t–—]|\s-\s")
#: In "<title> of <X> Search Committee", an X that makes the committee the
#: title's object, not the post: it recruits faculty or staff, names its own
#: post ("Chair of the Dean Search Committee"), or is only an article.
_NOT_A_RECRUITED_POST_RE = re.compile(
    rf"\b(?:faculty|positions?|staff|{'|'.join(_RECRUITED_TITLES)})\b|^(?:an?|the|new)$",
    re.IGNORECASE)
#: "Chair of the Search Committee ..." reads as the committee's chair; "Chair
#: of the Department of Surgery Search Committee" names a post.
_THE_UNIT_RE = re.compile(
    r"the\s+(?:department|division|section|school|college|institute|center|centre)\s+of\b",
    re.IGNORECASE)
_ARTICLE_THE = "the "
#: A list item that is only the committee's own officer, once dates go:
#: "Search Committee, Chair 2010", "Search Committee, Co-Chair",
#: "Search Committee: Committee Chair".
_COMMITTEE_OFFICER_PREFIX_RE = re.compile(
    r"^(?:(?:search\s+)?committee\s+)?(?:(?:co|vice)[\s-]*)?", re.IGNORECASE)
_LIST_ITEM_DATES_RE = re.compile(r"[\d/–—-]+|\b(?:present|current)\b", re.IGNORECASE)


def _title_re(title: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(title)}\b", re.IGNORECASE)


def _posts_before_committee(text: str, title: str) -> set[int]:
    """Offsets of `title` written as "<title> [of|for X] Search Committee"."""
    pattern = re.compile(
        rf"\b{re.escape(title)}\b(?:\s+(?:of|for)\s+([^,;|\t()]{{1,80}}?))?\s+{_SEARCH_COMMITTEE}",
        re.IGNORECASE)
    starts = set()
    for match in pattern.finditer(text):
        post_of = (match.group(1) or "").strip()
        if _NOT_A_RECRUITED_POST_RE.search(post_of):
            continue
        if post_of.lower().startswith(_ARTICLE_THE) and not _THE_UNIT_RE.match(post_of):
            continue
        starts.add(match.start())
    return starts


def _posts_after_committee_for(text: str, title: str) -> set[int]:
    """Offsets of `title` inside "Search Committee for|to recruit ...". """
    return {match.start() + hit.start()
            for match in _COMMITTEE_FOR_RE.finditer(text)
            for hit in _title_re(title).finditer(match.group(0))}


def _list_item(items: str, start: int, end: int) -> str:
    """The item of a committee list holding items[start:end], dates dropped."""
    begin = max((brk.end() for brk in _COMMITTEE_LIST_BREAK_RE.finditer(items, 0, start)),
                default=0)
    stop = next((brk.start() for brk in _COMMITTEE_LIST_BREAK_RE.finditer(items, end)),
                len(items))
    return " ".join(_LIST_ITEM_DATES_RE.sub(" ", items[begin:stop]).split())


def _posts_in_committee_list(text: str, title: str) -> set[int]:
    """Offsets of `title` in a list after "Search Committee," whose item is
    more than the bare title: "Section Chief" is a post, "Chair" the officer."""
    starts = set()
    for match in _COMMITTEE_LIST_RE.finditer(text):
        items = match.group(1)
        for hit in _title_re(title).finditer(items):
            item = _COMMITTEE_OFFICER_PREFIX_RE.sub("", _list_item(items, hit.start(), hit.end()))
            if item.lower() != hit.group(0).lower():
                starts.add(match.start(1) + hit.start())
    return starts


def _recruited_titles(role: str, text: str) -> list[str]:
    """The titles in `role`, when the text writes every one of them, and
    only as the post a search committee recruits for; else empty."""
    titles = sorted({hit.group(0).lower() for hit in _RECRUITED_TITLE_RE.finditer(role)})
    for title in titles:
        written = {hit.start() for hit in _title_re(title).finditer(text)}
        posts = (_posts_before_committee(text, title) | _posts_after_committee_for(text, title)
                 | _posts_in_committee_list(text, title))
        if not written or written - posts:
            return []
    return titles


def lint_search_committee_role(stage4: dict) -> list[dict]:
    """A P or Q1-Q3 record whose `role` names a title (Chair, Dean, Director,
    Chief ...) that the entry text writes only as the post a search committee
    recruits for (#1573, KYRYIJ-06). INFO: "Chair of Surgery Search
    Committee" can also be read as chairing a committee so named (SCR-1 in
    doctor/PRECISION.md). One finding per entry, naming each such role."""
    findings = []
    for entry in _fields_entries(stage4):
        if entry.code not in SEARCH_COMMITTEE_ROLE_CODES:
            continue
        roles = [role for role in (str(record.get("role") or "").strip()
                                   for record in _split_records(entry.fields))
                 if _recruited_titles(role, entry.text)]
        if not roles:
            continue
        findings.append(_finding(
            "search_committee_role", "INFO",
            f"entry {entry.element_idx} ({entry.code}): role "
            f"{', '.join(repr(role) for role in roles)} -- the post the search committee "
            f"recruits for, not the owner's role on it",
            [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- footer_in_record --------------------------------------------------------
#
# A PDF's running page footer that the converter kept as body text reaches the
# record that straddles the page break as one of its '\t' parts, and stage 4
# can take it as the record's date (#1584, RLADNC-01: a "November 2020" footer,
# cut from its page number at a two-column gutter, dated five talks 2020).
# #1630 fixed the converter; this lint is the check that it stays fixed. A
# footer is told from a real date by repetition: the same bare month-year as a
# whole part of many entries. A bare page number is read as furniture only
# beside such a part, since alone it cannot be told from a count.

#: A bare month-year part shared by at least this many entries is a footer.
#: Over the 126 local stage-4 artifacts (the 66-CV farm and the 2026-09-11
#: and 2026-09-17 batches) no such part is shared by more than 3 entries;
#: RLADNC's footer was on 6.
FOOTER_MIN_ENTRIES = 5
_FOOTER_MONTHS = "|".join(sorted(_MONTH_NAME_TO_NUM, key=len, reverse=True))
_FOOTER_MONTH_YEAR_RE = re.compile(
    rf"(?:{_FOOTER_MONTHS})\.?,?\s+((?:19|20)\d{{2}})", re.IGNORECASE)
_FOOTER_PAGE_NUMBER_RE = re.compile(r"(?:page\s+)?\d{1,3}(?:\s+of\s+\d{1,3})?", re.IGNORECASE)
#: Parts a stage-2 entry text is joined by.
_ENTRY_PART_SEPARATOR = "\t"


def _footer_key(part: str) -> str | None:
    """A bare month-year part, normalised for counting; None otherwise."""
    return " ".join(part.lower().split()) if _FOOTER_MONTH_YEAR_RE.fullmatch(part) else None


def _entry_parts(entry: _FieldsEntry) -> list[str]:
    return [part.strip() for part in entry.text.split(_ENTRY_PART_SEPARATOR)]


def _footer_keys(entries: list[_FieldsEntry]) -> frozenset[str]:
    """The bare month-year parts at least `FOOTER_MIN_ENTRIES` entries carry."""
    carriers: dict[str, set[object]] = {}
    for entry in entries:
        for part in _entry_parts(entry):
            key = _footer_key(part)
            if key:
                carriers.setdefault(key, set()).add(entry.element_idx)
    return frozenset(key for key, idxs in carriers.items() if len(idxs) >= FOOTER_MIN_ENTRIES)


def _footer_parts(parts: list[str], keys: frozenset[str]) -> list[int]:
    """Indices of the footer parts, and of a bare page number beside one."""
    footer = {i for i, part in enumerate(parts) if _footer_key(part) in keys}
    pages = {j for i in footer for j in (i - 1, i + 1)
             if 0 <= j < len(parts) and j not in footer
             and _FOOTER_PAGE_NUMBER_RE.fullmatch(parts[j])}
    return sorted(footer | pages)


def _dated_from_footer(entry: _FieldsEntry, parts: list[str], footer: list[int]) -> bool:
    """Whether a date field holds a footer's year that the rest of the entry
    text does not state: stage 4 dated the record from the footer."""
    footer_years = {year for i in footer for year in _FOOTER_MONTH_YEAR_RE.findall(parts[i])}
    rest = " ".join(part for i, part in enumerate(parts) if i not in footer)
    years = footer_years - set(_FOUR_DIGIT_YEAR_RE.findall(rest))
    return any(year in _FOUR_DIGIT_YEAR_RE.findall(leaf)
               for key, value in entry.fields.items() if _is_date_key(key)
               for leaf in _leaf_strings(value) for year in years)


def lint_footer_in_record(stage4: dict) -> list[dict]:
    """A stage-4 entry carrying a running page footer as a '\t' part: a bare
    month-year that at least `FOOTER_MIN_ENTRIES` entries carry, with a bare
    page number beside it (#1584). WARN when a date field holds the footer's
    year and the rest of the text does not (the record is misdated), else
    INFO. One finding per entry."""
    entries = _fields_entries(stage4)
    keys = _footer_keys(entries)
    if not keys:
        return []
    findings = []
    for entry in entries:
        parts = _entry_parts(entry)
        footer = _footer_parts(parts, keys)
        if not footer:
            continue
        dated = _dated_from_footer(entry, parts, footer)
        outcome = ("a date field holds its year, which the rest of the entry does not state"
                   if dated else "no date field is taken from it")
        findings.append(_finding(
            "footer_in_record", "WARN" if dated else "INFO",
            f"entry {entry.element_idx} ({entry.code}): carries a running page footer "
            f"that {FOOTER_MIN_ENTRIES} or more entries share; {outcome}",
            [" | ".join(parts[i] for i in footer)[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- cross_entry_value ---------------------------------------------------------
#
# Stage 4 sends each batch's entries of one taxonomy code to the model in one
# call, and the reply can give one entry another entry's values (#1575: UVZNIC
# 592, an active R01, came back with entry 603's dates, amount, effort and
# role; 559 held 573's mentee as a second record). Since #1609 stage 4 removes
# a borrowed date, amount, percent or grant number itself
# (`stage4/grounding.py`); this lint asks the same question of a stored run,
# with the same token checks, and adds the two kinds stage 4 leaves alone: the
# owner's role on a grant and a person's name. A value is borrowed when its own
# entry's text lacks it and another entry of the same call states it.
# Report-only.

# ponytail: fixed field lists, as grounding's are (the schemas carry no field
# types). A new person or role field is unjudged until it is named here; the
# lint then only misses a borrowed value, never reports one.
#: Fields holding a person's name. Authors and editors are not judged: a
#: publication call repeats the same co-authors from entry to entry.
CROSS_ENTRY_PERSON_FIELDS = frozenset({
    "advisor", "co_investigators", "investigator", "investigators", "mentee_name",
    "mentor", "mentor_name", "pi_name", "trainee_name",
})
#: Fields holding the owner's role on a grant (UVZNIC 592: "PI" for "MPI").
#: `role` is not judged: a committee "Member" is a role word the model
#: supplies for an entry that names none, and its neighbours state it.
CROSS_ENTRY_ROLE_FIELDS = frozenset({"pi_role"})
#: The shortest name word judged, and only in Title case, so initials and
#: degrees ("MD", "PhD", "MSW") never are.
CROSS_ENTRY_NAME_WORD_MIN_CHARS = 4

#: The most words of a role judged as one: "Principal Investigator", "Co -
#: PI", "Site Principal Investigator".
CROSS_ENTRY_ROLE_MAX_WORDS = 4

_ROLE_WORD_RE = re.compile(r"[^\W_]+")


class _Borrowed(NamedTuple):
    """One value of an entry that another entry of its call states."""
    field: str
    value: str
    source_idx: object


def _entry_key(raw: Mapping) -> tuple[str, str, str]:
    return (str(raw.get("element_idx_start")), str(raw.get("element_idx_end")),
            str(raw.get("text") or ""))


def _extraction_order(stage4: dict, stage3b: dict | None) -> list[_FieldsEntry]:
    """Stage 4's extracted entries in the order its batches cut them: stage
    3b's order, less what stage 4 did not batch (fragments and duplicates,
    which it never received, entries too short to extract, and the
    header/footer contact entry). Stage 4's own order sorts a table's string
    index last, so it is the fallback only, used without stage 3b or when
    stage 3b does not hold every extracted entry."""
    extracted = {
        _entry_key(raw): entry
        for raw, entry in zip(stage4.get("entries", []), _fields_entries(stage4), strict=True)
        if not raw.get("extraction_skipped")
        and raw.get(OWNER_CONTACT_SOURCE_KEY) != OWNER_CONTACT_SOURCE_HEADER_FOOTER}
    if stage3b is None:
        return list(extracted.values())
    ordered = [extracted[key] for key in dict.fromkeys(map(_entry_key, stage3b.get("entries", [])))
               if key in extracted]
    return ordered if len(ordered) == len(extracted) else list(extracted.values())


def _call_groups(stage4: dict, stage3b: dict | None) -> list[list[_FieldsEntry]]:
    """The entries stage 4 extracted in one call, two or more: each batch of
    `STAGE4_BATCH_SIZE`, split by taxonomy code (`extract_fields_batch`)."""
    groups = []
    for batch in make_batches(_extraction_order(stage4, stage3b), STAGE4_BATCH_SIZE):
        by_code: dict[str, list[_FieldsEntry]] = {}
        for entry in batch:
            by_code.setdefault(entry.code, []).append(entry)
        groups.extend(group for group in by_code.values() if len(group) > 1)
    return groups


def _role_words(text: str) -> list[str]:
    return _ROLE_WORD_RE.findall(text.upper())


def _role_forms(text: str) -> frozenset[str]:
    """Every way `text` can state a role of up to CROSS_ENTRY_ROLE_MAX_WORDS
    words: the words run together, so "Co - PI", "Co-PI" and "P.I." read as
    "COPI" and "PI", and their initials, so "Principal Investigator" states
    "PI". A word is whole: "MPI" does not state "PI" (UVZNIC 592)."""
    words = _role_words(text)
    forms = set()
    for start in range(len(words)):
        for run in (words[start:start + n] for n in range(1, CROSS_ENTRY_ROLE_MAX_WORDS + 1)):
            forms.add("".join(run))
            if len(run) > 1:
                forms.add("".join(word[0] for word in run))
    return frozenset(forms)


def _states_role(forms: frozenset[str], role: str, *, generous: bool) -> bool:
    """Whether a text with role `forms` states `role` or its plural
    ("Investigators - <name>, <name>" states "Investigator"). Read
    `generous`ly, as an entry's own text is, initials count both ways:
    "Principal Investigator" states "PI", and "PI" states "Principal
    Investigator". Another entry's text is read strictly, as grounding
    reads it: a role's initials are too short to be that entry's by chance
    ("Co-Investigator" is "CI")."""
    words = _role_words(role)
    joined = "".join(words)
    if joined in forms or f"{joined}S" in forms:
        return True
    return generous and len(words) > 1 and "".join(word[0] for word in words) in forms


def _person_words(text: str) -> frozenset[str]:
    return frozenset(_NAME_WORD_RE.findall(norm(text)))


def _judged_person_words(value: str, owner_words: frozenset[str]) -> list[str]:
    """The Title-case words of a name value, long enough to judge
    (CROSS_ENTRY_NAME_WORD_MIN_CHARS), that are not the owner's."""
    return [norm(word) for word in _NAME_WORD_RE.findall(value)
            if len(word) >= CROSS_ENTRY_NAME_WORD_MIN_CHARS and word.istitle()
            and norm(word) not in owner_words]


def _states_a_year(entry: _FieldsEntry, own: TextFacts) -> bool:
    """Whether the entry's text states any year: four digits, or two after a
    slash, an apostrophe or "FY" ("04/21/17", "'96"). One that states none
    ("April 29", "June 25-27,") is given a year from its context, not
    another entry's; year_not_in_source reports that."""
    return bool(own.years) or _TWO_DIGIT_YEAR_TOKEN_RE.search(entry.text) is not None


def _borrowed_source(field: str, value: str, entry: _FieldsEntry,
                     others: list[_FieldsEntry], facts: list[TextFacts],
                     owner_words: frozenset[str]) -> _FieldsEntry | None:
    """The other entry of the call (`others`, `facts[1:]`) that states a part
    of `value` that `entry` (`facts[0]`) does not, or None. A person is
    borrowed only when the entry's text names none of the value's judged
    words and the other entry's names all of them: "P.I. (Fouad, M)" given
    "Mona Fouad" is the entry's own person written out. A year the
    entry's group states (#1435) is its own. A year is judged only on an
    entry that states one (`_states_a_year`), and a role only on an entry
    that labels one (`_ANY_ROLE_WORD_RE`): a grant that names no role is
    given one by the model, not by another entry ("Horodyski MB. <title>")."""
    if field in CROSS_ENTRY_ROLE_FIELDS:
        if (not _role_words(value) or _ANY_ROLE_WORD_RE.search(norm(entry.text)) is None
                or _states_role(_role_forms(entry.text), value, generous=True)):
            return None
        return next((other for other in others
                     if _states_role(_role_forms(other.text), value, generous=False)), None)
    if field in CROSS_ENTRY_PERSON_FIELDS:
        judged = _judged_person_words(value, owner_words)
        if not judged or set(judged) & _person_words(entry.text):
            return None
        return next((other for other in others if set(judged) <= _person_words(other.text)), None)
    missing, _ = tokens_not_in_own_text(field, value, facts[0])
    for token in missing:
        if field in YEAR_FIELDS and (token == entry.group_year
                                     or not _states_a_year(entry, facts[0])):
            continue
        holder = entry_holding_token(field, token, facts[1:])
        if holder is not None:
            return others[holder]
    return None


def _entry_records(fields: Mapping) -> list[Mapping]:
    """The entry's scalar fields, then each of its `stage4_records`."""
    records = fields.get(STAGE4_RECORDS_KEY)
    if not isinstance(records, list):
        return [fields]
    return [fields, *(record for record in records if isinstance(record, Mapping))]


def _borrowed_values(entry: _FieldsEntry, others: list[_FieldsEntry],
                     owner_words: frozenset[str]) -> list[_Borrowed]:
    """Each value of `entry`'s records, its scalar fields and each of its
    `stage4_records`, that another entry of the call states and it does not.
    A list value is read as its text ("['Laura Sample']")."""
    facts = [text_facts(item.text) for item in (entry, *others)]
    found: dict[tuple[str, str], _Borrowed] = {}
    for record in _entry_records(entry.fields):
        for field, value in record.items():
            if value is None:
                continue
            text = str(value).strip()
            if not text or (field, text) in found:
                continue
            source = _borrowed_source(field, text, entry, others, facts, owner_words)
            if source is not None:
                found[field, text] = _Borrowed(field, text, source.element_idx)
    return list(found.values())


def _owner_person_words(stage4: dict) -> frozenset[str]:
    owner = stage4.get("cv_owner")
    name = owner.get("full_name") if isinstance(owner, Mapping) else None
    return _person_words(name) if isinstance(name, str) else frozenset()


def lint_cross_entry_value(stage4: dict, stage3b: dict | None = None) -> list[dict]:
    """A stage-4 value -- a date's year, an amount, an effort, a grant
    number, the owner's grant role or a person's name -- that its own entry's
    text lacks and another entry of the same stage-4 call states (#1575).
    INFO, one finding per entry, naming each value and the entry it is from:
    54% hand-checked precision (CEV-1, after #1840) is over the 50% a WARN
    needs, but in-sample.
    Stage 3b, when present, gives the order stage 4 cut its batches in."""
    owner_words = _owner_person_words(stage4)
    findings = []
    for group in _call_groups(stage4, stage3b):
        for entry in group:
            others = [other for other in group if other is not entry]
            borrowed = _borrowed_values(entry, others, owner_words)
            if not borrowed:
                continue
            named = "; ".join(f"{item.field}={item.value!r} (in {item.source_idx}'s text)"
                              for item in borrowed)
            findings.append(_finding(
                "cross_entry_value", "INFO",
                f"entry {entry.element_idx} ({entry.code}): {named} -- its own text does not "
                f"state it; another entry stage 4 extracted in the same call does",
                [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings


# --- journal_name_joined -------------------------------------------------------
#
# A Q4C/Q4D record renders one row per `journal_name`, so a name that holds
# two journals, or a journal and the owner's role on it, prints as one
# journal. #1808 splits a name joined from separate tab cells inside stage 4;
# what it cannot split still reaches the render: two journals whose column
# separator was lost at ingest (#1414: IEUPKK/KUUKNJ 168-191, "A, B" in one
# row), a comma list written in one source cell (RINASX 438, fifteen reviewed
# journals in one row), and a role or section stage 4 left in the name
# ("Journal of Clinical Pharmacology, Editorial Board"). Report-only.

#: Words that name the owner's part on a journal, or a part of the journal,
#: not a journal: "Editorial Board", "Associate Editor", "Board of Reviewing
#: Editors", "(Elite Reviewer)", "Ad hoc", "Consultant Panel", "(... section)".
#: Searched for, unlike stage 4's whole-cell `_ROLE_CELL_PATTERN`; a bare
#: "Board" or "Review" is left out, since journal titles carry both
#: ("American Board of ...", "Obesity Reviews"), and so is "Section" followed
#: by a capital letter or a numeral, which is part of the title ("Acta
#: Crystallographica Section E", "... Section IV").
_JOURNAL_NAME_ROLE_RE = re.compile(
    r"\b(?:(?:editorial|advisory|review)(?:\s+review)?\s+board|editors?|reviewers?"
    r"|referees?|ad\s+hoc|section(?!\s+(?-i:[A-Z]|[IVXLC]+)\b|\s+\d+\b)|panel)\b",
    re.IGNORECASE)
#: Separators no single journal title holds: a semicolon, or a run of two or
#: more spaces where a lost column separator left them.
_JOURNAL_LIST_SEPARATOR_RE = re.compile(r"\s*;\s*|\s{2,}")
#: A comma can sit inside one title ("Annals of Otology, Rhinology, and
#: Laryngology"), so a comma joins two journals only between two title-cased
#: runs of at least this many words: a one-word piece ("..., Biology,
#: Physics", "..., USA", "JACC, ...") reads as part of one title.
JOURNAL_RUN_MIN_WORDS = 2
#: After a single title, a last comma piece that opens with "The" continues
#: it ("Child Abuse and Neglect, The International Journal"). After two or
#: more, it is the list's last journal ("..., Chemistry, The Journal of
#: Immunology").
_JOURNAL_TITLE_CONTINUATION_RE = re.compile(r"the\b", re.IGNORECASE)
#: A comma piece that opens with "Official" is a title's subtitle ("Revista
#: ..., Official Journal of the Spanish Society of Psychiatry"), never a
#: second journal.
_JOURNAL_SUBTITLE_RE = re.compile(r"official\b", re.IGNORECASE)
#: A last comma piece naming the publisher is not a second journal
#: ("Advances in Medicine, Hindawi Publishing", "..., Elsevier").
_JOURNAL_PUBLISHER_RE = re.compile(r"\b(?:publishing|publishers?|press|elsevier)\b", re.IGNORECASE)
#: A "X, Y and Z" whose last piece is at most this many words, after one
#: title, is that title's subject list ("Journal of Neurology, Neurosurgery and
#: Psychiatry", "Global Health, Epidemiology & Genomics").
JOURNAL_SUBJECT_LIST_MAX_WORDS = 4
_JOURNAL_SUBJECT_AND_RE = re.compile(r"\s(?:and|&)\s", re.IGNORECASE)


def _title_cased(piece: str) -> bool:
    return piece[:1].isupper()


def _journal_title_run(piece: str) -> bool:
    return _title_cased(piece) and len(piece.split()) >= JOURNAL_RUN_MIN_WORDS


def _comma_joins_journals(name: str) -> bool:
    """Whether a comma in `name` joins two title-cased journal-name runs,
    not the parts of one title that has commas in it."""
    pieces = [piece.strip() for piece in name.split(",")]
    *head, last = [piece for piece in pieces
                   if piece and not _JOURNAL_SUBTITLE_RE.match(piece)] or [""]
    runs_before_last = sum(map(_journal_title_run, head))
    if runs_before_last >= 2:
        return True  # already a list, whatever its last piece is
    if runs_before_last == 0 or not _journal_title_run(last):
        return False
    # One title, then one more title-cased run: a second journal, unless the
    # run goes on with the first title or names its publisher.
    if _JOURNAL_TITLE_CONTINUATION_RE.match(last) or _JOURNAL_PUBLISHER_RE.search(last):
        return False
    return not (_JOURNAL_SUBJECT_AND_RE.search(last)
                and len(last.split()) <= JOURNAL_SUBJECT_LIST_MAX_WORDS)


def journal_name_shapes(name: str) -> list[str]:
    """What makes `name` more than one journal's name, each shape once:
    'tab', 'role word' (the matched words) or 'joined' (two journals)."""
    shapes = []
    if _ENTRY_PART_SEPARATOR in name:
        shapes.append("tab")
    role = _JOURNAL_NAME_ROLE_RE.search(name)
    if role:
        shapes.append(f"role word '{role.group(0)}'")
    # The separators are read on the name as written, since cutting out a
    # parenthetical ("Bio Medical Central (BMC) Psychiatry") leaves two spaces.
    listed = [piece for piece in _JOURNAL_LIST_SEPARATOR_RE.split(name.strip()) if piece.strip()]
    if (sum(map(_title_cased, listed)) >= 2
            or _comma_joins_journals(_PARENTHETICAL_RE.sub(" ", name))):
        shapes.append("joined")
    return shapes


def _journal_names(fields: Mapping[str, object]) -> list[str]:
    """The `journal_name` of the record, or of each `stage4_records` child."""
    return [name for record in _split_records(fields)
            if isinstance(name := record.get(_BARE_NAME_FIELD), str) and name.strip()]


def lint_journal_name_joined(stage4: dict) -> list[dict]:
    """A Q4C/Q4D `journal_name` that holds a tab, a role or section word, or
    two journals joined by a semicolon, a double space or a comma between two
    title-cased runs (#1414). Each renders as one journal row. WARN, one
    finding per entry, naming each offending name and its shapes."""
    findings = []
    for entry in _fields_entries(stage4):
        if entry.code not in JOURNAL_LIST_TAXONOMY_CODES:
            continue
        flagged = [(name, shapes) for name in _journal_names(entry.fields)
                   if (shapes := journal_name_shapes(name))]
        if not flagged:
            continue
        named = "; ".join(f"'{name[:FIELD_EVIDENCE_VALUE_CHARS]}' ({', '.join(shapes)})"
                          for name, shapes in flagged)
        findings.append(_finding(
            "journal_name_joined", "WARN",
            f"entry {entry.element_idx} ({entry.code}): journal_name {named} -- "
            f"renders as one journal row",
            [entry.text[:FIELD_EVIDENCE_VALUE_CHARS]]))
    return findings
