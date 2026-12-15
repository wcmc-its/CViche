"""Lints for what the stage-5 formatters wrote over stage 4's records.

One responsibility: compare a formatter's rewritten line with the stage-4
record it stands for, and report where the line misstates or drops it. Stage
6 renders the formatted line instead of the record, so a misstatement here
reaches the document.

`teaching_postcheck` (EBYSBC E20) re-applies stage 5c's own deterministic
post-check (`stage_5c_teaching_formatter.postcheck_line`, #1349) to every
teaching line that renders, and reads the rejections 5c records in its
artifact. It does not re-implement the post-check: the checks are imported.

`teaching_records_merged` (KYRYIJ-04, #2247) reads what `teaching_postcheck`
cannot: that lint pairs lines with records through 5c's own `entry_records`,
so when 5c sends a multi-record entry as one record, the doctor reads it as
one too. This one counts the entry's distinct stage-4 records itself, and
reports a 5c text with fewer lines than that whose missing records are not in
it at all.

`citation_grounding` (#1570) applies stage 5d's grounding check
(`stage_5d_citation_formatter.ungrounded_reason`) to every citation 5d
wrote: an author, an initial or an ordinal the entry's source line lacks.
"""
import re
from collections.abc import Mapping
from typing import Any

from unified_pipeline.stage4.schemas import STAGE4_RECORDS_KEY
from unified_pipeline.stage_5c_teaching_formatter import (
    _ENTRY_ID_TAG,
    _ROLE_EVIDENCE,
    _YEAR,
    FIELDS_SOURCE,
    REJECTED_RENDERS_KEY,
    TEACHING_CODES,
    _normalized,
    _phrase,
    _record_dates,
    _strings,
    _years_shown,
    entry_records,
    postcheck_line,
    record_line,
)
from unified_pipeline.stage_5d_citation_formatter import (
    citation_owner,
    ungrounded_reason,
)

from ..shared import _finding

# What stage 5c writes onto an entry it formatted, and the metadata block it
# adds to its artifact (stage 5d copies both forward).
_FORMATTED_TEXT_KEY = "formatted_text"
_FORMATTING_SOURCE_KEY = "formatting_source"
_STAGE_5C_SOURCE = "stage_5c_llm"
_STAGE_5C_META_KEY = "stage_5c"
_REJECTED_KEY = "entries_rejected"
# What stage 5d writes onto a publication it formatted, and where the
# artifact names the CV owner.
_FORMATTED_CITATION_KEY = "formatted_citation"
_STAGE_5D_SOURCE = "stage_5d_llm"
_CV_OWNER_KEY = "cv_owner"

# Post-check reasons are "<shape>" or "<shape>:<detail>".
_REASON_SEPARATOR = ":"
_ROLE_INVENTED = "role_invented"
# The shapes this lint adds to the post-check's own.
SHAPE_RECORD_UNFORMATTED = "record_unformatted"
SHAPE_ID_TAG = "id_tag"
SHAPE_RECORD_REPEATED = "record_repeated"

# A role word with no evidence in the entry is often the right role anyway
# (a talk to residents read as 'Presenter'), so it is reported at INFO.
# record_repeated is INFO because only 7 stored entries show it, under the 10
# hand-checked hits a WARN asks for (TPC-REP in doctor/PRECISION.md). The
# other shapes drop or misplace a fact the record holds, and are WARN.
_INFO_SHAPES = frozenset({_ROLE_INVENTED, SHAPE_RECORD_REPEATED})

# The title-like fields of one teaching record, across the K schemas.
_RECORD_TITLE_KEYS = ("course_title", "program_name", "activity_title", "teaching_role")
# A record of a multi-record entry counts as formatted when at least this
# share of its title words is in the formatted text.
_TITLE_WORDS_SHOWN_MIN = 0.5
# Lines that differ repeat an entry's records when they print at least this many
# of its titles too often. One title alone can be a word the lines share: a
# series name that is also the first record's title, an audience.
_REPEATED_TITLES_MIN = 2
_TITLE_WORD_MIN_CHARS = 4
_TITLE_WORD_RE = re.compile(rf"[^\W\d_]{{{_TITLE_WORD_MIN_CHARS},}}")
_EVIDENCE_CHARS = 120
# teaching_records_merged's severity: INFO, since it fires on none of the
# unitA farm's 454 runs, so it has no farm precision to earn a WARN with
# (TRM-1 in doctor/PRECISION.md).
_TEACHING_RECORDS_MERGED_SEVERITY = "INFO"


def _top_level_lines(text: str) -> list[str]:
    """The formatted text's record lines: 5c joins one line per record, and a
    line's own sub-bullets are indented under it."""
    return [line for line in text.split("\n") if line.strip() and not line[0].isspace()]


def _unformatted_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """The entry's fields as 5c's post-check saw them, before 5c added its
    own text: otherwise every year of the line is 'in the record'."""
    return {k: v for k, v in fields.items()
            if k not in (_FORMATTED_TEXT_KEY, _FORMATTING_SOURCE_KEY)}


def _record_missing(text: str, record: Mapping[str, Any], entry_text: str) -> bool:
    """Whether one record of a multi-record entry is absent from the
    formatted text: a year its dates hold (and the source states) is not
    shown, or fewer than half of its title words are."""
    shown = _years_shown(text)
    for date in _record_dates(record):
        if any(year in entry_text and year not in shown for year in _YEAR.findall(date)):
            return True
    title = " ".join(str(record.get(key) or "") for key in _RECORD_TITLE_KEYS)
    words = set(_TITLE_WORD_RE.findall(_normalized(title)))
    if not words:
        return False
    present = sum(1 for word in words if word in text)
    return present / len(words) < _TITLE_WORDS_SHOWN_MIN


def _padded_words(text: str) -> str:
    """`text` as its words (`_phrase`) between spaces, so that one such
    string is in another only as whole words in order."""
    return f" {' '.join(_phrase(text))} "


def _titles_repeated(lines: list[str], records: list[Mapping[str, Any]]) -> int:
    """How many of the records' titles stand in more of `lines` than there
    are records that hold them."""
    held = [[_padded_words(value) for value in _strings(record)] for record in records]
    titles = {_padded_words(record[key]) for record in records for key in _RECORD_TITLE_KEYS
              if isinstance(record.get(key), str) and _phrase(record[key])}
    return sum(1 for title in titles
               if sum(title in line for line in lines)
               > sum(any(title in value for value in values) for values in held))


def _repeat_detail(lines: list[str], records: list[Mapping[str, Any]]) -> str | None:
    """How a multi-record entry's `lines` print one record twice, or None:
    the same line again (the whole topic list under each id, VXTRLC 87), or
    one line that holds the titles other records have lines of their own for
    (HHXCUI 87). The post-check passes each such line, since it reads one
    line against one record and the line does show it."""
    shown = [_padded_words(line) for line in lines]
    if copies := len(shown) - len(set(shown)):
        return f"{copies} identical line(s)"
    titles = _titles_repeated(shown, records)
    return f"{titles} titles on two lines" if titles >= _REPEATED_TITLES_MIN else None


def _role_in_headings(reason: str, entry: Mapping[str, Any]) -> bool:
    """Whether a role the post-check calls invented is named by the entry's
    section headings ('Courses Attended' for an 'Attendee' line). The
    post-check reads the entry's text and fields only."""
    role = reason.partition(_REASON_SEPARATOR)[2]
    headings = _normalized(" ".join(str(h) for h in entry.get("hierarchy") or []))
    return bool(role in _ROLE_EVIDENCE and re.search(_ROLE_EVIDENCE[role], headings))


def _formatted_line_reasons(entry: Mapping[str, Any]) -> list[str]:
    """Why the rendered 5c text of one teaching entry misstates its stage-4
    records: the post-check's own reasons per record line, plus a record the
    text leaves out, records it repeats and an id tag left in it."""
    fields = entry.get("extracted_fields") or {}
    formatted = str(fields.get(_FORMATTED_TEXT_KEY) or "")
    entry_text = str(entry.get("text") or "")
    records = entry_records({**entry, "extracted_fields": _unformatted_fields(fields)})
    reasons = []
    if _ENTRY_ID_TAG.search(formatted):
        reasons.append(SHAPE_ID_TAG)
    lines = _top_level_lines(formatted)
    if len(records) == 1:
        pairs = [(formatted, records[0])]
    elif len(lines) == len(records):
        pairs = list(zip(lines, records))
    else:
        pairs = []
        normalized = _normalized(formatted)
        missing = [i for i, record in enumerate(records)
                   if _record_missing(normalized, record, entry_text)]
        if missing:
            reasons.append(f"{SHAPE_RECORD_UNFORMATTED}{_REASON_SEPARATOR}"
                           f"{len(missing)} of {len(records)}")
    if len(records) > 1 and (repeat := _repeat_detail(lines, records)):
        reasons.append(f"{SHAPE_RECORD_REPEATED}{_REASON_SEPARATOR}{repeat}")
    for line, record in pairs:
        reason = postcheck_line(line, record, entry_text)
        if reason and not (reason.startswith(_ROLE_INVENTED) and _role_in_headings(reason, entry)):
            reasons.append(reason)
    return reasons


# Where a rejected entry renders, by its `entries_rejected` item's
# `renders`. An item from before #1345 has no `renders`: unformatted.
_RENDERS_FROM_FIELDS = "renders from its stage-4 fields instead"
_RENDERS_UNFORMATTED = ("renders unformatted, from its stage-4 course fields or else "
                        "its source text")


def _rejection_findings(stage_5d: Mapping[str, Any]) -> list[dict]:
    """INFO per line stage 5c's post-check rejected: the entry renders from
    the line 5c wrote from its stage-4 fields (`fields_text`), or else
    unformatted, from its stage-4 course fields or its source text (stage 6
    `_teaching_entry_lines`)."""
    meta = stage_5d.get(_STAGE_5C_META_KEY)
    rejected = (meta.get(_REJECTED_KEY) or []) if isinstance(meta, Mapping) else []
    return [_finding(
        "teaching_postcheck", "INFO",
        f"entry {item.get('element_idx_start')} ({item.get('taxonomy_code')}): "
        f"stage 5c rejected its formatted line ({item.get('reason')}); the entry "
        + (_RENDERS_FROM_FIELDS if item.get(REJECTED_RENDERS_KEY) == FIELDS_SOURCE
           else _RENDERS_UNFORMATTED))
        for item in rejected if isinstance(item, Mapping)]


def lint_teaching_postcheck(stage_5d: dict) -> list[dict]:
    """Teaching lines stage 5c wrote that misstate their stage-4 records
    (EBYSBC E20): a date apart from its title, a year dropped or not in the
    source, a role nothing names, an echoed 'Original:' line, a record left
    out of a multi-record entry or printed again on another record's line
    (VXTRLC, HHXCUI), an id tag left in. One finding per entry, INFO when the
    only reasons are a role or a repeat, WARN otherwise. Lines 5c's post-check
    (#1349) already rejected are reported at INFO from its own record."""
    findings = _rejection_findings(stage_5d)
    for entry in stage_5d.get("entries") or []:
        fields = entry.get("extracted_fields") or {}
        if (entry.get("taxonomy_code") not in TEACHING_CODES
                or fields.get(_FORMATTING_SOURCE_KEY) != _STAGE_5C_SOURCE
                or not fields.get(_FORMATTED_TEXT_KEY)):
            continue
        reasons = _formatted_line_reasons(entry)
        if not reasons:
            continue
        shapes = {reason.partition(_REASON_SEPARATOR)[0] for reason in reasons}
        findings.append(_finding(
            "teaching_postcheck", "INFO" if shapes <= _INFO_SHAPES else "WARN",
            f"entry {entry.get('element_idx_start')} ({entry.get('taxonomy_code')}): "
            f"{', '.join(reasons)} -- the stage 5c line that renders misstates "
            f"its stage-4 record",
            [str(fields[_FORMATTED_TEXT_KEY])[:_EVIDENCE_CHARS]]))
    return findings


def _distinct_records(fields: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The entry's stage-4 records with a line of their own (`record_line`),
    the first of each line: a record that repeats another's line, or has
    none, is not one 5c could have written separately."""
    records = fields.get(STAGE4_RECORDS_KEY)
    if not isinstance(records, list):
        return []
    first_by_line: dict[str, Mapping[str, Any]] = {}
    for record in records:
        if isinstance(record, Mapping) and (line := record_line(record)):
            first_by_line.setdefault(line, record)
    return list(first_by_line.values())


def _varying_values(records: list[Mapping[str, Any]]) -> list[list[str]]:
    """Per record, its strings under the keys whose values differ between
    the records: what tells that record apart from the others."""
    keys = {key for record in records for key in record}
    varying = [key for key in sorted(keys)
               if len({repr(record.get(key)) for record in records}) > 1]
    return [[text for key in varying for text in _strings(record.get(key))]
            for record in records]


def _values_absent(text: str, values: list[str], entry_text: str) -> bool:
    """Whether `values`, one record's own values, are missing from the
    normalized formatted `text`: a year among them the source states is not
    shown, or fewer than half of their words are in it."""
    shown = _years_shown(text)
    joined = " ".join(values)
    if any(year in entry_text and year not in shown for year in _YEAR.findall(joined)):
        return True
    words = set(_TITLE_WORD_RE.findall(_normalized(joined)))
    if not words:
        return False
    present = sum(1 for word in words if word in text)
    return present / len(words) < _TITLE_WORDS_SHOWN_MIN


def _merged_records(entry: Mapping[str, Any]) -> tuple[int, int, int] | None:
    """`(records absent, distinct records, text lines)` for a teaching entry
    whose 5c text has fewer top-level lines than it has distinct stage-4
    records and leaves out the values of one or more of them; else None. An
    entry `teaching_postcheck` already reports a record of is left to it."""
    fields = entry.get("extracted_fields") or {}
    formatted = str(fields.get(_FORMATTED_TEXT_KEY) or "")
    records = _distinct_records(fields)
    lines = _top_level_lines(formatted)
    if len(lines) >= len(records):
        return None
    if any(reason.startswith(SHAPE_RECORD_UNFORMATTED) for reason in _formatted_line_reasons(entry)):
        return None
    normalized = _normalized(formatted)
    entry_text = str(entry.get("text") or "")
    absent = sum(1 for values in _varying_values(records)
                 if _values_absent(normalized, values, entry_text))
    return (absent, len(records), len(lines)) if absent else None


def lint_teaching_records_merged(stage_5d: dict) -> list[dict]:
    """Teaching entries whose stage-5c text stands for fewer records than
    stage 4 kept (KYRYIJ-04, #2247: four talks at three meetings, two lines
    alike, rendered as one line naming one meeting). 5c sends such an entry
    as one record when `entry_records` collapses it, so `teaching_postcheck`
    pairs the one line with the merged fields and finds nothing wrong. Here
    the records are counted from stage 4 directly, one per distinct line,
    and a record is missing when the values that set it apart from the
    others (its venue, its date) are not in the text. One INFO finding per
    entry, naming the counts."""
    findings = []
    for entry in stage_5d.get("entries") or []:
        fields = entry.get("extracted_fields") or {}
        if (entry.get("taxonomy_code") not in TEACHING_CODES
                or fields.get(_FORMATTING_SOURCE_KEY) != _STAGE_5C_SOURCE
                or not fields.get(_FORMATTED_TEXT_KEY)):
            continue
        merged = _merged_records(entry)
        if merged is None:
            continue
        absent, records, lines = merged
        findings.append(_finding(
            "teaching_records_merged", _TEACHING_RECORDS_MERGED_SEVERITY,
            f"entry {entry.get('element_idx_start')} ({entry.get('taxonomy_code')}): "
            f"the stage 5c text has {lines} line(s) for {records} distinct stage-4 "
            f"records, and {absent} of them are not in it -- those records are "
            f"not in the document",
            [str(fields[_FORMATTED_TEXT_KEY])[:_EVIDENCE_CHARS]]))
    return findings


def lint_citation_grounding(stage_5d: dict) -> list[dict]:
    """Stage-5d citations that name an author, an initial or an ordinal the
    entry's source line lacks (#1570, YUYVIG FLBFRK 25, SIJYJZ 732, QQGKXR
    481 and 483): an initial given to an author the source gives none, a
    bare initials token joined to the next surname, an author the line
    does not name, a CV list number "10." printed as "10th Annual Meeting".
    One INFO finding per citation, naming the first author or ordinal that
    fails. INFO, not WARN: about half the hits are such an invention; the
    rest are mostly 5d spelling out a name the source misspells or garbles,
    or an entry whose source line is a fragment of a split citation
    (`doctor/PRECISION.md`, YUY-CG). So the run page never shows it and the
    score never counts it: the review copy comments the citation as a
    possibility to check (`review_comments`, REVIEW_COPY_ONLY_LINTS)."""
    owner = citation_owner(stage_5d.get(_CV_OWNER_KEY))
    findings = []
    for entry in stage_5d.get("entries") or []:
        fields = entry.get("extracted_fields") or {}
        citation = fields.get(_FORMATTED_CITATION_KEY)
        if fields.get(_FORMATTING_SOURCE_KEY) != _STAGE_5D_SOURCE or not isinstance(citation, str):
            continue
        reason = ungrounded_reason(citation, str(entry.get("text") or ""), owner)
        if reason:
            findings.append(_finding(
                "citation_grounding", "INFO",
                f"entry {entry.get('element_idx_start')} ({entry.get('taxonomy_code')}): "
                f"{reason} -- the stage 5d citation names text its source line lacks",
                [citation[:_EVIDENCE_CHARS]]))
    return findings
