"""Lints for defects visible in the rendered WCM document (#493).

One responsibility: read the stage 6 output and report what went wrong on the
page -- content that never made it, template scaffolding that did, table rows
that lost their shape, passages emitted twice. Every lint here reads the
rendered blocks; none of them inspects an upstream stage in isolation.

These seven were the largest group in run_doctor.py, and the twenty-eight
constants, regexes and helpers below them are used by nothing else in the
module, so they move together and stop being module-global.

Bodies are unmodified. `run_doctor` re-exports every name it exported before.
"""
import copy
import difflib
import functools
import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

from unified_pipeline.core.credential_lines import (
    BOARD_CODE,
    LICENCE_CODE,
    OTHER_EDUCATION_CODE,
    misfiled_credential_home,
    names_identifier,
    names_licence,
)
from unified_pipeline.core.docx_structure_extractor import _is_date_only_text
from unified_pipeline.core.template_boilerplate import (
    is_foreign_template_instruction,
    is_source_boilerplate,
    is_template_instruction,
)
from unified_pipeline.core.text_norm import (
    SUBSTANTIVE_LINE_CHARS,
    is_prose,
    looks_like_record,
    norm,
    tab_record_segments,
)
from unified_pipeline.stage4.schemas import STAGE4_RECORDS_KEY
from unified_pipeline.stage6.fan_out import REJECTED_LIST_CHECK
from unified_pipeline.stage6.fan_out import _is_date_key as _fan_out_date_key
from unified_pipeline.stage6.formatting import CVICHE_BOX_PREFIX
from unified_pipeline.stage6.institution_headings import (
    FILL_FIELD_BY_CODE,
    consumed_headings,
    heading_fills,
)
from unified_pipeline.stage6.parsing import (
    _is_shattered,
    _mid_sentence_joins,
    _refold_shattered,
)
from unified_pipeline.stage6.pii_pass import run_pii_pass
from unified_pipeline.stage6.render_check import (
    _record_tokens,
    _whole_record_rendered,
    distinguishing_values,
    piece_rendered,
    record_chunks,
    segment_already_rendered,
    segment_held_by_fields,
    values_contradict,
)
from unified_pipeline.stage6.sections.appendix import (
    _TRUNCATION_MARKER,
    other_entry_line_tokens,
    recovery_candidates,
    t_line_is_scaffolding,
)
from unified_pipeline.stage6.sections.bibliography import SOURCE_HEADING_NOTE_RE
from unified_pipeline.stage6.sections.board_certification import (
    _is_certification_header_line,
)
from unified_pipeline.stage6.sections.honors import _ORG_ROLE_WORDS
from unified_pipeline.stage6.sections.licensure import (
    _LICENSURE_HEADER_CELLS,
    _license_record,
    _normalize_licensure_entry,
    _resolve_licensure,
    credential_listed_as_licence,
)
from unified_pipeline.stage6.sections.positions import is_visiting_title
from unified_pipeline.stage6.supplementary import PRESENTATION_TITLE_FIELDS
from unified_pipeline.stage_6_word_template import (
    RENDER_ROUTED_CODES,
    TAXONOMY_TO_SECTION,
)

from ..shared import (
    _NAME_WORD_RE,
    RENDER_TOKEN_MIN_COUNT,
    RENDER_TOKEN_OVERLAP,
    TABLE_ROW_JOINER,
    SubpointText,
    _fields_entries,
    _FieldsEntry,
    _finding,
    _haystacks,
    _long_word_tokens,
    _magnitude_severity,
    _output_section_header,
    _owner_surname_words,
    _template_haystack,
    normalise_hyphens,
    offered_as_subpoint,
)
from .classification import is_non_record_text
from .extraction import MENTEE_NAME_FIELD, _leaf_strings

# Lint 7: a source section with at least this many substantive lines whose
# output section is empty did not just "have nothing to say".
DEAD_SECTION_MIN_LINES = 3


# Lint 8: an entry is a fused multi-record candidate at this many record-like
# lines. looks_like_record only sees pipe/tab rows; employment/appointment
# records are date-range-prefixed comma lines ("Jun 2020-Jun 2025, Assistant
# Professor"), caught by `_is_date_record_line` when the line carries a
# payload beyond the bare date range. A bare date line (`_is_bare_date_line`)
# counts toward this floor too -- it is a split-off date column, so the entry
# fuses several records -- but is not itself a record to verify (#446 review
# T1.6 / #746: on the farm those lines used to be counted AND reported as
# records, so a Bostwick committee entry read '1 of 3 records absent' when
# two of the three were '2006-2010, 2012, 2013' and '2004 –2020 2004-2010').
UNRENDERED_MIN_RECORD_LINES = 2


RECORD_DATE_LINE_MIN_CHARS = 20


_RECORD_DATE_PREFIX_RE = re.compile(r"^(?:[A-Za-z]{3,9}\.? )?\d{4}\s*[-–—]")


# What may follow the leading date's dash on a RECORD line (#446 review
# T1.6 / #746): the end of the range -- a 1-4 digit year, because stage 2
# glues the payload onto a two-digit end year ('2008-15Associate
# Professor', '1996-8<TAB>Research Fellowship') -- or an open-ended word,
# a field separator, or a capitalised payload word (a role, a title, a
# name). Running prose that merely opens with a date continues in
# lowercase ('2020 - the year our program expanded ...'), which is what a
# length-only rule admits. Measured over the 66-CV farm's stage-4 text
# (#725 review r3923589271 pt 6, re-measured 2026-09-05): the length-only
# rule admits 226 date-prefixed lines; this one keeps 203 and drops
# exactly the 23 that carry no worded payload at all -- every one a bare
# date list ('February 2018 – Present', '2004 –2020 2004-2010').
# ponytail: a prose sentence whose first word after the dash is
# capitalised still passes -- no corpus instance yet, and the opposite
# failure (a real record no longer counted, so never re-verified) is the
# worse one; revisit with a corpus instance.
_RECORD_DATE_CONTINUATION_RE = re.compile(
    r"^(?:[A-Za-z]{3,9}\.? )?\d{4}\s*[-–—]\s*"
    r"(?:\d{1,4}|(?i:present|current|ongoing|now|to date|date)(?![a-z])"
    r"|[\t,:;|]|[A-Z])")


# The leading date or date range of a record line, stripped before asking
# whether a worded payload follows it.
_RECORD_DATE_RANGE_RE = re.compile(
    r"^(?:[A-Za-z]{3,9}\.? )?\d{4}\s*[-–—]\s*"
    r"(?:(?:[A-Za-z]{3,9}\.? )?\d{1,4}"
    r"|(?i:present|current|ongoing|now|to date|date)(?![a-z]))?")


_RECORD_PAYLOAD_RE = re.compile(r"[A-Za-z]{2,}")


def _date_payload(line: str) -> str | None:
    """What follows the leading date range of a date-prefixed line of at
    least RECORD_DATE_LINE_MIN_CHARS, or None when the line is not
    date-prefixed at all."""
    if len(line) < RECORD_DATE_LINE_MIN_CHARS:
        return None
    if not _RECORD_DATE_PREFIX_RE.match(line):
        return None
    date_range = _RECORD_DATE_RANGE_RE.match(line)
    return line[date_range.end():] if date_range else line


def _is_date_record_line(line: str) -> bool:
    """A date-prefixed line that is a record rather than prose or a bare
    date range: continuing past the dash the way a record does
    (`_RECORD_DATE_CONTINUATION_RE`) and carrying a worded payload beyond
    the date range itself."""
    payload = _date_payload(line)
    if payload is None or not _RECORD_DATE_CONTINUATION_RE.match(line):
        return False
    return bool(_RECORD_PAYLOAD_RE.search(payload))


def _is_bare_date_line(line: str) -> bool:
    """A date-prefixed line that is dates and nothing else ('2006-2010,
    2012, 2013', 'February 2018 – Present'): a record's date column that
    stage 2 split from its payload. Evidence that the entry fuses several
    records -- so it counts toward the lint-8 floor -- but never a record
    that can be verified against the output on its own."""
    payload = _date_payload(line)
    return payload is not None and not _RECORD_PAYLOAD_RE.search(payload)


# ---------------------------------------------------------------------------
# Magnitude thresholds: WARN means "unusual", not "present" (#438).
#
# Three lints used to emit a flat WARN whenever they fired at all. Because they
# also fire on most runs, 77% of the corpus landed on the identical WARN verdict
# and the verdict carried no information -- an unchanged verdict was never
# evidence of no regression, because it was never going to change.
#
# The rule is one sentence: a lint WARNs when this run sits in the corpus's
# worst quartile for it, and is INFO when the run is typical. The numbers below
# are the measured p75 of each magnitude over the 73 scored runs of the
# 2026-07-25 batch (sha 9aec6a6), which moves the largest verdict bucket from
# 77% to 58%:
#
#   magnitude                                   n    p50   p75   p90   max
#   table_shape malformed-row ratio            41   0.18  0.27  0.40  0.60  (retired, see below)
#   table_shape defects per table              41      2     4     7     10  (retired, see below)
#   missed_headers per run                     21      2     6     9     13
#   classified_unrendered entries lost/run     21      1     2     3      4
#
# Reproduce: join ~/worktrees/batch-slices/slice{2,3,4}/_batch_runs/scores.tsv
# with run_doctor re-run over the batch worktree outputs.
#
# These are static constants measured once, so they go stale as the pipeline
# improves -- #440 replaces them with a live corpus baseline. Until then, a
# threshold that drifts is still strictly better than no threshold: today every
# one of these fires WARN at magnitude 1.
#
# table_shape's own two thresholds (TABLE_SHAPE_WARN_ROW_RATIO,
# TABLE_SHAPE_WARN_DEFECTS) were retired by #816: it fired on 24 of 40 runs in
# the 2026-09-11 batch, the same "constant condition carries no information"
# shape #438 named -- the malformed-row count is now the doctor's `metrics`
# block (honors_malformed_rows/honors_rows) and the finding stays INFO always.
# missed_headers and classified_unrendered are unaffected; they still WARN on
# the corpus's worst quartile.


# '• [M2A] ...' style taxonomy-code leak (the pre-#214 appendix format).
# The shape alone also matches the source CV's own text ("[H2O]", "[CO2]",
# "[AI]"), so a hit only counts when the token is a real taxonomy code (#888).
_BRACKET_CODE_RE = re.compile(r"\[([A-Z]\d?[A-Z]?\d?)\]")

_TAXONOMY_PATH = Path(__file__).resolve().parents[2] / "core" / "taxonomy_v7.json"


def _load_taxonomy_codes() -> frozenset[str]:
    """Every code a leak could carry: the live v7 codes plus the retired
    `invalid_codes` stage 3b must never emit."""
    taxonomy = json.loads(_TAXONOMY_PATH.read_text(encoding="utf-8"))
    codes = {entry["code"] for entry in taxonomy["codes"]}
    codes.update(taxonomy["invalid_codes"]["codes"])
    return frozenset(codes)


_TAXONOMY_CODES = _load_taxonomy_codes()


def _has_taxonomy_code_leak(line: str) -> bool:
    return any(m.group(1) in _TAXONOMY_CODES
               for m in _BRACKET_CODE_RE.finditer(line))


_APPENDIX_HEADER = "T. APPENDIX"


# Appendix entries render as "• text" (bullets) or "1. text" (numbered).
_APPENDIX_ENTRY_RE = re.compile(r"^(•|\d+\.)\s+")


def _is_appendix_noise(text: str) -> bool:
    normed = " ".join(str(text or "").split())
    if not normed:
        return True
    if is_template_instruction(normed) or is_foreign_template_instruction(normed):
        return True
    return is_source_boilerplate(normed)


def _appendix_contents(blocks: list[tuple[str, str]]
                       ) -> tuple[list[str], int] | None:
    """The appendix's entry lines and its non-paragraph block count, or None
    when the document has no appendix section at all. Factored out of
    `lint_output_hygiene` so the doctor's `metrics` block (#816's
    `appendix_entries`/`appendix_share`) reads the SAME count the finding
    below is built from, rather than a second derivation of "appendix
    entry" that could disagree with it.

    Paragraph-only invariant (#446 review T1.9 / #725 review r3923589271
    pt 9), enforced, not just documented: stage 6 renders the appendix --
    the catch-all for content that did not map to a template section --
    as numbered/bulleted PARAGRAPHS only, never as a table or list block.
    Measured directly against the 65 real *_wcm.docx stage_6_wcm_documents
    farm outputs: 33 of them carry a "T. APPENDIX" section, and 0 of those
    33 contain a table block anywhere inside it -- but scanning only
    `kind == "p"` blocks to find entries would silently miss one on a
    future document that DOES break the invariant, so the non-paragraph
    count is returned alongside the entries rather than folded into them.
    """
    paras = [text for kind, text in blocks if kind == "p"]
    appendix_at = next((i for i, t in enumerate(paras)
                        if t.strip() == _APPENDIX_HEADER), None)
    if appendix_at is None:
        return None

    non_paragraph_count = 0
    in_appendix = False
    for kind, text in blocks:
        stripped = str(text).strip()
        if kind == "p":
            if stripped == _APPENDIX_HEADER:
                in_appendix = True
                continue
            if in_appendix and _output_section_header(stripped):
                in_appendix = False
        elif in_appendix and not stripped.startswith(CVICHE_BOX_PREFIX):
            # Stage 6's own note to the submitter is a one-cell table (#1388).
            non_paragraph_count += 1

    entries = []
    for text in paras[appendix_at + 1:]:
        stripped = text.strip()
        if _output_section_header(stripped):
            break
        if _APPENDIX_ENTRY_RE.match(stripped):
            entries.append(_APPENDIX_ENTRY_RE.sub("", stripped).strip())
    return entries, non_paragraph_count


def appendix_entry_count(blocks: list[tuple[str, str]]) -> int | None:
    """`appendix_entries` for the doctor's `metrics` block (#816) -- None
    when the document has no appendix section at all, distinguishing "no
    appendix" from "appendix, but empty" the same way a missing artifact is
    kept distinct from an empty one elsewhere in the doctor."""
    found = _appendix_contents(blocks)
    return len(found[0]) if found is not None else None


def lint_output_hygiene(blocks: list[tuple[str, str]]) -> list[dict]:
    """Bracketed taxonomy-code leaks anywhere in the output, plus appendix
    size and boilerplate lines rendered as appendix entries."""
    findings = []
    leaks = []
    for _, text in blocks:
        for line in str(text).split("\n"):
            if _has_taxonomy_code_leak(line):
                leaks.append(line.strip())
    if leaks:
        findings.append(_finding(
            "output_hygiene", "ERROR",
            f"{len(leaks)} bracketed taxonomy-code leak(s) in output text",
            [leak[:100] for leak in leaks[:5]]))

    found = _appendix_contents(blocks)
    if found is None:
        return findings
    entries, non_paragraph_count = found

    if non_paragraph_count:
        findings.append(_finding(
            "output_hygiene", "WARN",
            f"{non_paragraph_count} non-paragraph block(s) inside the "
            "appendix -- entries there are only scanned as paragraphs"))

    boiler = [e for e in entries if _is_appendix_noise(e)]
    if boiler:
        findings.append(_finding(
            "output_hygiene", "WARN",
            f"{len(boiler)} boilerplate line(s) rendered in the appendix",
            [b[:100] for b in boiler[:5]]))
    # #816: this finding is now always INFO. It fired on 37 of 40 runs in
    # the 2026-09-11 batch -- an appendix count is a corpus-level metric
    # (moved to the doctor's `metrics` block as appendix_entries/
    # appendix_share), not a per-run WARN; a threshold on it carried no
    # per-run information (#438's class, generalized by #816).
    findings.append(_finding(
        "output_hygiene", "INFO",
        f"appendix holds {len(entries)} unmapped entr"
        + ("y" if len(entries) == 1 else "ies")))
    return findings


# A leading list-label ("B. ", "3) ") on one side only, stripped before
# splitting into coordinate segments.
_NAME_LABEL_RE = re.compile(r"^[A-Za-z0-9]{1,3}[.)]\s+")


_NAME_TOKEN_RE = re.compile(r"[^\W_]+")


def _name_tokens(text: str) -> set[str]:
    stripped = _NAME_LABEL_RE.sub("", norm(text))
    return {tok for tok in _NAME_TOKEN_RE.findall(stripped) if len(tok) > 1}


def _names_match(a: str, b: str) -> bool:
    """Whole-WORD token containment (#446 review T1.3), not a bare 6-char
    substring: the old rule matched 'education' as a fragment INSIDE the
    single word 'educational' -- a cross-word-boundary partial match, not a
    real name relationship -- confirmed live: the farm's own 'education' and
    'educational contributions' output headers collide under it. Splitting
    into whole-word tokens and requiring the shorter name's token set to be
    a SUBSET of the longer's closes that (different words, no shared token)
    while still matching a name against a longer, more specific header that
    legitimately carries it as one of its own words: 'Honors' inside
    'B. Honors and Awards', and -- corpus-verified via the doctor A/B gate,
    see the D1(b) note in the PR body -- 'Research Presentations' inside a
    'RESEARCH' output section it must still be recognized as belonging to.

    This alone does not decide dead_sections: a spurious match CAN fabricate
    a finding when it is the only candidate a bare single-word source name
    picks up (#725 review r3923589271 pt 3 -- 'Research' coincidentally
    matching an unrelated, genuinely empty 'Research Administration' output
    section fires a WARN even when the real content rendered correctly
    under a differently-named section, since nothing else was checked).
    lint_dead_sections guards against exactly that case; see its docstring.

    Since 13e9e0d, lint_dead_sections consults this function at all only for
    a multi-word source name -- a single-word source name matches only on an
    exact normalized name, never on this token-containment fallback. So the
    'Honors' inside 'B. Honors and Awards' pair above no longer counts for
    dead_sections: a single-word source whose only output candidate is that
    kind of compound heading is not reported dead through this path."""
    if not a or not b:
        return False
    if a == b:
        return True
    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return False
    shorter, longer = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return shorter <= longer


def lint_dead_sections(stage2: dict,
                       blocks: list[tuple[str, str]]) -> list[dict]:
    """A source section with several substantive lines (grouped by each
    entry's top-level hierarchy header, stage 2) whose name-matched WCM
    output section holds nothing beyond template scaffolding — neither
    paragraphs nor tables.

    Candidate selection (#725 review r3923589271 pt 3): an exact
    normalized-name match is used alone when one exists. Absent that, a
    bare single-word source name (one token: 'Research', 'Honors') is too
    generic to trust on fuzzy token containment by itself -- it can
    coincidentally hit an unrelated, genuinely empty compound section name
    ('Research Administration') while the real content renders correctly
    under a third, differently-named section, fabricating a WARN with
    nothing actually missing -- so a single-word name only matches
    exactly. A multi-word source name ('Research Presentations') still
    falls back to `_names_match`'s token containment, which is what the
    true positive on farm 2100 (matching the shorter 'RESEARCH' output
    section) needs."""
    per_h1: dict[str, int] = {}
    for e in stage2.get("entries", []):
        if e.get("element_type") in ("header", "break"):
            continue
        top = norm((e.get("hierarchy") or ["(none)"])[0]) or "(none)"
        lines = sum(1 for line in str(e.get("text", "")).split("\n")
                    if len(norm(line)) >= SUBSTANTIVE_LINE_CHARS)
        per_h1[top] = per_h1.get(top, 0) + lines

    sections: list[list] = []  # [raw title, normalized name, substantive lines]
    current = None
    for kind, text in blocks:
        stripped = str(text).strip()
        name = _output_section_header(stripped) if kind == "p" else None
        if name:
            current = [stripped, name, 0]
            sections.append(current)
            continue
        if current is None:
            continue
        # A table cell carries a name, a year, an amount -- short by design.
        # SUBSTANTIVE_LINE_CHARS is calibrated for prose paragraphs and would
        # read a real table's own rows as empty (#446 review T1.4); any
        # non-blank table line counts as rendered content on its own, while
        # a paragraph line still needs the length floor.
        for line in str(text).split("\n"):
            if is_template_instruction(line) or is_foreign_template_instruction(line):
                continue
            if kind == "table":
                if norm(line):
                    current[2] += 1
            elif len(norm(line)) >= SUBSTANTIVE_LINE_CHARS:
                current[2] += 1

    findings = []
    for h1, n_lines in sorted(per_h1.items()):
        if h1 == "(none)" or n_lines < DEAD_SECTION_MIN_LINES:
            continue
        exact = [s for s in sections if s[1] == h1]
        if exact:
            matched = exact
        elif len(_name_tokens(h1)) > 1:
            matched = [s for s in sections if _names_match(h1, s[1])]
        else:
            matched = []
        if matched and all(s[2] == 0 for s in matched):
            findings.append(_finding(
                "dead_sections", "WARN",
                f"source section '{h1}' has {n_lines} substantive line(s) "
                f"but matching output section '{matched[0][0]}' is empty"))
    return findings


def _record_lines(text: object) -> list[str]:
    """Record-like lines of an entry: pipe/tab rows, plus date-prefixed lines
    that pass `_is_date_record_line` (a record, not prose or a bare range)."""
    return [line.strip() for line in str(text or "").split("\n")
            if looks_like_record(line) or _is_date_record_line(line.strip())]


def _tab_aware_record_lines(text: object) -> list[str]:
    """`_record_lines`, with a line whose tab parts state two or more dated
    records read as those parts, one record each (`tab_record_segments`,
    #1243). The mirror of `stage6.render_check.tab_aware_record_lines`."""
    lines = []
    for line in str(text or "").split("\n"):
        lines.extend(tab_record_segments(line) or _record_lines(line))
    return lines


def _tab_parts(text: object) -> set[str]:
    """The tab parts of `text` that `tab_record_segments` reads as records."""
    return {part for line in str(text or "").split("\n")
            for part in tab_record_segments(line)}


def _held_by_extraction(segment: str, fields: dict, code: str | None) -> bool:
    """Whether a tab part is the record stage 4 extracted, which a table
    renders cell by cell (a mentee line, a grant header row), not a lost one:
    the same two filters stage 6's recovery pass applies to a tab part, a
    mentee's parts read as details of the one mentee (#1243)."""
    return (segment_held_by_fields(segment, fields, one_record=code in MENTEE_CODES)
            or segment_already_rendered(segment, fields))


def _bare_date_lines(text: object) -> int:
    """How many lines of an entry are a bare date column (see
    `_is_bare_date_line`)."""
    return sum(1 for line in str(text or "").split("\n")
               if _is_bare_date_line(line.strip()))


def _line_token_sets(blocks: list[tuple[str, str]]) -> list[set]:
    """Distinctive-token set per OUTPUT LINE. Lint 8 verifies each record line
    against single output lines: the pooled document tokens of _haystacks let
    common academic words scattered across unrelated sections vouch for a
    dropped record, while a 5c/5d-reformatted citation still matches here
    because its surname/title tokens stay together on one line."""
    return [_long_word_tokens(line)
            for _, text in blocks for line in str(text).split("\n")
            if line.strip()]


# Lint 8, the token-overlap side (#446 review T1.5 / #746). Two records can
# share most of their 5+-letter tokens and still be different records:
# within one CV the owner's surname is on every citation line and the home
# institution on most, so those tokens vouch for nothing, and two citations
# by the same authors in the same journal differ in exactly their year. A
# token on at least this share of the output's lines -- and on at least this
# many lines, so a short document does not disqualify its own content -- is
# UBIQUITOUS and is left out of the overlap. Measured over the 65 rendered
# farm outputs the rule marks ~8 tokens per document: the template's own
# column labels ('dates', 'institution', 'title'), the home institution
# ('weill', 'cornell') and the owner's surname -- 541 of the 65,291
# (token, document) pairs.
RENDER_UBIQUITOUS_LINE_SHARE = 0.05


RENDER_UBIQUITOUS_MIN_LINES = 10


class RenderedLines(NamedTuple):
    """Per-line views of the rendered output that lint 8 scores each record
    against. Read the fields by name, not by position."""
    tokens: list[set[str]]      # distinctive 5+-letter tokens per line
    years: list[set[str]]       # years per line, for the date-agreement check
    ubiquitous: frozenset[str]  # tokens on RENDER_UBIQUITOUS_LINE_SHARE+ of lines
    values: list[frozenset[int]]  # `distinguishing_values` per line (#2055)


def _ubiquitous_tokens(line_token_sets: list[set[str]]) -> frozenset[str]:
    """Tokens on at least RENDER_UBIQUITOUS_LINE_SHARE of the output lines
    (and at least RENDER_UBIQUITOUS_MIN_LINES of them)."""
    counts: Counter[str] = Counter()
    for tokens in line_token_sets:
        counts.update(tokens)
    floor = max(RENDER_UBIQUITOUS_MIN_LINES,
                RENDER_UBIQUITOUS_LINE_SHARE * len(line_token_sets))
    return frozenset(tok for tok, n in counts.items() if n >= floor)


def _rendered_lines(blocks: list[tuple[str, str]]) -> RenderedLines:
    """The per-line token sets, year sets and distinguishing values, and the
    ubiquitous-token set, of the rendered output, built once per document."""
    lines = [line for _, text in blocks for line in str(text).split("\n")
             if line.strip()]
    tokens = [_long_word_tokens(line) for line in lines]
    years = [set(_YEAR_RE.findall(line)) for line in lines]
    return RenderedLines(tokens, years, _ubiquitous_tokens(tokens),
                         [distinguishing_values(line) for line in lines])


def _line_vouches(tokens: set[str], record_years: set[str],
                  line_tokens: set[str], line_years: set[str]) -> bool:
    """One output line vouches for a record chunk when it carries the
    overlap share of the chunk's distinctive tokens AND does not carry a
    different year: a dated line that disagrees on the year is a different
    record sharing the same words, not this record reformatted. A line with
    no year of its own (stage 5c/5d put the date on a separate bullet)
    cannot disagree, and falls back to the token overlap alone."""
    if len(tokens & line_tokens) / len(tokens) < RENDER_TOKEN_OVERLAP:
        return False
    if record_years and line_years and not (record_years & line_years):
        return False
    return True


def _record_rendered(line: str, haystack: str,
                     output: RenderedLines) -> bool | None:
    """Whether one record line surfaces in the output: verbatim piece first,
    then per-output-line overlap of the record's DISTINCTIVE tokens (the
    output's ubiquitous tokens left out) on a line whose year does not
    contradict the record's. Verbatim absence alone proves nothing (stage 6
    reformats dates/fields), so False requires a token-verifiable miss; a
    line without enough distinctive tokens is None, not missing.

    Either way the vouching line's `distinguishing_values` must not
    contradict the record's, as in stage 6's `_record_rendered`: a record
    that differs from a rendered row only in its edition or part shares
    its opening piece and most of its words (#2055)."""
    if piece_rendered(line, haystack, output.values):
        return True
    record_years = set(_YEAR_RE.findall(line))
    rendered = None
    for chunk in record_chunks(line):
        tokens = _long_word_tokens(chunk) - output.ubiquitous
        if len(tokens) < RENDER_TOKEN_MIN_COUNT:
            continue
        values = distinguishing_values(chunk)
        if any(_line_vouches(tokens, record_years, line_tokens, line_years)
               and not values_contradict(values, line_values)
               for line_tokens, line_years, line_values
               in zip(output.tokens, output.years, output.values, strict=True)):
            return True
        rendered = False
    return rendered


class _TVouching(NamedTuple):
    """What vouches for a T-coded record line in the rendered output (#1230),
    built once per document, as `_recover_unrendered_records` builds it."""
    line_tokens: list[set[str]]  # `_record_tokens` of each whole output line
    cut_tokens: list[set[str]]   # of lines the Appendix cap cut, plus the lines of non-T entries


def _as_rendered(entries: list[dict]) -> list[dict]:
    """Copies of stage-4 entries with the protected-data pass applied, as
    stage 6 sees them: a referee's email or phone is cut from a T entry before
    it renders, so a line carrying one is not lost when the page lacks it.
    The pass sees the stage-4 code, not the one `generate()` routes to after
    its reroutes (`normalize_retired_code` and the like), so a rerouted
    entry's protected-data scope can differ from stage 6's."""
    seen = copy.deepcopy(entries)
    by_code: dict[str, list[dict]] = defaultdict(list)
    for entry in seen:
        by_code[entry.get("taxonomy_code") or "?"].append(entry)
    run_pii_pass(by_code, routed_codes=RENDER_ROUTED_CODES, section_names=TAXONOMY_TO_SECTION)
    return seen


def _t_vouching(entries: list[dict], blocks: list[tuple[str, str]]) -> _TVouching:
    """A line the Appendix cap cut may have lost the tail of its record, so it
    vouches only for a line it carries in full; so does a line of a non-T
    entry, which is a record with its own entry."""
    lines = [line for _, text in blocks for line in str(text).split("\n")
             if line.strip()]
    by_code: dict[str, list[dict]] = defaultdict(list)
    for entry in entries:
        by_code[entry.get("taxonomy_code") or "?"].append(entry)
    return _TVouching(
        [_record_tokens(line) for line in lines if not line.endswith(_TRUNCATION_MARKER)],
        [_record_tokens(line) for line in lines if line.endswith(_TRUNCATION_MARKER)]
        + other_entry_line_tokens(by_code))


def _t_absent_records(entry: dict, haystack: str,
                      vouching: _TVouching) -> tuple[list[str], list[str]]:
    """(records, absent) of a long T-coded entry: the lines stage 6's own
    recovery pass looks for (`recovery_candidates`), minus what the Appendix
    deliberately omits, and those that fail `_whole_record_rendered`."""
    records = [line for line in recovery_candidates("T", entry)
               if not t_line_is_scaffolding(line, entry)]
    absent = [line for line in records
              if _whole_record_rendered(line, haystack, vouching.line_tokens,
                                        vouching.cut_tokens) is False]
    return records, absent


def lint_unrendered_records(stage4: dict, blocks: list[tuple[str, str]],
                            subpoints: SubpointText | None = None) -> list[dict]:
    """Per-record render check over fused multi-record stage-4 entries: the
    structured-fields-only render paths keep the extracted record and drop
    the unextracted remainder lines with no bullet fallback (#221). No
    element_type filter -- the KFGXBW loss was on a 'break' entry.

    A T entry is checked too when it holds `UNRENDERED_MIN_RECORD_LINES` or
    more record lines (`_t_absent_records`): the Appendix renders its body
    whole, but an overflow re-split or dedup can still drop a record, and
    stage 6's own recovery looks for the same lines (#1230).

    `subpoints` (optional: the rendered docx's sub-points): a record line a
    tracked-deleted sub-point of its own entry offers (#1205) is delivered
    for review, not absent; another entry's sub-point does not vouch for it
    (`offered_as_subpoint`). Stage 6's own #221 recovery reads the
    sub-points too, but every one for every entry, so a line only another
    entry's sub-point matches is not recovered there, and is reported here."""
    # Only h.text (the verbatim-containment haystack) is used here; h.tokens
    # (the pooled document token set) is deliberately not — this lint scores
    # each record against per-OUTPUT-LINE token sets so common academic words
    # scattered across unrelated sections can't vouch for a dropped record.
    h = _haystacks(blocks)
    output = _rendered_lines(blocks)
    entries = stage4.get("entries", [])
    as_rendered = _as_rendered(entries)
    vouching = _t_vouching(as_rendered, blocks)
    findings = []
    for e, seen in zip(entries, as_rendered, strict=True):
        code = e.get("taxonomy_code")
        if code == "T":
            records, absent = _t_absent_records(seen, h.text, vouching)
            if len(records) < UNRENDERED_MIN_RECORD_LINES:
                continue
        else:
            # Records stage 4 kept under `stage4_records` render as rows of their
            # own, not as the entry's tab parts.
            fields = e.get("extracted_fields") or {}
            split_by_stage4 = STAGE4_RECORDS_KEY in fields
            read_lines = _record_lines if split_by_stage4 else _tab_aware_record_lines
            records = read_lines(e.get("text"))
            tab_parts = set() if split_by_stage4 else _tab_parts(e.get("text"))
            if len(records) + _bare_date_lines(e.get("text")) < UNRENDERED_MIN_RECORD_LINES:
                continue
            absent = [r for r in records
                      if _record_rendered(r, h.text, output) is False
                      and not (r in tab_parts and _held_by_extraction(r, fields, code))]
        absent = [r for r in absent
                  if not offered_as_subpoint(r, subpoints, e.get('element_idx_start'))]
        if not absent:
            continue
        findings.append(_finding(
            "unrendered_records", "WARN",
            f"entry {e.get('element_idx_start')} ({code}): {len(absent)} of "
            f"{len(records)} records absent from output",
            [r[:100] for r in absent[:5]]))
    return findings


# Lint 8b, section_lost (#817): a taxonomy code whose stage-4 entries leave
# no trace in the code's OWN output section -- lost at render (YME2VA's 5
# institutional-leadership records, section empty) or routed elsewhere
# (BYFQBG's 11 training grants, all in the Appendix). Lint 8 cannot see
# either: it checks only multi-record entries, against the WHOLE document,
# where the same words in lectures or mentee job titles vouch for the lost
# record. Calibrated 2026-09-29 on 126 corpus renders from dev plus the 12
# score-vs-autopsy runs, every flag hand-labelled: each test below alone was
# 15-29% precise; the three together flag 19 codes on stage-4 input, 13 real.
SECTION_LOST_SHARE = 0.25       # the code's tokens present in its section
SECTION_LOST_MIN_TOKENS = 6     # a code with fewer tokens is too thin to judge
SECTION_LOST_ENTRY_HITS = 3     # tokens one entry needs in the section to count as rendered
SECTION_LOST_HEAD_SHARE = 0.5   # share of an entry's first-line tokens that counts as rendered
SECTION_LOST_HEAD_MIN_TOKENS = 2  # a one-token first line matches by coincidence too easily

#: Output section heading prefixes by taxonomy letter, in stage 6's
#: wording. C renders under EDUCATION and L under EDUCATIONAL CONTRIBUTIONS,
#: so neither has a heading of its own.
_SECTION_HEADING_PREFIXES = MappingProxyType({
    "A": "PERSONAL DATA", "B": "EDUCATION", "D": "PROFESSIONAL POSITIONS",
    "E": "EMPLOYMENT STATUS", "F": "LICENSURE", "G": "INSTITUTIONAL/HOSPITAL",
    "H": "HONORS", "I": "PROFESSIONAL ORGANIZATIONS", "J": "PERCENT EFFORT",
    "K": "EDUCATIONAL CONTRIBUTIONS", "M": "RESEARCH", "N": "MENTORING",
    "O": "INSTITUTIONAL LEADERSHIP", "P": "INSTITUTIONAL ADMINISTRATIVE",
    "Q": "EXTRAMURAL", "R": "INVITATIONS TO SPEAK", "S": "BIBLIOGRAPHY",
})
_SECTION_SHARED_WITH = MappingProxyType({"C": "B", "L": "K"})
_SECTION_LETTERS = frozenset(_SECTION_HEADING_PREFIXES) | frozenset(_SECTION_SHARED_WITH)

#: A is withheld by design (protected data), M1 is replaced by the research
#: summary, T is the Appendix catch-all.
_SECTION_LOST_SKIP_CODES = frozenset({"A", "M1", "T"})


@functools.cache
def _template_label_tokens() -> frozenset[str]:
    """Tokens of the template's one-word lines ("Awards", "Institution"):
    the squashed template haystack joins every multi-word line into one
    long run, so only single-word labels come out as real words. They are
    column and section labels every render carries, so they vouch for no
    entry. The calibration measured exactly this set; the template's full
    vocabulary instead doubled the flags at lower precision."""
    return frozenset(_long_word_tokens(_template_haystack()))


def _section_letter(header: str) -> str | None:
    """Taxonomy letter of an output section header ("T" for the Appendix);
    None for a sub-heading, which stays in the section above it. Longest
    prefix first: EDUCATION is a prefix of EDUCATIONAL CONTRIBUTIONS."""
    head = header.strip().upper()
    if head.startswith(_APPENDIX_HEADER):
        return "T"
    for letter, prefix in sorted(_SECTION_HEADING_PREFIXES.items(),
                                 key=lambda item: -len(item[1])):
        if head.startswith(prefix):
            return letter
    return None


def _section_tokens(blocks: list[tuple[str, str]]) -> defaultdict[str | None, set[str]]:
    """Distinctive-token set of each output section, keyed by letter (None
    for anything above the first recognized heading)."""
    tokens: dict[str | None, set[str]] = defaultdict(set)
    letter = None
    for kind, text in blocks:
        if kind == "p" and _output_section_header(text):
            letter = _section_letter(text) or letter
        tokens[letter] |= _long_word_tokens(text)
    for code_letter, host in _SECTION_SHARED_WITH.items():
        tokens[code_letter] = tokens[host]
    return tokens


def _code_absent_from_section(texts: list[str], section: set[str],
                              ubiquitous: frozenset[str]) -> bool:
    """Whether a code's entries leave no trace in its section. All three
    must hold: under SECTION_LOST_SHARE of the code's distinctive tokens are
    there; no entry has SECTION_LOST_ENTRY_HITS of its tokens there; and no
    entry's first line (the record's title/role) is there by
    SECTION_LOST_HEAD_SHARE. The first-line test keeps a rendered role row
    whose long description the section's table has no slot for.

    Not judged at all: a code with under SECTION_LOST_MIN_TOKENS tokens, or
    whose entries all have under SECTION_LOST_ENTRY_HITS (nothing substantial
    enough to call lost). A first line with under
    SECTION_LOST_HEAD_MIN_TOKENS tokens cannot vouch for its entry."""
    union: set[str] = set()
    entry_hits = []
    for text in texts:
        tokens = _long_word_tokens(text) - ubiquitous
        union |= tokens
        if len(tokens) >= SECTION_LOST_ENTRY_HITS:
            entry_hits.append(len(tokens & section))
        first = next((line for line in text.split("\n") if line.strip()), "")
        head = _long_word_tokens(first) - ubiquitous
        if (len(head) >= SECTION_LOST_HEAD_MIN_TOKENS
                and len(head & section) / len(head) >= SECTION_LOST_HEAD_SHARE):
            return False
    return (len(union) >= SECTION_LOST_MIN_TOKENS
            and len(union & section) / len(union) < SECTION_LOST_SHARE
            and bool(entry_hits) and max(entry_hits) < SECTION_LOST_ENTRY_HITS)


def _rendered_code(entry: Mapping) -> str:
    """The code stage 6 groups a stage-4 entry under: its own, or, for a
    licence or board record its licensure guard regroups
    (`credential_listed_as_licence`, #1577: a permit, an exam or a course
    listed as a licence renders under Other Educational Experiences), the
    home it moves the record to. The guard reads each record of a
    multi-record entry; this reads the entry whole. (Stage 6 leaves a
    record stage 3b's credential pin recoded to its code; the guard, which
    reads the pin's own test, would leave it there too.)"""
    code = str(entry.get("taxonomy_code") or "")
    reroute = credential_listed_as_licence(entry, code)
    return reroute.home.code if reroute else code


def _section_lines(blocks: list[tuple[str, str]]) -> defaultdict[str | None, set[str]]:
    """Whitespace-collapsed lines of each output section, keyed by letter
    as `_section_tokens` keys them: each paragraph, and each line of a
    table block (a cell, or a row's cells joined by `TABLE_ROW_JOINER`)."""
    lines: dict[str | None, set[str]] = defaultdict(set)
    letter = None
    for kind, text in blocks:
        if kind == "p" and _output_section_header(text):
            letter = _section_letter(text) or letter
        lines[letter] |= {" ".join(line.split()) for line in text.split("\n") if line.strip()}
    for code_letter, host in _SECTION_SHARED_WITH.items():
        lines[code_letter] = lines[host]
    return lines


def _licence_row_lines(entries: list[Mapping]) -> frozenset[str]:
    """The lines stage 6's licence rows for these F1 entries read as in the
    output (`_table_lines`' joined row of State / Number / dates cells),
    resolved by stage 6's own `_resolve_licensure` (on copies: it strips a
    DEA line from an entry's text), so a column-header expiry or a DEA
    number cut from a fused cell reads as the row prints it. Only a licence
    with a state or a number: a licence with neither renders its whole line
    in the State cell, which its own words already find.

    Such a row prints none of its line's words -- the issuing body is
    reduced to its state (MIX11 LQNORX: four "<years> <state> Department of
    ..." licences rendered "<state> | <years>") -- so only the row itself
    can show the record is there, and the words left to match are the
    section's own scaffolding ("medical", "license", "registration")."""
    rows = _resolve_licensure(copy.deepcopy(list(entries))).licenses
    return frozenset(
        TABLE_ROW_JOINER.join(" ".join(str(cell).split())
                              for cell in (row.state, row.number, row.issue_date, row.last_registration_date)
                              if str(cell).strip())
        for row in rows
        if row.source is not None and (_normalize_licensure_entry(row.source).state
                                       or _normalize_licensure_entry(row.source).number))


#: A licence row's date cell, which a fused row writes as its source does
#: ("6/1/2007" for the row's "06/01/2007"), so it is not compared.
_FUSED_ROW_DATE_RE = re.compile(r"[\d/.\-–\s]+")


def _fused_licence_codes(report: Mapping | None) -> frozenset[str]:
    """The codes whose record list stage 6 did not fan out and reported as
    `fan_out_record_list_rejected`: their records render fused in one row."""
    return frozenset(str(w.get("code")) for w in (report or {}).get("warnings", [])
                     if w.get("check") == REJECTED_LIST_CHECK)


def _licences_in_fused_row(rows: frozenset[str], section: set[str]) -> bool:
    """Whether the state and number of each predicted licence row
    (`_licence_row_lines`) are together in one line of the section, compared
    with whitespace dropped: the licences render, fused into one cell rather
    than a row each, with no space between the cells and the dates as the
    source writes them (ZXVGAC, held-out replay 2026-11-05)."""
    squashed = ["".join(line.split()) for line in section]
    return all(any(all("".join(cell.split()) in line for cell in row.split(TABLE_ROW_JOINER)
                       if not _FUSED_ROW_DATE_RE.fullmatch(cell))
                   for line in squashed)
               for row in rows)


def lint_section_lost(stage4: dict, blocks: list[tuple[str, str]],
                      report: Mapping | None = None) -> list[dict]:
    """One WARN per taxonomy code whose entries are absent from the code's
    own output section (see `_code_absent_from_section`): lost at render,
    or rendered in another section or the Appendix. A record stage 6
    regroups is read under the code it renders in (`_rendered_code`).

    Licensure with a licence row to write (`_licence_row_lines`) is judged
    by those rows instead: lost exactly when none of them is a line of its
    section. Its words cannot judge it either way -- a rendered row prints
    too few for the share test, and a lost table's lines still match the
    section's template words -- and the row is the record, as stage 6
    writes it. With the render-warnings sidecar (`report`), Licensure whose
    licence list stage 6 already reported as not fanned out
    (`fan_out_record_list_rejected`) is not lost when every cell of its
    rows is in the section, fused into one row: that finding is the
    sidecar's."""
    entries: dict[str, list[Mapping]] = defaultdict(list)
    for e in stage4.get("entries", []):
        code = _rendered_code(e)
        if code and code not in _SECTION_LOST_SKIP_CODES and code[0] in _SECTION_LETTERS:
            entries[code].append(e)
    sections = _section_tokens(blocks)
    section_lines = _section_lines(blocks)
    ubiquitous = _rendered_lines(blocks).ubiquitous | _template_label_tokens()
    fused = _fused_licence_codes(report)
    findings = []
    for code, code_entries in entries.items():
        entry_texts = [str(e.get("text") or "") for e in code_entries]
        rows = _licence_row_lines(code_entries) if code == LICENSURE_CODE else frozenset()
        if rows:
            if rows & section_lines[code[0]] or (
                    code in fused and _licences_in_fused_row(rows, section_lines[code[0]])):
                continue
        elif not _code_absent_from_section(entry_texts, sections[code[0]], ubiquitous):
            continue
        heading = _SECTION_HEADING_PREFIXES.get(
            _SECTION_SHARED_WITH.get(code[0], code[0]), code[0])
        findings.append(_finding(
            "section_lost", "WARN",
            f"{code}: {len(entry_texts)} entr{'y' if len(entry_texts) == 1 else 'ies'} "
            f"absent from the {heading} section (lost, or rendered elsewhere)",
            [t.strip().split("\n")[0][:100] for t in entry_texts[:5]]))
    return findings


# Severities a sidecar warning may carry (#565's section_render_failed
# records add "ERROR"; every pre-existing self-check record has no severity
# key at all). Anything else -- an unrecognized string, or the key present
# but empty/None -- falls back to WARN rather than reaching the doctor
# report unvalidated.
_STAGE6_WARNING_SEVERITIES = {"INFO", "WARN", "ERROR"}


def lint_stage6_warnings(report: dict) -> list[dict]:
    """Stage 6's post-generation self-check (_validate_output) findings,
    plus per-section render failures (#565), re-emitted from the
    render-warnings sidecar so they reach the doctor report and the Teams
    card instead of dying in the pod log (#228). A record's own "severity"
    carries through when it's a recognized value; older records with no
    "severity" key (and any unrecognized value) default to WARN, same as
    before this lint had a severity path."""
    findings = []
    for w in report.get("warnings", []):
        severity = w.get("severity") or "WARN"
        if severity not in _STAGE6_WARNING_SEVERITIES:
            severity = "WARN"
        findings.append(_finding(
            "stage6_render_warnings", severity,
            f"stage 6 self-check: {w.get('message', '')}",
            [str(e)[:100] for e in (w.get("evidence") or [])[:3]]))
    return findings


def _split_parent_idxs(stage4: Mapping | None, lost_idxs: set[str]) -> frozenset[str]:
    """The element indexes of stage-4 entries that stage 2 split into
    children ("60" into "60.0" and "60.1") none of which a receipt lists as
    lost: the children carry the parent's content, so a parent receipt with
    no row of its own is no loss (9TUVGW entry 60, a DEA and an NPI line set
    aside as two children; held-out replay 2026-11-05). A child that no
    section was given at all is in no receipt, and this cannot see it."""
    children: dict[str, list[str]] = defaultdict(list)
    for entry in (stage4 or {}).get("entries", []):
        parent, dot, row = str(entry.get("element_idx_start")).partition(".")
        if dot and row.isdigit():
            children[parent].append(str(entry.get("element_idx_start")))
    return frozenset(parent for parent, kids in children.items()
                     if not any(kid in lost_idxs for kid in kids))


def lint_renderer_row_receipts(report: dict, stage4: Mapping | None = None) -> list[dict]:
    """One WARN per taxonomy code whose section was handed an entry it wrote
    no row for (#534): the entry has no row or paragraph left in the
    document and is not in the Appendix. Reads the render-warnings sidecar's `row_receipts`, which stage 6 builds by
    bookkeeping (`stage6/row_receipts.py`), not by searching the docx --
    so a row written and later wiped (#454, GNONHA) counts as lost, and a
    tracked-change or reformatted row still counts as written.

    Only receipts stage 6 marks `linted` are read: the other sections do not
    record every row they write yet, so their `lost` lists are not evidence.
    A sidecar from a build that predates receipts has no key and yields
    nothing.

    No dedup decision can excuse a lost entry: stage 6 dedups before it
    snapshots what each section is given, so a dropped twin is never in a
    receipt. The only given entry a decision's `dropped_text` can match is
    the twin dedup KEPT, and that one's loss is real.

    The message opens "taxonomy code <code>:" -- a prefix the run page and
    the review copy (`run_quality_report._section_and_detail`) already read
    -- so both name the section. One receipt (Service: Q1 to Q4D) spans
    several codes, hence one finding per code.

    With stage 4, a lost entry whose split children are all receipted
    (`_split_parent_idxs`) is not counted."""
    findings = []
    lost_idxs = {str(e.get("element_idx_start")) for receipt in report.get("row_receipts", [])
                 for e in receipt.get("lost", [])}
    split_parents = _split_parent_idxs(stage4, lost_idxs)
    for receipt in report.get("row_receipts", []):
        if not receipt.get("linted"):
            continue
        lost = [e for e in receipt.get("lost", []) if str(e.get("element_idx_start")) not in split_parents]
        if not lost:
            continue
        section = receipt.get("section", "?")
        by_code: dict[str, list[dict]] = {}
        for e in lost:
            by_code.setdefault(str(e.get("code") or "?"), []).append(e)
        for code, entries in by_code.items():
            findings.append(_finding(
                "renderer_row_missing", "WARN",
                f"taxonomy code {code}: {len(entries)} of the {receipt.get('given', '?')} entries "
                f"handed to the {section} renderer have no row in the document or the "
                f"Appendix (#534)",
                [f"{e.get('code', '')} {e.get('element_idx_start')}: {str(e.get('text', ''))[:80]}"
                 for e in entries[:5]]))
    return findings


# One legitimate pipe can appear in a title; a cluster of single-pipe bullets
# under one section is the fused-cell fallback shape (19 under K4 on 2Q1_ZQ).
PIPE_LEAK_MIN_SEPS = 2


PIPE_CLUSTER_MIN = 3


_NUMBERED_LINE_RE = re.compile(r"^\s*\d+\.\s")


# "...; 2025 November 20; Orlando, FL." — the venue-date wedge of one
# citation; two or more in a single numbered item means fused citations.
_VENUE_DATE_RE = re.compile(r";\s*(?:19|20)\d{2}\b[^;.\n]*;")


#: Sentence ends between two venue-date wedges that make the text between
#: them a second citation's body: its author list and its title each end in
#: one. One abstract presented at several meetings has only the next
#: meeting's place and name there, at most one sentence end before an "also
#: presented at". On the 63-run EBYSBC farm the 10 flagged items of EOSAFF
#: and ZGBCIT (both findings verified false) and 3 more on JNATFN and VGHNZD
#: were that shape; the one item left, on BMHBJZ, is two abstracts.
FUSED_CITATION_GAP_SENTENCES = 2


def _fuses_citations(line: str) -> bool:
    """Whether a numbered item holds a second citation, not just a second
    venue: some gap between consecutive venue-date wedges carries
    `FUSED_CITATION_GAP_SENTENCES` sentence ends (`_SENTENCE_BOUNDARY_RE`,
    so an initial or "Dr." is not one)."""
    wedges = list(_VENUE_DATE_RE.finditer(line))
    return any(
        len(_SENTENCE_BOUNDARY_RE.findall(line, left.end(), right.start()))
        >= FUSED_CITATION_GAP_SENTENCES
        for left, right in zip(wedges, wedges[1:]))


def lint_pipe_leaks(blocks: list[tuple[str, str]]) -> list[dict]:
    """Verbatim-fallback formatting reaching the output document: paragraphs
    carrying multiple raw ' | ' field separators, clusters of single-pipe
    bullets under one section, and numbered citations fusing several
    citations' venue-date patterns (#208 rendered costs) -- not one abstract
    listing the meetings it was presented at (`_fuses_citations`). Paragraph
    blocks only: _table_lines synthesizes ' | ' row joins by design. The
    appendix is excluded — it is verbatim-by-contract."""
    multi: list[str] = []
    fused: list[str] = []
    clusters: dict[str, list[str]] = {}
    section = None
    in_appendix = False
    for kind, text in blocks:
        if kind != "p":
            continue
        line = str(text).strip()
        if not line:
            continue
        if line == _APPENDIX_HEADER:
            in_appendix = True
            continue
        header = _output_section_header(line)
        if header is not None:
            section = header
            continue
        if in_appendix or is_template_instruction(line) or is_source_boilerplate(line):
            continue
        seps = line.count(" | ")
        if seps >= PIPE_LEAK_MIN_SEPS:
            multi.append(f"[{section or '?'}] {line[:100]}")
        elif seps == 1 and line.startswith("•"):
            clusters.setdefault(section or "?", []).append(line[:100])
        if (seps < PIPE_LEAK_MIN_SEPS and _NUMBERED_LINE_RE.match(line)
                and _fuses_citations(line)):
            fused.append(f"[{section or '?'}] {line[:100]}")
    findings = []
    if multi:
        findings.append(_finding(
            "pipe_leaks", "WARN",
            f"{len(multi)} rendered line(s) with >={PIPE_LEAK_MIN_SEPS} "
            f"' | ' field separators — verbatim-fallback formatting reached "
            f"the output",
            multi[:5]))
    for sec, lines in clusters.items():
        if len(lines) >= PIPE_CLUSTER_MIN:
            findings.append(_finding(
                "pipe_leaks", "WARN",
                f"{len(lines)} single-pipe bullet(s) under '{sec}' — "
                f"fused-cell fallback shape",
                lines[:5]))
    if fused:
        findings.append(_finding(
            "pipe_leaks", "WARN",
            f"{len(fused)} numbered citation(s) fusing multiple venue-date "
            f"patterns",
            fused[:5]))
    return findings


HONORS_NAME_BLOB_CHARS = 150


# A period only ends a sentence when it is not the dot of a "Dr." title or of
# a single-letter initial ("Robert D. & Alma W. Moreton ...", #889).
_SENTENCE_BOUNDARY_RE = re.compile(r"(?<!\bDr)(?<!\b[A-Z])\.\s+[A-Z]")


# Orgs of at most this many characters are not compared against the name
# (too short to be a reliable fabrication signal).
HONORS_ORG_MIN_CHARS = 8


def _org_fabricated_from_name(org: str, name: str) -> bool:
    """True when the organization was cut out of the award name (#229/#887):
    it occurs inside the name and carries what no grantor's own name does --
    a digit (a year belongs in the date column) or a trailing holder's role
    word (`_ORG_ROLE_WORDS`): "College of Example Studies 2015 Outstanding
    Thesis" from "... Thesis Award". An award named after its grantor ("<org>
    Fellowship" granted by <org>) is legitimate whatever else its name says:
    every such hit was a real award in batch 4 (#889: 20 of 23) and on the
    63-run EBYSBC farm (5 of 5), and stage 6's own fallback has refused to
    derive an org from the award name that way since #979."""
    org_n = norm(org)
    if not org_n or org_n not in norm(name):
        return False
    return (any(ch.isdigit() for ch in org_n)
            or org_n.split()[-1].strip(".,;") in _ORG_ROLE_WORDS)


_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


_US_STATE_ABBREVS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID",
    "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS",
    "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC"}


# Explicit ordered alias tuples per honors-table column role, matched on
# word boundaries (#446 review T1.7): unrestricted substring matching
# returned the first COLUMN containing any key, with no precedence between
# roles, so a compound header could in principle map two roles to the same
# column. The fixed stage-6 header ('name of award', 'organization',
# 'date awarded (yyyy)') matches identically under either rule -- these are
# for header variation defense-in-depth, not a live corpus fix (0/65 farm
# honors tables use a header other than the fixed one).
_AWARD_NAME_ALIASES = ("name of award", "award", "honor")


_AWARD_ORG_ALIASES = ("organization", "granting")


_AWARD_DATE_ALIASES = ("date awarded", "date", "yyyy", "year")


def _alias_col(header: list[str], aliases: tuple[str, ...]) -> int | None:
    """First header column whose text contains one of `aliases` as a whole
    word/phrase, in alias order -- the first alias that matches ANY column
    wins, same first-match precedence as the substring rule it replaces."""
    for alias in aliases:
        pattern = re.compile(rf"\b{re.escape(alias)}\b")
        for idx, h in enumerate(header):
            if pattern.search(h):
                return idx
    return None


class _HonorsTableShape(NamedTuple):
    defects: list[str]
    defective_rows: set
    non_blank_rows: int


def _honors_header(tbl: list[list[str]]) -> list[str] | None:
    """The normalized header row of an honors/awards table with at least one
    data row, or None when `tbl` is not one (no 'name of award'/'date
    awarded' header)."""
    if len(tbl) < 2 or not tbl[0]:
        return None
    header = [norm(cell) for cell in tbl[0]]
    header_all = " ".join(header)
    if "name of award" not in header_all and "date awarded" not in header_all:
        return None
    return header


def _honors_table_shape(tbl: list[list[str]]) -> _HonorsTableShape | None:
    """One table's honors-shape defects (#229), or None when it is not an
    honors/awards table at all (no 'name of award'/'date awarded' header).
    Factored out of `lint_table_shape` so the doctor's `metrics` block
    (#816's `honors_malformed_rows`/`honors_rows`) sums the SAME per-row
    predicate the finding below is built from, not a second definition of
    'malformed'."""
    header = _honors_header(tbl)
    if header is None:
        return None
    name_i = _alias_col(header, _AWARD_NAME_ALIASES)
    org_i = _alias_col(header, _AWARD_ORG_ALIASES)
    date_i = _alias_col(header, _AWARD_DATE_ALIASES)
    if name_i is None:
        return None
    defective_rows: set = set()
    defects: list[str] = []
    non_blank_rows = 0

    def flag(rn, msg):
        defective_rows.add(rn)
        defects.append(f"row {rn}: {msg}")

    # Enumerate the ORIGINAL rows -- not a pre-filtered blanks-removed
    # list -- so a defect's reported row number is the actual source
    # table row, not its position after blank rows above it were
    # dropped (#446 review T1.8).
    for rn, row in enumerate(tbl[1:], start=1):
        if not any(row):
            continue
        non_blank_rows += 1
        name = row[name_i] if name_i < len(row) else ""
        org = row[org_i] if org_i is not None and org_i < len(row) else ""
        date = row[date_i] if date_i is not None and date_i < len(row) else ""
        if (len(name) > HONORS_NAME_BLOB_CHARS
                or len(_SENTENCE_BOUNDARY_RE.findall(name)) >= 2):
            flag(rn, f"name-cell blob ({len(name)} chars): {name[:80]}")
        if date_i is not None and not date and _YEAR_RE.search(name):
            flag(rn, f"empty date but year in name: {name[:80]}")
        if org in _US_STATE_ABBREVS:
            flag(rn, f"organization is a bare state abbrev: '{org}'")
        elif (org and len(org) > HONORS_ORG_MIN_CHARS
                and _org_fabricated_from_name(org, name)):
            flag(rn, f"organization duplicated in name: {org[:60]}")
    return _HonorsTableShape(defects, defective_rows, non_blank_rows)


def honors_table_totals(tables: list[list[list[str]]]) -> tuple[int, int]:
    """(malformed_rows, total_rows) summed over every honors-shaped table in
    the document, for the doctor's `metrics` block (#816: `honors_malformed_
    rows`/`honors_rows`). Non-honors tables contribute nothing to either
    total, same as `lint_table_shape` skipping them entirely."""
    malformed = total = 0
    for tbl in tables:
        shape = _honors_table_shape(tbl)
        if shape is None:
            continue
        malformed += len(shape.defective_rows)
        total += shape.non_blank_rows
    return malformed, total


# --- honors rows split off one award ------------------------------------------
#
# A CV that writes an award on one line and its "Organization - date", or the
# paper it was given for, on the next reaches stage 6 as ONE H entry holding
# ONE stage-4 award, and the honors parser renders every line as an award of
# its own (EBYSBC ZDCXIV-02: 24 entries, 43 rows). A row is traced to its
# entry by text, so the count is a floor: a row whose name more than one
# entry's text carries ("University of X") is traced to none.

#: The taxonomy code whose entries the honors table renders.
HONORS_CODE = "H"

#: Split-off entries a finding lists as evidence (the malformed-row finding
#: lists 6 defects).
HONORS_SPLIT_EVIDENCE_MAX = 6


class _HonorsEntry(NamedTuple):
    """One stage-4 H entry as the split check reads it: its index, the
    punctuation-free keys of its text's lines and tab cells, and how many
    awards stage 4 extracted from it."""
    element_idx: object
    line_keys: tuple[str, ...]
    awards: int


class HonorsSplit(NamedTuple):
    """An H entry that renders as more honors rows than stage 4 has awards."""
    element_idx: object
    rows: int
    awards: int


def _row_key(text: str) -> str:
    return _PASSAGE_PUNCT_RE.sub("", norm(text))


def _stage4_award_count(fields: object) -> int:
    """How many awards stage 4 extracted for one entry: the longest list of
    objects among its fields (`stage4_records`, or an off-schema list such
    as `awards`, which a fused award list fills), else one."""
    if not isinstance(fields, Mapping):
        return 1
    return max((len(value) for value in fields.values()
                if isinstance(value, list) and value
                and all(isinstance(item, Mapping) for item in value)), default=1)


def _honors_entries(stage4: dict) -> list[_HonorsEntry]:
    entries = []
    for raw in stage4.get("entries", []):
        if raw.get("taxonomy_code") != HONORS_CODE:
            continue
        parts = re.split(r"[\n\t]", str(raw.get("text") or ""))
        entries.append(_HonorsEntry(
            raw.get("element_idx_start"),
            tuple(key for key in map(_row_key, parts) if key),
            _stage4_award_count(raw.get("extracted_fields"))))
    return entries


def _row_owner(name: str, entries: list[_HonorsEntry]) -> int | None:
    """Position in `entries` of the one entry whose text has a line holding
    this row's name, or None when no entry, or more than one, does. The
    whole cell is the key, a " — 04/2003" stage 6 kept from the source
    line included: it is what tells one "University of X" line from
    another."""
    key = _row_key(name)
    if not key:
        return None
    owners = [pos for pos, entry in enumerate(entries)
              if any(key in line for line in entry.line_keys)]
    return owners[0] if len(owners) == 1 else None


def honors_split_entries(tables: list[list[list[str]]],
                         stage4: dict) -> list[HonorsSplit]:
    """The H entries whose rows in the honors table outnumber the awards
    stage 4 extracted from them: one award rendered as several rows."""
    entries = _honors_entries(stage4)
    rows: Counter = Counter()
    for tbl in tables:
        header = _honors_header(tbl)
        name_i = None if header is None else _alias_col(header, _AWARD_NAME_ALIASES)
        if name_i is None:
            continue
        for row in tbl[1:]:
            if name_i < len(row) and row[name_i]:
                owner = _row_owner(row[name_i], entries)
                if owner is not None:
                    rows[owner] += 1
    return [HonorsSplit(entry.element_idx, rows[pos], entry.awards)
            for pos, entry in enumerate(entries) if rows[pos] > entry.awards]


def _honors_split_finding(splits: list[HonorsSplit]) -> dict:
    """WARN, unlike the malformed-row finding: each split row is a record
    that is not one (EBYSBC: 4 of 63 farm runs, each a verified finding)."""
    extra = sum(split.rows - split.awards for split in splits)
    return _finding(
        "table_shape", "WARN",
        f"honors table: {extra} row(s) split off {len(splits)} award "
        f"entr{'y' if len(splits) == 1 else 'ies'} -- one stage-4 award "
        f"renders as several rows",
        [f"entry {split.element_idx} ({HONORS_CODE}): {split.rows} rows from "
         f"{split.awards} stage-4 award(s)"
         for split in splits[:HONORS_SPLIT_EVIDENCE_MAX]])


def lint_table_shape(tables: list[list[list[str]]],
                     stage4: dict | None = None) -> list[dict]:
    """Honors-like tables whose rows are mis-shaped (#229): the stage-6
    multi-award fallback puts citation blobs in the name cell, leaks state
    abbreviations into the organization column, leaves the date column empty
    while the year sits in the name, and cuts the organization out of the
    name. With `stage4` (optional), also an award rendered as several rows
    (`honors_split_entries`)."""
    findings = []
    for tbl in tables:
        shape = _honors_table_shape(tbl)
        if shape is None or not shape.defects:
            continue
        # #816: always INFO now, for the same reason as output_hygiene's
        # appendix finding above -- this fired on 24 of 40 runs in the
        # 2026-09-11 batch, so a magnitude-based WARN on it carried no
        # per-run information. The malformed-row count moves to the doctor's
        # `metrics` block (honors_malformed_rows/honors_rows) instead.
        findings.append(_finding(
            "table_shape", "INFO",
            f"honors table: {len(shape.defective_rows)}/{shape.non_blank_rows} "
            f"row(s) malformed ({len(shape.defects)} defect(s))",
            shape.defects[:6]))
    splits = honors_split_entries(tables, stage4) if stage4 else []
    if splits:
        findings.append(_honors_split_finding(splits))
    return findings


# A duplicated RECORD repeats its whole neighbourhood; a legitimately repeated
# FIELD does not. C0ZGFW renders each teaching record as several per-field
# bullets, and its owner taught the same course at nine venues (#439).
#
# Requiring consecutive blocks is NOT what separates those two cases -- it was
# measured and it does not: the nine venues themselves produce five repeated
# runs of 3-4 consecutive blocks, and run length alone reports 21 passages on
# C0ZGFW's original output, only 4 of which are real. The YEAR requirement in
# lint_duplicate_passages is what does the discrimination (21 -> 4). Run length
# supplies the second half: a repeated single field is not a record.
#
# Two blocks is the threshold because it is the smallest that costs nothing.
# Measured over 123 rendered corpus outputs (four batch runs, 2026-07-25
# 21:38 EDT) the longest YEAR-CARRYING repeated run is 2 blocks on exactly one
# CV -- web119, where the same abstract is listed at two adjacent numbers and
# again two later, read by hand and genuinely duplicated. 108 of the 123 have
# no year-carrying repeated run at all and 14 top out at 1, so 2 fires on that
# one true positive and nothing else; 3 would discard it for no measured gain.
#
# The count is absolute, not a ratio, so losing unrelated content cannot
# improve it. The corpus cannot demonstrate that (its counts are already 0, so
# deleting from it is 0 -> 0); C0ZGFW's original output can, and does: deleting
# 20% of its blocks drawn from OUTSIDE the reported passages, 10 seeds, left
# the count at exactly 4 every time.
DUPLICATE_PASSAGE_MIN_BLOCKS = 2


DUPLICATE_PASSAGE_WARN_COUNT = 1


# Stage 5c/5d renumber lists between runs, so the enumerator cannot be part of
# the comparison; everything but letters and digits is folded because stage 6
# varies its own field separator ('acquisition — Morehead' vs 'acquisition:
# Morehead' are the same record twice on C0ZGFW).
_PASSAGE_ENUMERATOR_RE = re.compile(r"^\s*(?:\(?\d{1,3}[.)]|[•·▪◦*]|[-–—](?=\s))\s*")


_PASSAGE_PUNCT_RE = re.compile(r"[\W_]+")


def _passage_key(text) -> str:
    """Comparison key for one block: leading enumerator dropped from every
    line, punctuation folded, whitespace collapsed, casefolded. Empty for a
    blank spacer paragraph, which is then dropped from the sequence entirely --
    a spacer can neither match another spacer nor break a run."""
    lines = [_PASSAGE_ENUMERATOR_RE.sub("", line)
             for line in str(text or "").split("\n")]
    return " ".join(_PASSAGE_PUNCT_RE.sub(" ", norm("\n".join(lines))).split())


# A record rendered as one labelled line per field ("Title: ...", "Audience:
# ...", "Institution: ...", "Dates: ...") shares its Institution and Dates
# lines with every other record taught at the same place in the same years, so
# two such lines repeating together is a shared FIELD, not a duplicated record
# (#1940: all 4 of XAXVYB's passages, two of them marked incorrect by a
# reviewer). The label is up to this many words, capitalised, before the colon.
FIELD_LABEL_MAX_WORDS = 4


_FIELD_LINE_RE = re.compile(
    rf"^([A-Z][A-Za-z/&]*(?: [A-Za-z/&]+){{0,{FIELD_LABEL_MAX_WORDS - 1}}}):\s+\S")


def _field_label(text: str) -> str | None:
    """The casefolded field label a one-line block starts with ("Audience"
    in "Audience: Medical students"), else None."""
    line = _PASSAGE_ENUMERATOR_RE.sub("", str(text or "").strip())
    m = _FIELD_LINE_RE.match(line) if "\n" not in line else None
    return m.group(1).casefold() if m else None


def _field_record_bounds(labels: list[str | None]) -> tuple[list[bool], list[bool]]:
    """Where each per-field record starts and ends, over a block sequence's
    field labels (None for a block that is not a labelled line). A record is a
    run of labelled lines; it starts after a non-labelled block, or where a
    label already seen in the current record comes round again. In that last
    case the record can also start just after the line between the two
    occurrences (labels do not repeat inside a record, so there is at most one)
    that carries the label the run ends on -- a
    "Course:/Role:/Dates:" record after a "Title:/.../Dates:" one starts at
    "Course:", not at its own "Dates:" (#1966). Labels alone cannot tell which
    of the two is meant ("Course:/Role:/Dates:" then a second "Role:" has the
    same shape), so both are marked as starts -- unless the label is the one
    the record opened with, which is just the next record of its form. The
    closing label is the run's
    own, never one learned from another section: a "Role:" that ends the
    committee runs says nothing about where a teaching record ends (#1966
    review). A label that follows itself ("Journal:" after "Journal:") is a
    one-line record, so its first line starts one too."""
    starts = [False] * len(labels)
    seen: dict[str, int] = {}
    closer: str | None = None
    for t, label in enumerate(labels):
        if label is None:
            continue
        if t == 0 or labels[t - 1] is None:
            starts[t], seen = True, {}
            end = next((k for k in range(t, len(labels)) if labels[k] is None), len(labels))
            closer = labels[end - 1]
        elif label in seen:
            first = seen[label]
            start = t if first == min(seen.values()) else next(
                (k + 1 for k in range(first, t) if labels[k] == closer), t)
            starts[start] = starts[t] = True
            starts[first] |= first == t - 1
            seen = {labels[k]: k for k in range(start, t)}
        seen[label] = t
    ends = [label is not None and (t + 1 == len(labels) or labels[t + 1] is None
                                   or starts[t + 1])
            for t, label in enumerate(labels)]
    return starts, ends


def _trim_to_whole_records(first: int, second: int, length: int, labels: list[str | None],
                           bounds: tuple[list[bool], list[bool]]) -> tuple[int, int]:
    """(offset, length) of a repeated stretch once the field lines at an end
    that do not open (lead) or close (tail) a record in BOTH copies are cut --
    but only at an end where the lines just outside both copies carry the SAME
    field label: the same field filled in differently, so the records there
    differ and the cut lines are fields they share (#1940). Any other
    neighbour (a heading, a one-off "Note:" line, a record of another form)
    leaves that end alone, and a record repeated whole is still reported."""
    starts, ends = bounds

    def partial(k: int, edge: list[bool]) -> bool:
        a, b = first + k, second + k
        return None not in (labels[a], labels[b]) and not (edge[a] and edge[b])

    def differing_field(k: int) -> bool:
        a, b = first + k, second + k
        return a >= 0 and b < len(labels) and labels[a] is not None and labels[a] == labels[b]

    lo, hi = 0, length - 1
    while differing_field(-1) and lo <= hi and partial(lo, starts):
        lo += 1
    while differing_field(length) and hi >= lo and partial(hi, ends):
        hi -= 1
    return lo, hi - lo + 1


def lint_duplicate_passages(blocks: list[tuple[str, str]]) -> list[dict]:
    """Stretches of DUPLICATE_PASSAGE_MIN_BLOCKS+ consecutive rendered blocks
    that appear twice in the output document — one source record reaching the
    faculty-facing docx more than once (#439).

    A counted passage must carry a year, and that requirement -- not the run
    length -- is what makes this precise. A CV record is individuated by its
    date, so a run repeated with the SAME date is the same record twice, while
    the same activity described identically on different occasions differs in
    exactly the date block. On C0ZGFW's original output the rule keeps 4
    passages of 29 -- all four read by hand and genuinely duplicated records --
    and on the post-#418/#420 rerun it keeps 0 of 16. Labelled field lines
    ("Institution: ...") are trimmed off an end of a stretch where the same
    field, filled in differently, sits just outside both copies, so fields
    shared by distinct records are not a duplicate (#1940;
    `_trim_to_whole_records`).

    Known blind spots, measured over 125 rendered corpus outputs rather than
    assumed: a record occupying ONE block cannot be seen (a duplicated citation
    is the common shape -- 10 of those 125 carry one, which is why this lint
    fires on 1 of them); a duplicated row inside a table is unreachable because
    read_docx_blocks collapses a whole table into a single block; and a record
    rendered once as a bullet and once as a table row shares no text to match.
    """
    keyed = [(i, _passage_key(text)) for i, (_kind, text) in enumerate(blocks)]
    keyed = [(i, key) for i, key in keyed if key]
    keys = [key for _i, key in keyed]
    labels = [_field_label(blocks[i][1]) for i, _key in keyed]
    bounds = _field_record_bounds(labels)
    span = DUPLICATE_PASSAGE_MIN_BLOCKS
    n = len(keys)
    if n < 2 * span:
        return []

    # Only a distance at which some span-block window already repeats can carry
    # a repeated passage. Taking CONSECUTIVE pairs of each window's positions
    # keeps that set small even when one window repeats many times (measured
    # max 17 distances over 123 documents; 121 of them have none at all).
    windows: dict[tuple[str, ...], list[int]] = {}
    for i in range(n - span + 1):
        windows.setdefault(tuple(keys[i:i + span]), []).append(i)
    distances = {b - a for positions in windows.values() if len(positions) > 1
                 for a, b in zip(positions, positions[1:])}

    # `distances` is built globally across every repeated window in the
    # document, so a distance earned by one stretch can also happen to match
    # a DIFFERENT stretch's own occurrences (e.g. stretch A repeats at
    # positions 0, 6, 12 -- earning distance 6 -- while an unrelated stretch B
    # repeats at distance 12 elsewhere; the distance-12 scan then re-pairs
    # A's occurrence at 0 with its own occurrence at 12, which distance 6
    # already charged via the 0-6 and 6-12 pairs). Track each match's SECOND
    # occurrence range in index space and skip a match that overlaps a range
    # already charged, so each redundant copy is counted once regardless of
    # how many distances re-derive it (#446 review, fb73705 rework).
    charged_second_ranges: list[tuple[int, int]] = []
    passages: list[tuple[int, int, int]] = []
    for distance in sorted(distances):
        i = 0
        while i < n - distance:
            if keys[i] != keys[i + distance]:
                i += 1
                continue
            # Extend to the MAXIMAL matching stretch, so a 5-block duplicate is
            # one finding and not the three overlapping 3-block windows in it.
            j = i
            while j + 1 < n - distance and keys[j + 1] == keys[j + 1 + distance]:
                j += 1
            offset, length = _trim_to_whole_records(i, i + distance, j - i + 1, labels, bounds)
            start = i + offset
            second_range = (start + distance, start + distance + length - 1)
            if (length >= span
                    and any(_YEAR_RE.search(keys[t]) for t in range(start, start + length))
                    and not any(s <= second_range[1] and second_range[0] <= e
                                for s, e in charged_second_ranges)):
                passages.append((start, start + distance, length))
                charged_second_ranges.append(second_range)
            i = j + 1
    if len(passages) < DUPLICATE_PASSAGE_WARN_COUNT:
        return []

    evidence = []
    # Document order, not scan-distance order: the block numbers in a report a
    # human reads should ascend, and the [:5] cap should keep the first five.
    for first, second, length in sorted(passages)[:5]:
        evidence.append(
            f"blocks {keyed[first][0]}-{keyed[first + length - 1][0]} repeat "
            f"at {keyed[second][0]}-{keyed[second + length - 1][0]}: "
            f"{str(blocks[keyed[first][0]][1])[:100]}")
    return [_finding(
        "duplicate_passages", "WARN",
        f"{len(passages)} passage(s) of >={span} consecutive rendered blocks "
        f"appear twice — one record reached the output document more than once",
        evidence)]


# duplicate_passages requires a run of >=2 CONSECUTIVE repeated blocks, so a
# record occupying exactly ONE block is invisible to it by construction --
# and that is the common shape for the most frequent duplication in the
# corpus: a numbered citation rendered twice at different list numbers (#446).
# This is a separate rule, not a tuning of duplicate_passages: identity here
# is one enumerated paragraph's own normalized body, not a stretch of
# neighbouring blocks, and it is scoped to the output SECTION a
# consecutive-block rule never had to consider -- a CV may legitimately list
# the same work under two different section headings ("Peer-reviewed" and
# "Selected"), so a repeat across a section boundary is not a defect.
#
# Window and floor are both measured choices, not assumed ones: 6 is the
# window #446's own detection methodology used ("within 6 citations of each
# other"), and 20 characters is the floor the corpus probe used on the
# normalized body so a short repeated fragment ("See above.") standing alone
# between two unrelated records cannot count as a duplicated record.
DUPLICATE_RECORD_WINDOW = 6


DUPLICATE_RECORD_MIN_CHARS = 20


DUPLICATE_RECORD_WARN_COUNT = 1

#: Two bodies one letter apart are one record: stage 5d formats each copy of
#: a record the CV lists twice on its own, and can fold one copy one letter
#: differently (RCBKFG UYFRTL N6: two abstracts listed twice, each pair one
#: 's' apart). Only a letter, never a digit: "<talk>, 2019" beside
#: "<talk>, 2018" is the same talk given twice. Only on a body at least this
#: long, where one letter is a slip rather than a different word.
DUPLICATE_RECORD_FUZZY_MIN_CHARS = 60
#: And only on a body that says where the record was published: a number
#: besides its years (a volume or a page, "1998;24:709"). A body of authors,
#: title and year alone is a talk or an abstract the CV lists once per
#: meeting, and the render leaves the meeting out, so two such bodies one
#: letter apart are two records (126-run farm/batch corpus: web218, web227
#: twice and web244, each the same abstract at two meetings).
_NON_YEAR_NUMBER_RE = re.compile(r"(?<!\d)(?!(?:19|20)\d{2}(?!\d))\d+")
#: #446: two copies can end further apart than one letter. A body is still
#: the record's other copy when it is the shorter body plus a tail of whole
#: words at most this long, counting the space before it (UAUUUE: a paper
#: and the same paper with "; discussion <page>" after it).
DUPLICATE_RECORD_TAIL_MAX_CHARS = 40
#: ... or when at most this many characters are inserted, deleted or replaced
#: (an author initial, a plural, a typo: DCEQYL, KRSFSI, HTOFHA and web056 on
#: the #1243 farm). Four is too many: two abstracts four letters apart, a
#: "STEMI" alert and a "Stroke" alert (NQSOPB, REIUOE), are two records.
DUPLICATE_RECORD_LETTER_EDITS_MAX = 3
#: A word that numbers a record within its series, which never changes
#: between two copies of one record: a roman numeral or "part" (HVLDGS's
#: part I and part II). A word holding a digit is one too (`_numbering_word`):
#: a volume, a page, or a "2005a" beside a "2005b" (LFFKVV).
_RECORD_NUMBERING_WORD_RE = re.compile(r"i{1,3}|iv|vi{0,3}|ix|x|part")


def _numbering_word(word: str) -> bool:
    """A word of a passage key that numbers the record (`_RECORD_NUMBERING_WORD_RE`)."""
    return any(char.isdigit() for char in word) or bool(_RECORD_NUMBERING_WORD_RE.fullmatch(word))


def _changed_words(a: str, b: str) -> list[str]:
    """The words of passage keys `a` and `b` a word-by-word diff does not align."""
    words_a, words_b = a.split(), b.split()
    matcher = difflib.SequenceMatcher(None, words_a, words_b, autojunk=False)
    return [word for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal"
            for word in words_a[i1:i2] + words_b[j1:j2]]


def _within_edits(a: str, b: str, limit: int) -> bool:
    """Whether at most `limit` inserted, deleted or replaced characters turn
    `a` into `b` (edit distance, computed only within `limit` of the diagonal,
    where any alignment that close must run)."""
    if abs(len(a) - len(b)) > limit:
        return False
    previous = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        current = [i] + [limit + 1] * len(b)
        for j in range(max(1, i - limit), min(len(b), i + limit) + 1):
            current[j] = min(previous[j] + 1, current[j - 1] + 1,
                             previous[j - 1] + (a[i - 1] != b[j - 1]))
        if min(current) > limit:
            return False
        previous = current
    return previous[-1] <= limit


def _with_short_tail(short: str, long: str) -> bool:
    """`long` is `short` plus whole words, at most
    DUPLICATE_RECORD_TAIL_MAX_CHARS long. A tail that runs on from `short`'s
    last word ("34" to "345") is another page, not a tail."""
    tail = long[len(short):]
    return (long.startswith(short) and tail.startswith(" ")
            and len(tail) <= DUPLICATE_RECORD_TAIL_MAX_CHARS)


def _few_letters_apart(a: str, b: str) -> bool:
    """At most DUPLICATE_RECORD_LETTER_EDITS_MAX characters inserted, deleted
    or replaced, none of them in a word that numbers the record
    (`_numbering_word`)."""
    return (_within_edits(a, b, DUPLICATE_RECORD_LETTER_EDITS_MAX)
            and not any(_numbering_word(word) for word in _changed_words(a, b)))


def _near_copy(a: str, b: str) -> bool:
    """Two bodies of one record further apart than `_one_letter_apart` reads
    (#446): the shorter is DUPLICATE_RECORD_FUZZY_MIN_CHARS or longer and
    names a volume or page (_NON_YEAR_NUMBER_RE), and the longer is it plus
    a short tail (`_with_short_tail`) or a few letters off it
    (`_few_letters_apart`)."""
    short, long = sorted((a, b), key=len)
    if len(short) < DUPLICATE_RECORD_FUZZY_MIN_CHARS or not _NON_YEAR_NUMBER_RE.search(short):
        return False
    return _with_short_tail(short, long) or _few_letters_apart(a, b)


def _one_letter_apart(a: str, b: str) -> bool:
    """Whether at most one inserted, deleted or replaced letter (not a
    digit) turns `a` into `b`."""
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    end_a, end_b = len(a), len(b)
    while end_a > start and end_b > start and a[end_a - 1] == b[end_b - 1]:
        end_a, end_b = end_a - 1, end_b - 1
    changed = a[start:end_a] + b[start:end_b]
    return end_a - start <= 1 and end_b - start <= 1 and not any(c.isdigit() for c in changed)


def _same_body(a: str, b: str) -> bool:
    """One record's two rendered bodies: equal, or one letter apart when
    both are DUPLICATE_RECORD_FUZZY_MIN_CHARS or longer and name a volume
    or page (_NON_YEAR_NUMBER_RE), or a near copy (`_near_copy`)."""
    return a == b or (min(len(a), len(b)) >= DUPLICATE_RECORD_FUZZY_MIN_CHARS
                      and bool(_NON_YEAR_NUMBER_RE.search(a))
                      and _one_letter_apart(a, b)) or _near_copy(a, b)


def _duplicate_block_pairs(blocks: list[tuple[str, str]]) -> list[tuple[int, int]]:
    """(first, second) block indices of every enumerated paragraph whose
    normalized body repeats within DUPLICATE_RECORD_WINDOW enumerated blocks,
    in the same output section (`lint_duplicate_records`)."""
    current_section: str | None = None
    recent: list[tuple[str, int, int]] = []  # (key, enum_index, block_index)
    enum_index = 0
    pairs: list[tuple[int, int]] = []

    for i, (kind, text) in enumerate(blocks):
        header = _output_section_header(text) if kind == "p" else None
        if header is not None:
            if header != current_section:
                current_section = header
                recent = []
            continue
        if kind != "p" or not _PASSAGE_ENUMERATOR_RE.match(str(text or "")):
            continue
        enum_index += 1
        key = _passage_key(text)
        if len(key) < DUPLICATE_RECORD_MIN_CHARS:
            continue
        recent = [r for r in recent
                  if enum_index - r[1] <= DUPLICATE_RECORD_WINDOW]
        match = next((r for r in recent if _same_body(r[0], key)), None)
        if match is not None:
            pairs.append((match[2], i))
        recent.append((key, enum_index, i))
    return pairs


# The record-identity half of duplicate_records (EBYSBC E16/E28: SJWASY-01,
# NDXXAD-02, AKPQEB-04). The block rule above sees only a byte-identical body
# a few list numbers away; a CV that lists one article twice in different
# words ("Conn Med" beside "Connecticut Medicine", a one-letter title typo),
# far apart, or one grant under two funding codes, renders it twice past it.
# Entries are paired on what names the record:
#   - an article, review or book (`_DUPLICATE_CITATION_CODES`, same code):
#     the same title, or a shared PMID or DOI with near the same title words
#     or a shared PMID or DOI where one copy has no title (a citation's tail
#     enriched by its PMID into a second full copy, NDXXAD-02). A shared PMID
#     under two different titles is a stage-5 lookup error, not a duplicate
#     (measured 7 such pairs on the 63-run farm, 0 duplicates).
#     Presentations and abstracts (S4, S8) repeat a title by design: one talk
#     given at several meetings, one abstract per meeting.
#   - a grant (`_DUPLICATE_GRANT_CODES`, ANY of the three codes, so a grant
#     listed as current and as past is one group): the same title and start
#     year, and no funder, grant number or PI that differs. A renewal keeps
#     the title under another start year; three "Administrative Supplement"s
#     to three parent grants, or one training grant's two trainees, share a
#     title and year but not a grant number or PI (measured on the farm).
# Two years that differ are two records, even a year apart: on the farm that
# cut 4 true pairs (an e-pub year beside the print year) and 3 false ones (a
# reprint, a series' yearly review, an abstract and its paper), the trade
# that keeps the rule above 80% precision. A pair fires only when the title
# renders in two blocks of the right kind: a copy stage 6 dedup dropped is
# not a duplicate on the page.
_DUPLICATE_CITATION_CODES = frozenset({"S1", "S2", "S3"})
_DUPLICATE_GRANT_CODES = frozenset({"M2A", "M2B", "M2C"})
DUPLICATE_RECORD_TITLE_MIN_CHARS = 30
DUPLICATE_RECORD_ID_TITLE_OVERLAP = 0.8
_RECORD_PMID_MIN_DIGITS = 5
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_YEAR_IN_VALUE_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_PMID_ID_PREFIX = "pmid:"

# Two more answers to "is this pair one record rendered twice" (#1585,
# batches YUYVIG and NECRGC):
#   - Two citations with two different PMIDs are two papers, whatever their
#     titles: one guideline or consensus paper co-published in two journals
#     (NECRGC YIXQFB, three pairs, each two PubMed records).
#   - When each copy is its own source entry (spans that do not overlap) and
#     each entry's own source text states the title, the CV lists the record
#     twice and the output is faithful to it (YUYVIG BLBVPD, OKRTPJ, RLADNC,
#     ULHCAP, UVZNIC; NECRGC FVQANK, GNONHA, JEFZWH, SPIHVQ: 11 pairs the
#     verifiers judged false as pipeline defects). That pair is reported at
#     INFO, not WARN: the owner may still want to delete one copy, but no
#     stage made it. A copy under a source heading naming abstracts but coded
#     as an article (S1-S3) is not the source listing the article twice: the
#     abstract was recoded, and that recode is what put a second copy among
#     the articles (YUYVIG SQMWHM, #446), so it stays WARN.
_ABSTRACT_HEADING_RE = re.compile(r"\babstracts?\b", re.IGNORECASE)


class _RecordIdentity(NamedTuple):
    """What names one stage-5d entry as a record, read once."""
    element_idx: object
    code: str
    title: str          # `_passage_key` of the title
    year: int | None
    ids: frozenset[str]  # "pmid:..." / "doi:..."
    # Grants only, each a `_passage_key`; empty when the entry fills none.
    funder: str
    grant_number: str
    pi: str
    # Where the copy came from (`_source_lists_twice`): its source span, None
    # without an integer start; whether its own source text states the
    # title; and whether it is an abstract the classifier coded as an article.
    span: tuple[int, int] | None = None
    source_states_title: bool = False
    recoded_abstract: bool = False


def _value_year(value: object) -> int | None:
    match = _YEAR_IN_VALUE_RE.search(str(value or ""))
    return int(match.group()) if match else None


def _record_ids(fields: Mapping) -> frozenset[str]:
    ids = set()
    pmid = re.sub(r"\D", "", str(fields.get("pmid") or ""))
    if len(pmid) >= _RECORD_PMID_MIN_DIGITS:
        ids.add(f"{_PMID_ID_PREFIX}{pmid}")
    doi = _DOI_PREFIX_RE.sub("", str(fields.get("doi") or "").strip()).lower()
    if doi.startswith("10."):
        ids.add(f"doi:{doi}")
    return frozenset(ids)


def _record_identities(stage_5d: Mapping) -> list[_RecordIdentity]:
    identities = []
    for entry in _fields_entries(stage_5d):
        if entry.code not in _DUPLICATE_CITATION_CODES | _DUPLICATE_GRANT_CODES:
            continue
        grant = entry.code in _DUPLICATE_GRANT_CODES
        title = _passage_key(entry.fields.get("title") or "")
        if len(title) < DUPLICATE_RECORD_TITLE_MIN_CHARS:
            title = ""
        ids = frozenset() if grant else _record_ids(entry.fields)
        if not title and not ids:
            continue

        def grant_key(name: str) -> str:
            return _passage_key(entry.fields.get(name) or "") if grant else ""
        identities.append(_RecordIdentity(
            entry.element_idx, entry.code, title,
            _value_year(entry.fields.get("start_date" if grant else "year")),
            ids, grant_key("agency"), grant_key("grant_number"), grant_key("pi_name"),
            _entry_span(entry), _states_title(title, entry.text),
            not grant and _is_recoded_abstract(entry.hierarchy)))
    return identities


def _entry_span(entry: _FieldsEntry) -> tuple[int, int] | None:
    """The entry's (first, last) source element, or None without an
    integer start; a missing end is the start."""
    start, end = entry.element_idx, entry.element_idx_end
    if not isinstance(start, int):
        return None
    return start, end if isinstance(end, int) else start


def _states_title(title: str, source_text: str) -> bool:
    """Whether an entry's source text states its title. Spaces are dropped
    from both, so a source that runs two words together ("anesthésiepéridurale",
    YUYVIG ZDOAZO 801) still states it."""
    return bool(title) and title.replace(" ", "") in _passage_key(source_text).replace(" ", "")


def _is_recoded_abstract(hierarchy: tuple[str, ...]) -> bool:
    """A citation-coded entry whose own source heading names abstracts."""
    return bool(hierarchy) and _ABSTRACT_HEADING_RE.search(hierarchy[-1]) is not None


def _source_lists_twice(a: _RecordIdentity, b: _RecordIdentity) -> bool:
    """Whether a pair is two source entries that each state the record: the
    CV lists it twice, rather than a stage copying one entry."""
    return (a.source_states_title and b.source_states_title
            and not (a.recoded_abstract or b.recoded_abstract)
            and a.span is not None and b.span is not None
            and (a.span[1] < b.span[0] or b.span[1] < a.span[0]))


def _distinct_pmids(a: _RecordIdentity, b: _RecordIdentity) -> bool:
    """Both citations carry a PMID and they share none: two PubMed records."""
    pmids_a = {i for i in a.ids if i.startswith(_PMID_ID_PREFIX)}
    pmids_b = {i for i in b.ids if i.startswith(_PMID_ID_PREFIX)}
    return bool(pmids_a and pmids_b) and not pmids_a & pmids_b


def _title_overlap(a: str, b: str) -> float:
    words_a, words_b = set(a.split()), set(b.split())
    return len(words_a & words_b) / len(words_a | words_b)


def _same_grant(a: _RecordIdentity, b: _RecordIdentity) -> str | None:
    if b.code not in _DUPLICATE_GRANT_CODES or a.title != b.title \
            or a.year is None or a.year != b.year:
        return None
    if any(x and y and x != y for x, y in ((a.funder, b.funder),
                                           (a.grant_number, b.grant_number),
                                           (a.pi, b.pi))):
        return None
    return "title, year"


def _same_record(a: _RecordIdentity, b: _RecordIdentity) -> str | None:
    """What makes two entries one record ("title", "pmid:...", ...), or None."""
    if a.code in _DUPLICATE_GRANT_CODES:
        return _same_grant(a, b)
    if a.code != b.code or (a.year is not None and b.year is not None and a.year != b.year):
        return None
    if _distinct_pmids(a, b):
        return None
    if a.title and a.title == b.title:
        return "title"
    shared = sorted(a.ids & b.ids)
    if shared and (not a.title or not b.title
                   or _title_overlap(a.title, b.title) >= DUPLICATE_RECORD_ID_TITLE_OVERLAP):
        return shared[0]
    return None


def _title_blocks(title: str, code: str, blocks: list[tuple[str, str]],
                  keys: list[str]) -> set[int]:
    """Blocks a record of `code` with `title` renders as: an enumerated
    paragraph for a citation, a table for a grant."""
    if not title:
        return set()
    kind = "table" if code in _DUPLICATE_GRANT_CODES else "p"
    return {i for i, (block_kind, text) in enumerate(blocks)
            if block_kind == kind and title in keys[i]
            and (kind == "table" or _PASSAGE_ENUMERATOR_RE.match(str(text or "")))}


def _duplicate_entry_pairs(blocks: list[tuple[str, str]], stage_5d: Mapping
                           ) -> list[tuple[_RecordIdentity, _RecordIdentity, str, set[int]]]:
    """(first, second, why, rendered blocks) for each pair of entries naming
    one record whose title renders in at least two blocks. A title other
    entries of other codes also carry (an abstract of the article) must render
    once more for each of them."""
    identities = _record_identities(stage_5d)
    keys = [_passage_key(text) for _kind, text in blocks]
    title_codes = Counter((_passage_key(entry.fields.get("title") or ""), entry.code)
                          for entry in _fields_entries(stage_5d))
    pairs = []
    for i, first in enumerate(identities):
        for second in identities[i + 1:]:
            why = _same_record(first, second)
            if why is None:
                continue
            rendered = (_title_blocks(first.title, first.code, blocks, keys)
                        | _title_blocks(second.title, second.code, blocks, keys))
            family = (_DUPLICATE_GRANT_CODES if first.code in _DUPLICATE_GRANT_CODES
                      else {first.code})
            others = sum(count for (title, code), count in title_codes.items()
                         if title and title in (first.title, second.title)
                         and code not in family)
            if len(rendered) >= 2 + others:
                pairs.append((first, second, why, rendered))
    return pairs


def lint_duplicate_records(blocks: list[tuple[str, str]],
                           stage_5d: Mapping | None = None) -> list[dict]:
    """One record rendered twice.

    Block rule (#446): a single numbered/bulleted paragraph block whose
    normalized body repeats at a different list position within
    DUPLICATE_RECORD_WINDOW enumerated blocks of its first occurrence, in the
    SAME output section -- the shape duplicate_passages cannot see because it
    requires >=2 consecutive repeated blocks, and 55.2% of substantive records
    in the corpus occupy exactly one. Section scope is tracked with
    `_output_section_header`; the match state is reset on every section
    change, so a publication legitimately listed under two different headings
    never fires. A blank spacer paragraph does not match the enumerator
    prefix, so it is skipped rather than consuming a window slot or breaking
    one, same as `lint_duplicate_passages`.

    Record rule (EBYSBC E16/E28, needs `stage_5d`): two entries naming one
    record by title, PMID or DOI, or one grant under two funding codes, at
    any distance (`_duplicate_entry_pairs`). Its evidence leads with the
    entry index; a block pair both of whose blocks a record pair already
    names is not counted twice. Two citations with different PMIDs are two
    records; a pair whose copies are two source entries that each state the
    title is the CV listing the record twice, reported at INFO
    (`_source_lists_twice`, #1585).
    """
    entry_pairs = _duplicate_entry_pairs(blocks, stage_5d) if stage_5d else []
    named_blocks = set().union(*(rendered for *_rest, rendered in entry_pairs))
    block_pairs = [(first, second) for first, second in _duplicate_block_pairs(blocks)
                   if not {first, second} <= named_blocks]
    in_source = [pair for pair in entry_pairs if _source_lists_twice(pair[0], pair[1])]
    made = [pair for pair in entry_pairs if not _source_lists_twice(pair[0], pair[1])]
    findings = []
    count = len(made) + len(block_pairs)
    if count >= DUPLICATE_RECORD_WARN_COUNT:
        evidence = [_entry_pair_evidence(pair) for pair in made]
        evidence += [f"block {first} repeats at {second}: "
                     f"{str(blocks[first][1])[:100]}" for first, second in block_pairs]
        findings.append(_finding(
            "duplicate_records", "WARN",
            f"{count} duplicated record(s) — the same entry appears twice: one "
            f"enumerated entry within the same output section, or one article or "
            f"grant listed twice",
            evidence[:5]))
    if in_source:
        findings.append(_finding(
            "duplicate_records", "INFO",
            f"{len(in_source)} record(s) the source CV itself lists twice, "
            f"rendered twice as listed — each copy is its own source entry",
            [_entry_pair_evidence(pair) for pair in in_source][:5]))
    return findings


def _entry_pair_evidence(pair: tuple[_RecordIdentity, _RecordIdentity, str, set[int]]) -> str:
    first, second, why, _rendered = pair
    return (f"entry {first.element_idx} repeats as entry {second.element_idx} "
            f"({first.code}/{second.code}, same {why}): "
            f"{(first.title or second.title)[:80]}")


# A rendered paragraph whose whole text is a date ("June 2019", "07/2008 -
# 06/2013") is a record's date column that the reader split from its payload
# and stage 6 then emitted as its own bullet (#259: 28 of them under
# EDUCATIONAL CONTRIBUTIONS on ZXVGAC). Table cells are excluded -- a date
# column cell is legitimate -- as is the Appendix, which is verbatim by
# contract. The WARN floor comes from the corpus distribution: over the 126
# fresh dev renders (farm + 2026-09-11/-17 batches) plus ZXVGAC, 33 renders
# fire; 30 of them carry 1-4 lines (the isolated "N. 2009." / a two-stint
# date pair shape) and only 7, 8 and 28 lines follow, so 5 sits in the empty
# gap and WARNs on the three runs where the shape is systematic (#259).
DATE_ONLY_LINES_WARN_COUNT = 5


DATE_ONLY_LINES_SAMPLES = 3


def _date_only_paragraphs(blocks: list[tuple[str, str]]) -> list[str]:
    """Body paragraphs outside the Appendix whose whole text (list
    enumerator dropped) is a date expression, in document order."""
    found = []
    in_appendix = False
    for kind, text in blocks:
        if kind != "p":
            continue
        line = str(text or "").strip()
        if line == _APPENDIX_HEADER:
            in_appendix = True
            continue
        if _output_section_header(line) is not None:
            in_appendix = False
            continue
        if in_appendix:
            continue
        bare = _PASSAGE_ENUMERATOR_RE.sub("", line).strip()
        if bare and _is_date_only_text(bare):
            found.append(line)
    return found


def lint_date_only_lines(blocks: list[tuple[str, str]]) -> list[dict]:
    """Paragraphs that are nothing but a date, outside the Appendix (#259).
    WARN at DATE_ONLY_LINES_WARN_COUNT or more, INFO below."""
    lines = _date_only_paragraphs(blocks)
    if not lines:
        return []
    severity = _magnitude_severity(len(lines), DATE_ONLY_LINES_WARN_COUNT)
    return [_finding(
        "date_only_lines", severity,
        f"{len(lines)} body paragraph(s) are only a date -- a record's date "
        f"column split from its payload and rendered as its own line",
        [line[:100] for line in lines[:DATE_ONLY_LINES_SAMPLES]])]


# Lint 14aj: shattered_prose (#1583). Stage 2 joins an entry's source
# paragraphs with '\t'; where those paragraphs were one per printed line (a
# PDF the converter did not fold, a docx table cell of line paragraphs), stage
# 6's L2 bullet fallback and the L3 overflow writer split on '\t' and print
# each printed line as its own bullet, broken mid-sentence. What reads as
# shattered is stage 6's own test (`stage6.parsing._is_shattered`), which it
# uses to fold those parts back (`_refold_shattered`). Folding mends a
# single-column paragraph, but where the printed lines ran across a
# multi-column row, each line also carries a neighbouring column's words, and
# the folded paragraph keeps them mid-sentence. So the lint reports both: the
# parts still rendered one per paragraph, and a folded paragraph that still
# carries a neighbouring column's dates.
#: Parts that must each be a whole rendered paragraph. Exact equality keeps
#: field-rendered rows, 5c/5d rewrites and folded paragraphs out.
SHATTERED_MIN_RENDERED = 3
SHATTERED_EXCERPT_CHARS = 60
SHATTERED_EXCERPT_PARTS = 2
#: A dates column printed at the end of a line that is not the entry's last
#: ('..., 2015-2023', '2020 – Present'): the row's dates, spliced into the
#: sentence that runs on in the next line.
_COLUMN_DATE_RANGE_END_RE = re.compile(
    r"(?:19|20)\d{2}\s*[-–—]\s*(?:(?:19|20)\d{2}|present|current)$", re.IGNORECASE)
#: A year column opening the entry's first line ahead of a capitalised title
#: column ('2007 Clinical ...'): the row's year, spliced into the paragraph.
_COLUMN_YEAR_START_RE = re.compile(r"(?:19|20)\d{2}\s+[A-Z]")


def _spliced_column_date(parts: list[str]) -> bool:
    """Whether a printed line carries a neighbouring column's date, which a
    fold leaves inside the paragraph. ponytail: reads dates only; a role or
    place column without a date is not seen (none seen on the 15 YUY-SP
    records, every one of which carries a date). Ceiling: a paragraph whose
    own heading line ends in its dates and whose prose then folds reads as
    spliced (none seen over the 272 runs of YUY-SP)."""
    return bool(_COLUMN_YEAR_START_RE.match(parts[0])) or any(
        _COLUMN_DATE_RANGE_END_RE.search(part) for part in parts[:-1])


def _shattered_render(parts: list[str], paragraphs: set[str]) -> str:
    """What is still wrong with a shattered entry's render, or '' when it
    rendered as whole paragraphs with no spliced column."""
    rendered = sum(part in paragraphs for part in parts)
    if rendered >= SHATTERED_MIN_RENDERED:
        mid = sum(_mid_sentence_joins(parts))
        return (f"{rendered} of {len(parts)} printed lines render as separate paragraphs, "
                f"{mid} break mid-sentence")
    folded = [part for part in _refold_shattered(parts) if part not in parts]
    if _spliced_column_date(parts) and any(part in paragraphs for part in folded):
        return (f"{len(parts)} printed lines fold back, but a line carries a neighbouring "
                f"column's dates, so the columns are still interleaved")
    return ""


def lint_shattered_prose(stage4: dict, blocks: list[tuple[str, str]]) -> list[dict]:
    """A stage-4 entry whose '\t' parts break mid-sentence and either render
    as separate whole paragraphs (one source paragraph printed one bullet per
    printed line) or fold into a paragraph that still carries a neighbouring
    column's dates (#1583: IZABPD L2/L3, RLADNC L3). WARN, one per entry."""
    paragraphs = {" ".join(text.split()) for kind, text in blocks if kind == "p"}
    findings = []
    for entry in _fields_entries(stage4):
        parts = [" ".join(p.split()) for p in entry.text.split("\t") if p.strip()]
        if not _is_shattered(parts):
            continue
        wrong = _shattered_render(parts, paragraphs)
        if wrong:
            findings.append(_finding(
                "shattered_prose", "WARN", f"entry {entry.element_idx} ({entry.code}): {wrong}",
                [part[:SHATTERED_EXCERPT_CHARS] for part in parts[:SHATTERED_EXCERPT_PARTS]]))
    return findings


# Lints 14f/14g: text that is not CV content reaching the delivered document
# (#1233, #1224). Neither one has a benign form, so both WARN on a single hit
# and carry no threshold: a threshold would only hide the first occurrence.
#
# Both read the same rendered blocks `lint_pipe_leaks` does. `_table_lines`
# lists every cell of a row and then the row joined by `TABLE_ROW_JOINER`, so a
# leaked cell appears twice in a table block; splitting on it and dropping the
# repeat counts each cell once.
OUTPUT_LEAK_EXCERPT_CHARS = 100
OUTPUT_LEAK_EVIDENCE_LIMIT = 5

# A quoted Python/JSON string literal, escapes allowed.
_QUOTED_LITERAL = r"""(?:'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")"""

# What `str()` of a dict or list prints. The dict key is an identifier-shaped
# quoted name followed by a colon (`{'start_date': ...`); the list opens on a
# quoted string and continues or closes (`['a', ...`, `["it's"]`). A list whose
# first string holds an apostrophe prints with double quotes, so both quote
# styles count. Tuples and bare numeric lists are not covered: nothing in the
# corpus renders them, and `('` / `[1, 2]` are common in real citations.
_PYTHON_REPR_RES = (
    re.compile(r"""\{\s*(?:'[A-Za-z_][\w ]{0,40}'|"[A-Za-z_][\w ]{0,40}")\s*:"""),
    re.compile(r"\[\s*" + _QUOTED_LITERAL + r"\s*[,\]]"),
)

# Chat-assistant meta text. Each phrase is specific to a model talking to its
# user, not to a person writing a CV: the bare forms ("I can't", "please
# provide", "as an AI") are not enough on their own -- a publication title can
# open "I can't" or say "ChatGPT as an AI assistant in ...", the WCM template
# itself says "please provide Visa type", and an AI researcher's CV says "as an
# AI researcher". "As an AI language model" counts only in the model's own
# first-person form ("..., I cannot ..."). The first and sixth below are the
# two MYAXRH printed (stage 4.5 called the model with an empty CV context); the
# rest are the standard refusal and request-for-input openers, with no corpus
# hit of their own.
# ponytail: a phrase list. Ceiling: a refusal worded outside these openers
# passes. Upgrade path: the artifact-side check #1224 names (stage 4.5 with
# `context_used.entry_count == 0` and `generation_method == "llm_generated"`),
# which needs no wording at all.
_REFUSAL_VERBS = (r"(?:access|provide|generate|write|create|summari[sz]e|"
                  r"assist|complete|fulfill)")
_LLM_REFUSAL_RES = (
    re.compile(r"\bI (?:do not|don['’]t) have access to\b", re.IGNORECASE),
    re.compile(r"\bI(?: am|['’]m) (?:unable|not able) to " + _REFUSAL_VERBS
               + r"\b", re.IGNORECASE),
    re.compile(r"\bI (?:cannot|can['’]t|can not) " + _REFUSAL_VERBS + r"\b",
               re.IGNORECASE),
    re.compile(r"\bas an AI (?:language model|assistant),?\s+I\b"
               r"|\bas an AI,\s+I\b", re.IGNORECASE),
    re.compile(r"\bI(?:['’]m| am) sorry,? but\b|\bI apologi[sz]e,? but\b",
               re.IGNORECASE),
    re.compile(r"\bCV CONTEXT\b[^.\n]{0,40}\b(?:empty|blank|missing)\b",
               re.IGNORECASE),
    re.compile(r"\bplease provide the (?:actual |complete |full |original )?"
               r"(?:CV|curriculum vitae|resume)\b", re.IGNORECASE),
    re.compile(r"\b(?:included|provided|attached|shared) (?:in|with) your "
               r"(?:message|request|prompt)\b", re.IGNORECASE),
    re.compile(r"\bI(?:['’]ll| will) be (?:happy|glad) to "
               r"(?:draft|write|help|generate|create|assist)\b", re.IGNORECASE),
)


def _distinct_segments(text: object) -> list[str]:
    """The non-empty ' | '-separated pieces of a block's lines, in order, each
    once -- so a table row's joined line repeats nothing its cell lines said."""
    pieces = (piece.strip()
              for line in str(text or "").split("\n")
              for piece in line.split(TABLE_ROW_JOINER))
    return list(dict.fromkeys(piece for piece in pieces if piece))


def _pattern_excerpts(blocks: list[tuple[str, str]],
                      patterns: tuple[re.Pattern, ...]) -> list[str]:
    """One excerpt per distinct matched text, in document order: the next
    `OUTPUT_LEAK_EXCERPT_CHARS` characters from the earliest match in a line or
    table cell, deduplicated per block, so two cells that print the same repr
    after different leading text share one excerpt. The Appendix is scanned
    too: a leak there is as wrong on the page as one in a section."""
    excerpts: list[str] = []
    for _, text in blocks:
        hits: dict[str, None] = {}
        for segment in _distinct_segments(text):
            matches = [m for m in (p.search(segment) for p in patterns) if m]
            if matches:
                start = min(m.start() for m in matches)
                hits[segment[start:start + OUTPUT_LEAK_EXCERPT_CHARS]] = None
        excerpts.extend(hits)
    return excerpts


def lint_python_repr_in_output(blocks: list[tuple[str, str]]) -> list[dict]:
    """A Python dict or list repr rendered as document text (#1233). A date
    field arrived as `{'start_date': ..., 'end_date': ...}` and a renderer
    that expected a string called `str()` on it; `<year>-{'start_date': ...}`
    reached four IPXFBA CVs' board-certification and invited-talk rows with no
    doctor finding. WARN on any hit."""
    leaks = _pattern_excerpts(blocks, _PYTHON_REPR_RES)
    if not leaks:
        return []
    return [_finding(
        "python_repr_in_output", "WARN",
        f"{len(leaks)} distinct Python dict/list repr text(s) in the output "
        "-- a structured field was written with str() instead of being "
        "formatted",
        leaks[:OUTPUT_LEAK_EVIDENCE_LIMIT])]


def lint_llm_refusal_in_output(blocks: list[tuple[str, str]]) -> list[dict]:
    """Model refusal or request-for-input text rendered as document text
    (#1224). Stage 4.5 called the model with an empty CV context and the reply
    ("I don't have access to specific CV details ...") became the Research
    Activities paragraph of MYAXRH; no lint saw it. WARN on any hit."""
    refusals = _pattern_excerpts(blocks, _LLM_REFUSAL_RES)
    if not refusals:
        return []
    return [_finding(
        "llm_refusal_in_output", "WARN",
        f"{len(refusals)} distinct language-model refusal or "
        "request-for-input text(s) rendered in the output",
        refusals[:OUTPUT_LEAK_EVIDENCE_LIMIT])]


# Lint 14n, owner_missing_from_citation, and its sibling etal_added (#1259):
# each publication read against its OWN rendered bibliography line. Stage 5d's
# prompt cuts an author list to "first 6 authors, et al.", and the #1292 owner
# restore declines whenever stage 4's author list is damaged, so the CV owner
# disappears from their own citation; the co-authors after the sixth go on
# every cut list. The whole-page probes above cannot see either, because the
# owner's name is on every other line: batch EBYSBC (2026-10-02) carried 20
# owner-cut citations on 14 CVs and about 150 co-author cuts on 27, and
# nothing fired.

#: The taxonomy letter of a publication, and of the output section stage 6
#: prints every publication under (`_SECTION_HEADING_PREFIXES`).
_BIBLIOGRAPHY_LETTER = "S"

#: A matching token: 3+ letters or digits, so a year, a volume and a page
#: range count and an author's initials do not.
_CITATION_TOKEN_RE = re.compile(r"[^\W_]{3,}")

#: A rendered line and a publication entry pair when they share at least
#: CITATION_MATCH_MIN_TOKENS tokens and those are at least
#: CITATION_MATCH_MIN_SHARE of the line's own: the line reformats the source
#: citation, so nearly every token it prints is the source's (a PubMed
#: rebuild adds a few). The floor keeps a numbered line that is a year and
#: little else from pairing with every citation of that year. On the 63-run
#: EBYSBC/s7ab/pilot farm rendered from origin/dev c3d87c5f, 8,870 of 8,998
#: publication entries pair; for a share anywhere from 0.5 to 0.7 and a floor
#: from 2 to 6, the 112 owner findings change by at most one and the 706
#: etal_added findings by at most two.
CITATION_MATCH_MIN_TOKENS = 4
CITATION_MATCH_MIN_SHARE = 0.6

#: A surname word this long still counts as shown one letter off: a PubMed
#: rebuild prints PubMed's spelling of the owner's name (NDXXAD: a letter
#: doubled), which is the owner, not their absence.
OWNER_SPELLING_TOLERANCE_MIN_CHARS = 6

#: An "et al." that closes an author list. "et al.," does not: a source that
#: elides the middle of its list goes on after it ("A, B, et al., Owner X").
_ET_AL_CLOSE_RE = re.compile(r"\bet\s+al\b(?!\.?\s*,)", re.IGNORECASE)

#: A source that elides authors itself: "et al.", "et.al.", "and colleagues",
#: "and col.", or an ellipsis. A rendered "et al." then reproduces it.
_SOURCE_ELISION_RE = re.compile(
    r"\bet\.?\s*al\b|\band\s+col(?:l(?:eagues)?)?\b|\u2026|\.\.\.", re.IGNORECASE)

#: A talk the source says was given with others ("co-presented with",
#: "co-presenter"): the owner presented it whether or not the line names them.
_CO_PRESENTED_RE = re.compile(r"\bco-?\s?present(?:ed|er|ers|ing)?\b", re.IGNORECASE)

#: Contact data a source line can carry. The owner's surname inside an email
#: address does not credit them (MRJDWE).
_EMAIL_OR_URL_RE = re.compile(r"\S+@\S+|\bhttps?://\S+|\bwww\.\S+", re.IGNORECASE)

#: Characters of the rendered line quoted as evidence.
CITATION_EVIDENCE_CHARS = 160

#: The stage-4 fields `RenderedCitation` carries by name; every other text
#: field goes into its `other_fields`.
_CITATION_OWN_FIELDS = frozenset({"authors", "title", "url"})


class RenderedCitation(NamedTuple):
    """One publication entry and the bibliography line it rendered as, read
    once at the artifact boundary (§8.1). `line` is the accepted-changes
    text -- `docx_body_blocks` keeps `w:ins` and drops `w:delText` -- with
    its citation number removed. `authors`, `title` and `url` are stage 4's
    own values, or '' when absent or not text; `other_fields` joins its
    other text fields (journal, venue, publisher), which the line may print
    in words a title shares."""
    element_idx: object
    code: str
    source: str
    authors: str
    line: str
    title: str = ""
    url: str = ""
    other_fields: str = ""


def _bibliography_lines(blocks: list[tuple[str, str]]) -> list[str]:
    """The numbered paragraphs under the BIBLIOGRAPHY heading, numbers
    removed: stage 6 prints each publication as one ("12. Author A, ...").
    The Appendix's numbered verbatim entries are not citations it wrote. The
    source-heading note stage 6 adds after a citation (#1573) is removed too:
    it is not the citation, and its words would keep a short source from pairing."""
    lines: list[str] = []
    letter = None
    for kind, text in blocks:
        if kind != "p":
            continue
        if _output_section_header(text):
            letter = _section_letter(text) or letter
        elif letter == _BIBLIOGRAPHY_LETTER and _NUMBERED_LINE_RE.match(text):
            line = _NUMBERED_LINE_RE.sub("", text, count=1).strip()
            lines.append(SOURCE_HEADING_NOTE_RE.sub("", line))
    return lines


def _citation_tokens(text: str) -> frozenset[str]:
    return frozenset(_CITATION_TOKEN_RE.findall(norm(text)))


def _pair_lines(sources: list[frozenset[str]],
                lines: list[frozenset[str]]) -> dict[int, int]:
    """Source index -> line index, one to one. Every pair over both
    thresholds is ranked by its Dice overlap (shared tokens over both sizes,
    so of an abstract and the paper that followed it, each keeps its own
    line) and taken best first; ties go to the earlier source and line."""
    ranked = []
    for i, source in enumerate(sources):
        for j, line in enumerate(lines):
            shared = len(source & line)
            if (shared >= CITATION_MATCH_MIN_TOKENS
                    and shared >= CITATION_MATCH_MIN_SHARE * len(line)):
                ranked.append((-2 * shared / (len(source) + len(line)), i, j))
    pairs: dict[int, int] = {}
    taken: set[int] = set()
    for _, i, j in sorted(ranked):
        if i not in pairs and j not in taken:
            pairs[i] = j
            taken.add(j)
    return pairs


def _rendered_citations(stage4: dict,
                        blocks: list[tuple[str, str]]) -> list[RenderedCitation]:
    """Every stage-4 publication paired with its bibliography line. One that
    pairs with no line (routed elsewhere, dropped as a duplicate, superseded)
    is not judged: whether it rendered at all is classified_unrendered's
    question."""
    entries = [e for e in stage4.get("entries", [])
               if str(e.get("taxonomy_code") or "").startswith(_BIBLIOGRAPHY_LETTER)]
    lines = _bibliography_lines(blocks)
    pairs = _pair_lines([_citation_tokens(str(e.get("text") or "")) for e in entries],
                        [_citation_tokens(line) for line in lines])
    citations = []
    for i, entry in enumerate(entries):
        if i not in pairs:
            continue
        fields = entry.get("extracted_fields")
        if not isinstance(fields, Mapping):
            fields = {}
        text_fields = {key: value for key, value in fields.items() if isinstance(value, str)}
        citations.append(RenderedCitation(
            entry.get("element_idx_start"), str(entry.get("taxonomy_code")),
            str(entry.get("text") or ""), text_fields.get("authors", ""),
            lines[pairs[i]], text_fields.get("title", ""), text_fields.get("url", ""),
            " ".join(value for key, value in text_fields.items()
                     if key not in _CITATION_OWN_FIELDS)))
    return citations


def _one_edit_apart(a: str, b: str) -> bool:
    """Whether two different words are one substitution, insertion or
    deletion apart."""
    if len(a) > len(b):
        a, b = b, a
    if a == b or len(b) - len(a) > 1:
        return False
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1:] == b[i + 1:]
    return a[i:] == b[i + 1:]


def _names_owner(text: str, owner: frozenset[str]) -> bool:
    """Whether `text` holds a word of the owner's surname, exactly."""
    return bool(owner & set(_NAME_WORD_RE.findall(norm(text))))


def _shows_owner(text: str, owner: frozenset[str]) -> bool:
    """`_names_owner`, or a word one letter off a long surname word
    (OWNER_SPELLING_TOLERANCE_MIN_CHARS). Lenient on the rendered side only:
    the lint fires when the source credits the owner exactly and the line
    shows no form of them."""
    words = set(_NAME_WORD_RE.findall(norm(text)))
    return bool(owner & words) or any(
        _one_edit_apart(word, name)
        for name in owner if len(name) >= OWNER_SPELLING_TOLERANCE_MIN_CHARS
        for word in words)


def _author_list_end(line: str) -> int | None:
    """Where an "et al." closes the line's author list, or None. One after a
    "." is not in the author list -- a Vancouver author list holds no ".",
    and "In: Editor A, et al. eds." follows the title -- the same rule
    `_restore_stage5d_authors` applies to this text."""
    match = _ET_AL_CLOSE_RE.search(line)
    if match is None or "." in line[:match.start()]:
        return None
    return match.start()


def _owner_credit(citation: RenderedCitation, owner: frozenset[str]) -> str | None:
    """How the source credits the CV owner with this publication, or None:
    stage 4's author list, else the source text (a credit such as "(including
    X)" that stage 4 left out of `authors`, or a list it damaged), else a talk
    the source says was co-presented."""
    if _names_owner(citation.authors, owner):
        return "stage 4's author list names the CV owner"
    if _names_owner(_EMAIL_OR_URL_RE.sub(" ", citation.source), owner):
        return "the source citation names the CV owner"
    if _CO_PRESENTED_RE.search(citation.source):
        return "the source says the CV owner co-presented this talk"
    return None


def _owner_missing_message(citation: RenderedCitation,
                           owner: frozenset[str]) -> str | None:
    """The finding's message when the source credits the owner and the
    rendered author list does not show them, else None. Only the author list
    is read when an "et al." closes it, so a name left in a trailing note
    ("Presented by X") does not count as an author."""
    credit = _owner_credit(citation, owner)
    end = _author_list_end(citation.line)
    if credit is None or _shows_owner(citation.line[:end], owner):
        return None
    cut = "" if end is None else " (its author list is cut to 'et al.')"
    return (f"entry {citation.element_idx} ({citation.code}): {credit}, but the "
            f"rendered citation does not name them{cut}")


def lint_owner_missing_from_citation(stage4: dict,
                                     blocks: list[tuple[str, str]]) -> list[dict]:
    """One WARN per publication whose source credits the CV owner
    (`_owner_credit`) and whose own rendered bibliography line does not name
    them (#1259). The owner is `cv_owner.last_name`; with none, nothing is
    judged -- owner_contact_missing reports that run."""
    owner = _owner_surname_words(stage4)
    if not owner:
        return []
    findings = []
    for citation in _rendered_citations(stage4, blocks):
        message = _owner_missing_message(citation, owner)
        if message is not None:
            findings.append(_finding(
                "owner_missing_from_citation", "WARN", message,
                [citation.line[:CITATION_EVIDENCE_CHARS]]))
    return findings


def lint_etal_added(stage4: dict, blocks: list[tuple[str, str]]) -> list[dict]:
    """One WARN per rendered citation whose author list ends in "et al."
    (`_author_list_end`) where the source text elides no author
    (`_SOURCE_ELISION_RE`): co-authors cut, the stage 5d "first 6" rule (#1259).
    A citation that also lost the owner is owner_missing_from_citation's
    WARN, not reported again here. WARN since #1404 took the rule out of the
    5d prompt: on the 9 EOAHMI runs built after it (dev-248) the lint fires
    0 times, so a hit now is lost co-authors, not the old systemic cut
    (X6-cite in doctor/PRECISION.md)."""
    owner = _owner_surname_words(stage4)
    findings = []
    for citation in _rendered_citations(stage4, blocks):
        end = _author_list_end(citation.line)
        if (end is None or _SOURCE_ELISION_RE.search(citation.source)
                or (owner and _owner_missing_message(citation, owner))):
            continue
        kept = len([name for name in citation.line[:end].split(",") if name.strip()])
        findings.append(_finding(
            "etal_added", "WARN",
            f"entry {citation.element_idx} ({citation.code}): the rendered "
            f"citation keeps {kept} author(s) and then 'et al.', where the "
            f"source elides no author",
            [citation.line[:CITATION_EVIDENCE_CHARS]]))
    return findings


# Lint 14ah, owner_attribution (#1573; #1251 records that it was missing):
# another person's content rendered as the CV owner's. Batch YUYVIG
# (2026-10-08) verified it on 4 of 37 CVs and the doctor caught none of the
# HIGH instances: papers by other groups listed under an acknowledgements
# line, rendered as the owner's publications (ECXGAT 2156-2204), and the
# applicants of a grant-review panel and a laboratory's technical staff,
# rendered as the owner's past mentees (ECXGAT 1293-1299, IZIXVF 284-298).
# Three shapes, all read off stage 4; the first also needs the bibliography
# line each publication rendered as, so it judges only what rendered there.
# The third (#1251, pilot JFBPNC 569-582): a student's awards and program
# places, under a students heading, coded H, K5 and K4 and rendered as the
# owner's honors and teaching.

OWNER_ATTRIBUTION_SHAPE_UNCREDITED = "citation_without_owner"
OWNER_ATTRIBUTION_SHAPE_NOT_MENTEES = "mentee_under_non_mentee_heading"

#: Publication codes left unjudged: S0 holds profile links and metrics, and
#: S9 (other media) holds interviews and news items, whose `authors` stage 4
#: fills with the reporter (ECXGAT: about 60 of them).
OWNER_ATTRIBUTION_SKIPPED_CODES = frozenset({"S0", "S9"})

#: A source credited to a group, a consortium or a committee: the owner may
#: be a member the author list does not print (a site PI of a trial group).
_GROUP_CREDIT_RE = re.compile(
    r"\b(?:(?:work\s?)?group|consortium|investigators|collaborat\w*|network|committee"
    r"|society|association|task\s+force|working)\b", re.IGNORECASE)
#: An author list naming an agency, an academy or no one: a report the owner
#: contributed to. Read in `authors` only, since a title or a journal names
#: these words too (ECXGAT 2168's title names an institute).
_CORPORATE_AUTHOR_RE = re.compile(
    r"\b(?:anonymous|department|office|national|academ(?:y|ies)|centers?|program(?:me)?"
    r"|institutes?|editors?)\b", re.IGNORECASE)

#: A heading or lead line saying that what follows is other people's work
#: about or crediting the owner: an acknowledgements list (ECXGAT 2154).
_ACKNOWLEDGED_CONTEXT_RE = re.compile(r"acknowledg|\bcit(?:ed|ing)\b", re.IGNORECASE)

#: The mentee codes (N3 all, N3A current, N3B past).
MENTEE_CODES = frozenset({"N3", "N3A", "N3B"})

#: A heading or lead line naming people the owner reviewed or employed, not
#: trained: a grant-review panel's applicants, a lab's technical staff.
_NON_MENTEE_CONTEXT_RE = re.compile(
    r"\breview(?:s|er|ers|ing)?\b|\bapplicants?\b|\bpanels?\b|\bstaff\b"
    r"|\btechnicians?\b|\blab(?:oratory)?\s+managers?\b", re.IGNORECASE)
#: Words that name trainees. A heading with one of them is a mentee heading,
#: whatever else it names ('Postdoctoral fellows and staff'), and so is a
#: thesis or dissertation review, which section_consistency files as N3A/N3B.
_MENTEE_CONTEXT_RE = re.compile(
    r"student|fellow|trainee|mentee|post-?doc|resident|scholar|advisee|thes[ie]s"
    r"|dissertation|supervis", re.IGNORECASE)

OWNER_ATTRIBUTION_SHAPE_MENTEE_OUTPUT = "owner_code_under_mentee_heading"

#: Codes that state something of the CV owner's own: an honour (H), a
#: membership (I), a position (D1-D3). Under a heading naming students or
#: mentees they are the mentee's (#1251: JFBPNC 569-582, a student's awards
#: coded H and rendered in the owner's honors table).
OWNER_ONLY_CODES = frozenset({"H", "I", "D1", "D2", "D3"})
#: Teaching codes, judged only under a heading that also names
#: accomplishments: there they are a student's program places (JFBPNC 574
#: and 575, coded K5 and K4), elsewhere the owner's own teaching of students.
ACCOMPLISHMENT_CODES = frozenset({"K1", "K2", "K3", "K4", "K5"})
#: The codes that put an entry on the mentoring side: the mentee codes and
#: N4, mentee outputs.
MENTORING_CODES = MENTEE_CODES | {"N4"}

#: A heading naming the people the owner trains (#1251's regex).
_MENTEE_HEADING_RE = re.compile(
    r"\b(?:students?|mentees?|trainees?|advisees?|fellows\s+mentored)\b", re.IGNORECASE)
#: The same people in the plural: a heading listing them, not one saying
#: what the owner won as a student ('Student/Trainee Awards', web210 148-162).
_MENTEE_PLURAL_HEADING_RE = re.compile(
    r"\b(?:students|mentees|trainees|advisees|fellows\s+mentored)\b", re.IGNORECASE)
_ACCOMPLISHMENT_HEADING_RE = re.compile(r"\b(?:accomplishments?|awards?|achievements?)\b",
                                        re.IGNORECASE)

#: Entries a finding names in its evidence, and characters of each quoted.
OWNER_ATTRIBUTION_EVIDENCE_LIMIT = 3
OWNER_ATTRIBUTION_EVIDENCE_CHARS = 80


class _AttributionEntry(NamedTuple):
    """The stage-4 fields this lint reads off one entry, taken once."""
    element_idx: object
    code: str
    text: str
    heading: tuple[str, ...]


def _attribution_entries(stage4: dict) -> list[_AttributionEntry]:
    """The entries with a position, in source order."""
    positioned = []
    for raw in stage4.get("entries", []):
        position = _entry_position(raw)
        if position is None:
            continue
        hierarchy = raw.get("hierarchy")
        positioned.append((position, _AttributionEntry(
            raw.get("element_idx_start"), str(raw.get("taxonomy_code") or ""),
            str(raw.get("text") or "").strip(),
            tuple(str(h) for h in hierarchy) if isinstance(hierarchy, list) else ())))
    return [entry for _, entry in sorted(positioned, key=lambda pair: pair[0])]


def _is_attribution_lead(entry: _AttributionEntry) -> bool:
    """A line that heads the entries after it: undated, short, no list item,
    and no mentee itself. On a run whose headings stage 1b lost (ECXGAT
    placed none), this is where a heading survives."""
    return (entry.code not in MENTEE_CODES and not _FOUR_DIGIT_YEAR_RE.search(entry.text)
            and len(entry.text.split()) <= GROUP_LEAD_MAX_WORDS
            and not _GROUP_ENUMERATED_RE.match(entry.text))


def _attribution_contexts(entries: list[_AttributionEntry]) -> dict[object, tuple[str, str]]:
    """element_idx_start -> (leaf heading, the nearest lead line above it
    under the same heading path, or '')."""
    contexts: dict[object, tuple[str, str]] = {}
    lead: dict[tuple[str, ...], str] = {}
    for entry in entries:
        contexts.setdefault(entry.element_idx,
                            (entry.heading[-1] if entry.heading else "", lead.get(entry.heading, "")))
        if _is_attribution_lead(entry):
            lead[entry.heading] = entry.text
    return contexts


def _non_mentee_context(leaf: str, lead: str) -> str | None:
    """The heading or lead line naming reviewers or staff that a mentee
    entry sits under, or None. A leaf heading that names trainees settles it."""
    for context in (leaf, lead):
        if _MENTEE_CONTEXT_RE.search(context):
            return None
        if _NON_MENTEE_CONTEXT_RE.search(context):
            return context
    return None


def _evidence_lines(items: list[tuple[object, str, str]]) -> list[str]:
    return [f"entry {idx} ({code}): {text[:OWNER_ATTRIBUTION_EVIDENCE_CHARS]}"
            for idx, code, text in items[:OWNER_ATTRIBUTION_EVIDENCE_LIMIT]]


def _uncredited_runs(stage4: dict, blocks: list[tuple[str, str]],
                     owner: frozenset[str]) -> list[list[RenderedCitation]]:
    """Runs of rendered publications whose author list and source never name
    the owner (`_owner_credit`; in the source, not even one letter off a long
    surname, `_shows_owner`: EQADVR 147 misspells it), unbroken by one that
    does. A citation with no stage-4 authors, a skipped code, or a group or
    corporate credit is not judged and breaks no run. One whose source elides authors may hide the owner, so it
    joins a run but cannot start a finding: a run of only those is dropped."""
    runs: list[list[RenderedCitation]] = [[]]
    for citation in _rendered_citations(stage4, blocks):
        if (citation.code in OWNER_ATTRIBUTION_SKIPPED_CODES or not citation.authors.strip()
                or _CORPORATE_AUTHOR_RE.search(citation.authors)
                or _GROUP_CREDIT_RE.search(citation.source)):
            continue
        if (_owner_credit(citation, owner) is not None
                or _shows_owner(_EMAIL_OR_URL_RE.sub(" ", citation.source), owner)):
            runs.append([])
        else:
            runs[-1].append(citation)
    return [run for run in runs
            if any(not _SOURCE_ELISION_RE.search(c.source) for c in run)]


def _uncredited_finding(run: list[RenderedCitation],
                        contexts: dict[object, tuple[str, str]]) -> tuple[str, str, list[str]]:
    """(severity, message, evidence) of one run: WARN when a run sits under an acknowledgements heading or lead line,
    the verified shape; INFO otherwise, where most hits are the owner's own
    group-authored papers (doctor/PRECISION.md, YUY-OA)."""
    acknowledged = next((context for c in run for context in contexts.get(c.element_idx, ())
                         if _ACKNOWLEDGED_CONTEXT_RE.search(context)), None)
    codes = ", ".join(sorted({c.code for c in run}))
    where = f" under '{acknowledged}'" if acknowledged else ""
    return (
        "WARN" if acknowledged else "INFO",
        f"{OWNER_ATTRIBUTION_SHAPE_UNCREDITED}: {len(run)} publication(s) rendered in the "
        f"bibliography, entries {run[0].element_idx}-{run[-1].element_idx} ({codes}){where}, "
        f"whose author list and source never name the CV owner",
        _evidence_lines([(c.element_idx, c.code, c.line) for c in run]))


def _non_mentee_findings(entries: list[_AttributionEntry],
                         contexts: dict[object, tuple[str, str]]) -> list[tuple[str, str, list[str]]]:
    """(severity, message, evidence): one WARN per heading or lead line naming reviewers or staff that has
    mentee entries under it."""
    groups: dict[str, list[_AttributionEntry]] = defaultdict(list)
    for entry in entries:
        context = (_non_mentee_context(*contexts[entry.element_idx])
                   if entry.code in MENTEE_CODES else None)
        if context is not None:
            groups[context].append(entry)
    return [(
        "WARN",
        f"{OWNER_ATTRIBUTION_SHAPE_NOT_MENTEES}: {len(members)} entr"
        f"{'y' if len(members) == 1 else 'ies'} coded "
        f"{', '.join(sorted({e.code for e in members}))} as the CV owner's mentees "
        f"under '{context}', which names reviewers or staff, not trainees",
        _evidence_lines([(e.element_idx, e.code, e.text) for e in members]))
        for context, members in groups.items()]


def _mentee_heading(heading: tuple[str, ...]) -> str | None:
    """The deepest heading on the path naming students or mentees, or None."""
    return next((h for h in reversed(heading) if _MENTEE_HEADING_RE.search(h)), None)


def _coded_as_owners(entry: _AttributionEntry) -> bool:
    """An honour, membership or position, or a teaching code under a heading
    naming accomplishments: content the owner's own sections render."""
    return entry.code in OWNER_ONLY_CODES or (
        entry.code in ACCOMPLISHMENT_CODES
        and any(_ACCOMPLISHMENT_HEADING_RE.search(h) for h in entry.heading))


def _lists_mentees(heading: tuple[str, ...], mentored: set[tuple[str, ...]]) -> bool:
    """A path naming mentees in the plural, or one with a mentoring-coded
    entry of its own (JFBPNC's singular 'STUDENT ACCOMPLISHMENTS' holds the
    N3B lines naming each student)."""
    return heading in mentored or any(_MENTEE_PLURAL_HEADING_RE.search(h) for h in heading)


def _mentee_output_findings(entries: list[_AttributionEntry]) -> list[tuple[str, str, list[str]]]:
    """(severity, message, evidence): one WARN per heading path naming
    students or mentees that has entries coded as the owner's under it
    (#1251), with the count per code."""
    mentored = {entry.heading for entry in entries if entry.code in MENTORING_CODES}
    groups: dict[tuple[str, ...], list[_AttributionEntry]] = defaultdict(list)
    for entry in entries:
        if (_mentee_heading(entry.heading) is not None and _coded_as_owners(entry)
                and _lists_mentees(entry.heading, mentored)):
            groups[entry.heading].append(entry)
    return [(
        "WARN",
        f"{OWNER_ATTRIBUTION_SHAPE_MENTEE_OUTPUT}: {len(members)} entr"
        f"{'y' if len(members) == 1 else 'ies'} coded "
        f"{', '.join(f'{n} {code}' for code, n in sorted(Counter(e.code for e in members).items()))} "
        f"as the CV owner's under '{_mentee_heading(heading)}', which names students or mentees",
        _evidence_lines([(e.element_idx, e.code, e.text) for e in members]))
        for heading, members in groups.items()]


def lint_owner_attribution(stage4: dict, blocks: list[tuple[str, str]]) -> list[dict]:
    """Other people's content rendered as the CV owner's (#1573): a run of
    bibliography publications that never credit the owner, mentee entries
    under a heading naming reviewers or staff, and a mentee's awards or
    positions coded as the owner's under a heading naming students or
    mentees (#1251). A trainee's award under a publications or residency
    research heading (ULHCAP-01, KDAZOM 608) and a host's title read as the
    owner's role (DYLJXC-03) are not reached yet."""
    entries = _attribution_entries(stage4)
    contexts = _attribution_contexts(entries)
    shown = _non_mentee_findings(entries, contexts) + _mentee_output_findings(entries)
    owner = _owner_surname_words(stage4)
    if owner:
        shown += [_uncredited_finding(run, contexts)
                  for run in _uncredited_runs(stage4, blocks, owner)]
    return [_finding("owner_attribution", severity, message, evidence)
            for severity, message, evidence in shown]


# Lint 14n's third sibling, citation_field_dropped (X6 KJJVVO-10, UXBHHF-20):
# a stage-4 field that identifies the item and that its rendered citation
# leaves out. Stage 5d rewrites every non-PubMed citation from stage 4's
# fields, and nothing checks that the identifying ones survive: KJJVVO 60, an
# untitled bulletin item whose descriptive sentence stage 4 filed as its
# title, rendered as the bulletin's name, date and pages alone; UXBHHF 269, a
# webinar, rendered without the link stage 4 kept, while its two sibling
# webinars kept theirs; VPMMFM 410 and 412, abstracts whose source elides
# the middle of the author list, rendered as complete two-author lists.
CITATION_SHAPE_TITLE_DROPPED = "title_dropped"
CITATION_SHAPE_URL_DROPPED = "url_dropped"
CITATION_SHAPE_ELISION_DROPPED = "elision_dropped"

#: A title word: four or more letters, so initials, "and" and "of" do not
#: count, and a title made of them is not judged.
_TITLE_WORD_RE = re.compile(r"[^\W\d_]{4,}")

#: The fewest title words, after removing the words the entry's other fields
#: also hold, for a title the lint judges. Below it a line could miss every
#: one by rewording.
CITATION_TITLE_MIN_WORDS = 3

#: Another bibliography line holding at least this share of the title's
#: words prints the title: the entry paired with the wrong line, and the
#: title is on the page.
CITATION_TITLE_ELSEWHERE_SHARE = 0.5

#: A URL's host, with or without its scheme and "www.": dotted labels ending
#: in a letter-only top-level label, so a bare DOI ("10.1101/...") and free
#: text in the url field ("interview link here") are not hosts.
_URL_HOST_RE = re.compile(
    r"^(?:https?://)?(?:www\d?\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})(?=[/:?#]|$)")

#: A rendered line that names a DOI or PMID, or gives a journal's year;
#: volume: pages ("2011;8:e19"), already says where to find the item, so a
#: URL it leaves out is redundant (a publisher page for a DOI'd preprint,
#: an article's landing page).
_CITATION_LOCATOR_RE = re.compile(
    r"\bdoi\b|\bpmid\b|\b\d{4}\s*;\s*\d+\s*(?:\([^)]*\))?\s*:", re.IGNORECASE)

#: A DOI resolver's host: a url there is a DOI, which stage 5d prints as one.
_DOI_HOST_WORD = "doi.org"

#: A rendered line naming a PMID or DOI: stage 5 rebuilt it from PubMed or
#: Crossref, whose author list is the whole one, so an elision the source
#: wrote is rightly gone.
_CITATION_REBUILT_RE = re.compile(r"\bdoi\b|\bpmid\b", re.IGNORECASE)

#: The title's first words, as a phrase, mark where the source's author
#: list ends: an elision after them is in the venue ("AMIA ... Symposium")
#: or in a second citation fused onto the entry, not in the author list.
CITATION_TITLE_LEAD_WORDS = 3


def _title_words(citation: RenderedCitation) -> set[str]:
    """The title's words that no other field of the entry holds: a venue
    the line prints ("Society", "Bulletin") does not show the title."""
    other = set(_TITLE_WORD_RE.findall(norm(citation.other_fields)))
    return set(_TITLE_WORD_RE.findall(norm(citation.title))) - other


def _title_dropped(citation: RenderedCitation, line_words: list[set[str]]) -> bool:
    """Whether the title has CITATION_TITLE_MIN_WORDS words, none of them
    on the citation's own line, and no bibliography line holds
    CITATION_TITLE_ELSEWHERE_SHARE of them."""
    words = _title_words(citation)
    if len(words) < CITATION_TITLE_MIN_WORDS:
        return False
    if words & set(_TITLE_WORD_RE.findall(norm(citation.line))):
        return False
    return all(len(words & other) < CITATION_TITLE_ELSEWHERE_SHARE * len(words)
               for other in line_words)


def _url_dropped(citation: RenderedCitation) -> bool:
    """Whether stage 4's url names a host the source also names, the line
    does not print that host, and the line gives no other locator."""
    match = _URL_HOST_RE.match(norm(citation.url).strip())
    if match is None or _DOI_HOST_WORD in match.group(1):
        return False
    host = match.group(1)
    line = norm(citation.line)
    return (host in norm(citation.source) and host not in line
            and not _CITATION_LOCATOR_RE.search(line))


def _elision_dropped(citation: RenderedCitation) -> bool:
    """Whether the source elides authors (`_SOURCE_ELISION_RE`) before its
    title begins, and the line, not rebuilt from PubMed, shows no elision:
    an incomplete author list printed as if it were complete."""
    source = norm(citation.source)
    # -1 when the source does not hold the title's lead, 0 for no title:
    # either way no elision can come before it, and nothing is judged.
    title_at = source.find(" ".join(norm(citation.title).split()[:CITATION_TITLE_LEAD_WORDS]))
    elision = _SOURCE_ELISION_RE.search(source)
    if elision is None or elision.start() >= title_at:
        return False
    return not (_SOURCE_ELISION_RE.search(citation.line)
                or _CITATION_REBUILT_RE.search(citation.line))


def lint_citation_field_dropped(stage4: dict,
                                blocks: list[tuple[str, str]]) -> list[dict]:
    """One finding per rendered citation that leaves out a field identifying
    the item: `title_dropped` (WARN), stage 4's title absent from the line
    and from every other bibliography line (`_title_dropped`); `url_dropped`
    (INFO), the link stage 4 kept, where the line has nothing else to find
    the item by (`_url_dropped`); `elision_dropped` (INFO), the source's
    "..." or "et al." inside its author list (`_elision_dropped`)."""
    line_words = [set(_TITLE_WORD_RE.findall(norm(line)))
                  for line in _bibliography_lines(blocks)]
    findings = []
    for citation in _rendered_citations(stage4, blocks):
        where = f"entry {citation.element_idx} ({citation.code})"
        evidence = [citation.line[:CITATION_EVIDENCE_CHARS]]
        if _title_dropped(citation, line_words):
            findings.append(_finding(
                "citation_field_dropped", "WARN",
                f"{where}: {CITATION_SHAPE_TITLE_DROPPED}: no word of stage 4's "
                f"title is in the rendered citation, so it does not say what "
                f"the item is", evidence))
        if _url_dropped(citation):
            findings.append(_finding(
                "citation_field_dropped", "INFO",
                f"{where}: {CITATION_SHAPE_URL_DROPPED}: the rendered citation "
                f"leaves out the link stage 4 kept, and gives no DOI, PMID or "
                f"volume and pages instead", evidence))
        if _elision_dropped(citation):
            findings.append(_finding(
                "citation_field_dropped", "INFO",
                f"{where}: {CITATION_SHAPE_ELISION_DROPPED}: the source elides "
                f"authors, and the rendered author list shows no elision, so it "
                f"reads as complete", evidence))
    return findings


# Lint 14aw, group_credit_dropped (#1661; NECRGC AOJEQD-01, QVAQGQ-10): a
# source byline that credits a group, a consortium or a study team, and a
# rendered citation that prints no such credit. owner_missing_from_citation
# cannot see it when the CV never names the owner, because the group is the
# credit: AOJEQD 1004 ("..., Hammer S, HVTN 505 Protocol Team.") rendered
# with the eleven people and no team, and QVAQGQ 221 ("..., Kunisaki K et al.
# COPDGene Investigators:") rendered as "et al.". The byline is read off the
# source text, not stage 4's `authors`, so a group stage 4 garbled ("Team
# H5P") or dropped is still judged.

#: A word naming a collective author. "Study" and "Trial" are not: a byline
#: credit carries one of these after them ("ACTG 285 Study Team").
_GROUP_AUTHOR_WORD_RE = re.compile(
    r"\b(?:groups?|teams?|investigators?|consorti(?:um|a)|networks?|collaborators?"
    r"|collaborati(?:ve|on)|boards?|committees?|task\s+force|alliance)\b", re.IGNORECASE)

#: Punctuation between two credits of a byline. A parenthesis is removed
#: before the split: "<group> Investigators (<owner>, site PI)" is one credit,
#: and the owner in it is owner_missing_from_citation's to judge.
_BYLINE_CREDIT_SPLIT_RE = re.compile(r"[,;:.]")
_PARENTHESIS_RE = re.compile(r"\([^)]*\)")
#: A Word field code the source text keeps from a pasted link ('TODAY Study
#: Group. HYPERLINK "https://..." Title'), with its switches ('\\l "..."'):
#: removed before the split, since the link's own punctuation would cut it
#: into pieces that read as credits.
_FIELD_CODE_RE = re.compile(r'\bhyperlink\b(?:\s*(?:\\[a-z]\s*)?"[^"]*")*', re.IGNORECASE)
#: A year before the title: the text is not one citation's byline. It is a
#: talk led by its date, or several citations stage 4 kept as one entry.
_BYLINE_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")

#: The words that lead from the last person into a group inside one credit
#: ("Schooley RT and the ACTG 285 Study Team", "on behalf of the DUET-2 study
#: group", "for the ..."): the group starts after the last of them.
_GROUP_LEAD_RE = re.compile(
    r"^.*\b(?:and\s+the|on\s+behalf\s+of(?:\s+the)?|for\s+the|et\s+al)\b\s*", re.IGNORECASE)

#: A credit word: letters or digits, so "ACTG 184" keeps its number.
_GROUP_CREDIT_WORD_RE = re.compile(r"[^\W_]+")
#: Words a rendered credit may drop or reword without losing the group.
_GROUP_CREDIT_STOPWORDS = frozenset({"and", "the", "of", "for", "on", "behalf", "in"})

#: The most words a group credit has. A longer piece of text before the
#: title is not a byline credit: a lead sentence, or a title the source
#: wrote before the stage-4 title's own words.
GROUP_CREDIT_MAX_WORDS = 8


def _credit_words(text: str) -> frozenset[str]:
    """The words of `text` a group credit is matched by, lowercased, without
    stopwords, a word over three letters without a final "s" ("Study Teams"
    and "Study Team" are one credit)."""
    words = _GROUP_CREDIT_WORD_RE.findall(norm(text))
    return frozenset(word[:-1] if len(word) > 3 and word.endswith("s") else word
                     for word in words if word not in _GROUP_CREDIT_STOPWORDS)


def _source_byline(citation: RenderedCitation) -> str | None:
    """The source text before stage 4's title, or None when the source does
    not hold the title's first CITATION_TITLE_LEAD_WORDS words: there is no
    telling where its byline ends."""
    source = norm(citation.source)
    lead = " ".join(norm(citation.title).split()[:CITATION_TITLE_LEAD_WORDS])
    title_at = source.find(lead) if lead else -1
    return source[:title_at] if title_at > 0 else None


def _group_credits(citation: RenderedCitation) -> list[str]:
    """The group credits in the source byline: each credit (`_BYLINE_CREDIT_
    SPLIT_RE`) naming a collective author, from the words that lead into it
    on, of at most GROUP_CREDIT_MAX_WORDS words. A byline holding a year
    (`_BYLINE_YEAR_RE`) is not judged."""
    byline = _source_byline(citation)
    if byline is None or _BYLINE_YEAR_RE.search(byline):
        return []
    byline = _PARENTHESIS_RE.sub(" ", _FIELD_CODE_RE.sub(" ", byline))
    credits = []
    for piece in _BYLINE_CREDIT_SPLIT_RE.split(byline):
        credit = _GROUP_LEAD_RE.sub("", piece).strip()
        if (_GROUP_AUTHOR_WORD_RE.search(credit)
                and len(credit.split()) <= GROUP_CREDIT_MAX_WORDS):
            credits.append(credit)
    return credits


def lint_group_credit_dropped(stage4: dict,
                              blocks: list[tuple[str, str]]) -> list[dict]:
    """One finding per rendered citation whose source byline credits a group
    (`_group_credits`) and whose own bibliography line does not hold every
    word of that credit (`_credit_words`), wherever in the line: a PubMed
    rebuild moves the group after the title ("... zidovudine. The ACTG 184
    Protocol Team."). A citation that also lost the owner is
    owner_missing_from_citation's WARN, not reported again here. WARN when
    the source names the CV owner nowhere (`_owner_credit`), so the group was
    their only credit; INFO when it does, or the run has no owner surname."""
    owner = _owner_surname_words(stage4)
    findings = []
    for citation in _rendered_citations(stage4, blocks):
        line_words = _credit_words(citation.line)
        dropped = [credit for credit in _group_credits(citation)
                   if not _credit_words(credit) <= line_words]
        if not dropped or (owner and _owner_missing_message(citation, owner)):
            continue
        sole = bool(owner) and _owner_credit(citation, owner) is None
        findings.append(_finding(
            "group_credit_dropped", "WARN" if sole else "INFO",
            f"entry {citation.element_idx} ({citation.code}): the source byline "
            f"credits {', '.join(repr(credit) for credit in dropped)}, and the "
            f"rendered citation does not"
            + (", so nothing in it credits the CV owner" if sole else ""),
            [citation.line[:CITATION_EVIDENCE_CHARS]]))
    return findings


# --------------------------------------------------------------------------
# Lint 14p: a rendered date that reads wrong (EBYSBC E9/E21).
#
# Three shapes, read from the date cells of the rendered tables and from the
# date that opens a body paragraph, each tied back to the stage-4 entry it
# renders so the finding names that entry:
#   open_range  "<start>-Present" where the entry's own text has no open
#               marker, so a one-time role reads as current (WARN)
#   raw_value   a stage-4 value printed as stored: "2003-04-2005-09",
#               "2004-10-07", "2009-Summer" (INFO)
#   same_ends   a range whose two ends read the same: "2013-2013",
#               "October 2008 to October 2008" (INFO)
DATE_SHAPE_OPEN_RANGE = "open_range"
DATE_SHAPE_RAW_VALUE = "raw_value"
DATE_SHAPE_SAME_ENDS = "same_ends"

#: Codes whose start-only rows keep "<start>-Present" by decision, so an open
#: range on them is not reported: I, whose memberships are ongoing (the
#: `POINT_IN_TIME_CODES` comment in stage6/formatting/dates.py). D rows follow
#: the source-open-marker rule like any other row (Paul's 2026-10-02 decision
#: on #1342, superseding the 2026-09-24 one on #946), with one exception below.
DATE_CELL_OPEN_BY_DECISION_CODES = frozenset({"I"})

#: The one D code whose latest row keeps "<start>-Present" by that decision:
#: the CV's latest D1 rank, with no later D1 row, is the faculty member's
#: current rank. "Latest" is by start year; D1 rows that share the latest
#: start year are all exempt, so a tie never raises a WARN.
DATE_CELL_LATEST_RANK_CODE = "D1"

#: Word tokens a date's context must share with one stage-4 entry, and with
#: no other entry as many, for the date to be read as that entry's. A date
#: tied to no entry has no source text to judge an open range by, so an
#: unattributed open range is not reported.
DATE_CELL_MIN_SHARED_TOKENS = 2

#: Shortest word that can tie a date to an entry: a surname can have three
#: letters, while "of" and "in" would tie everything to everything.
DATE_CELL_MIN_TOKEN_CHARS = 3
_ATTRIBUTION_STOPWORDS = frozenset({"and", "the", "for", "with", "from"})

#: Rendered dates quoted per finding.
DATE_CELL_EVIDENCE_LIMIT = 3

_MONTH_WORD = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|"
               r"June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|"
               r"Nov(?:ember)?|Dec(?:ember)?)\.?")
_SEASON_WORD = r"(?:Spring|Summer|Fall|Autumn|Winter)"
_ISO_DAY = r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?!\d)"
_ISO_MONTH = r"\d{4}-(?:0[1-9]|1[0-2])(?![\d/])"
_RAW_SEASON = rf"\d{{4}}-{_SEASON_WORD}\b"
#: A month, or a month and a day, written after the year with dots, as the
#: source wrote it: "2021.07", "2021.07.15" (RCBKFG KUUKNJ N4). Raw even when
#: the source writes it so, since no WCM date format has a dot.
_DOTTED = r"\d{4}\.(?:0?[1-9]|1[0-2])(?:\.(?:0?[1-9]|[12]\d|3[01]))?(?![\d.])"
_DATE_SIDE = (rf"(?:{_ISO_DAY}|{_ISO_MONTH}|{_RAW_SEASON}|{_DOTTED}"
              rf"|\d{{1,2}}/\d{{1,2}}/\d{{4}}|\d{{1,2}}/\d{{2}}(?:\d{{2}})?(?!\d)"
              rf"|\b(?:{_MONTH_WORD}|{_SEASON_WORD})\s+\d{{4}}|\d{{4}})")
_OPEN_END_WORD = r"(?:present|current|ongoing)\b"
_DATE_EXPR = (rf"(?P<start>{_DATE_SIDE})(?:\s*(?:[-\u2013\u2014]|\bto\b)\s*"
              rf"(?P<end>{_DATE_SIDE}|{_OPEN_END_WORD}))?")

#: One line of a table cell that is wholly a date.
_DATE_CELL_RE = re.compile(rf"\s*{_DATE_EXPR}\s*", re.IGNORECASE)
#: A body paragraph that opens with a date: the date, then a separator and
#: text, or nothing. A date inside running text, such as a citation's, is
#: not read.
_DATED_LINE_RE = re.compile(
    rf"\s*(?:[\u2022\u00b7\u25aa\u25e6*]\s*)?{_DATE_EXPR}"
    rf"(?:\s*(?:[-\u2013\u2014:,]|\t)\s*\S|\s*$)", re.IGNORECASE)
_RAW_SIDE_RE = re.compile(rf"{_ISO_DAY}|{_RAW_SEASON}|{_DOTTED}", re.IGNORECASE)
_DOTTED_RE = re.compile(_DOTTED)
_ISO_MONTH_RE = re.compile(_ISO_MONTH)
_OPEN_END_RE = re.compile(_OPEN_END_WORD, re.IGNORECASE)
_FOUR_DIGIT_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")

# The open markers of the 2026-10-02 class-13 decision: what makes an
# entry's own text say its range is still open. A word anywhere in the text
# or its headings ("Current Mentees", "since 2006", "2012 - date"); a dash
# after a year with no end year after it ("2020-", "2009.04 -<tab>",
# "(2007- )"); or a line that opens "YYYY(.MM) - <text>", which stage 6
# reads as open because the reader turns the tab of "2008 -<tab>Member" into
# a space. Read loosely on purpose: a marker anywhere spares the row, so a
# false marker costs a missed hit, never a false one.
_OPEN_MARKER_WORD_RE = re.compile(
    r"\b(?:present|current(?:ly)?|now|ongoing|active|since|continu\w*"
    r"|to\s+date)\b|[-\u2013\u2014]\s*date\b", re.IGNORECASE)
_OPEN_MARKER_DASH_RE = re.compile(
    r"(?<!\d)\d{4}(?:[./]\d{1,2})?(?:[-\u2013\u2014](?!\s*\d)"
    r"|\s+[-\u2013\u2014][ \t]*(?:\t|\)|$))"
    r"|^\W*\d{4}(?:[./]\d{1,2})?\s*[-\u2013\u2014]\s", re.MULTILINE)

_DATE_SHAPE_MESSAGES = MappingProxyType({
    DATE_SHAPE_OPEN_RANGE: "renders as an open range ('-Present') but the "
                           "entry's text has no open marker (present, "
                           "current, now, ongoing, to date, or a trailing "
                           "dash)",
    DATE_SHAPE_RAW_VALUE: "the date renders as the raw stored value",
    DATE_SHAPE_SAME_ENDS: "the date renders as a range whose two ends are "
                          "the same",
})


class _DatedEntry(NamedTuple):
    """What the lint reads off one stage-4 entry, read once (§8.1)."""
    element_idx: object
    code: str
    text: str
    headings: str
    tokens: frozenset[str]
    start_year: str | None
    open_by_decision: bool = False
    visiting: bool = False


class _RenderedDate(NamedTuple):
    """One wrongly shaped date on the page and the words beside it."""
    rendered: str
    start_year: str
    shapes: tuple[str, ...]
    context: frozenset[str]


def _attribution_tokens(text: str) -> frozenset[str]:
    """Words that can tie a rendered date to an entry: `_name_tokens`
    (names are short words) without numbers and function words."""
    return frozenset(tok for tok in _name_tokens(text)
                     if len(tok) >= DATE_CELL_MIN_TOKEN_CHARS
                     and not tok.isdigit() and tok not in _ATTRIBUTION_STOPWORDS)


def _dated_entries(stage4: dict, filled_names: Mapping[int, str] | None = None,
                   ) -> dict[str, list[_DatedEntry]]:
    """Every stage-4 entry, indexed by each four-digit year its text or its
    extracted fields carry, so a rendered date can be tied only to an entry
    that holds its start year. `filled_names` (`_filled_heading_names`, by
    place in stage 4's entries) adds to an entry's words the institution
    stage 6 printed on its row."""
    names = filled_names or {}
    entries = [_dated_entry(raw, names.get(place, ""))
               for place, raw in enumerate(stage4.get("entries", []))]
    entries = _mark_latest_rank(entries)
    by_year: dict[str, list[_DatedEntry]] = defaultdict(list)
    for entry, years in entries:
        for year in years:
            by_year[year].append(entry)
    return by_year


def _dated_entry(raw: dict, filled_name: str = "") -> tuple[_DatedEntry, set[str]]:
    """One stage-4 entry read into a `_DatedEntry`, with every four-digit
    year its text or extracted fields carry. Its start year is the first
    year of `start_date`, else the first year of its text. `filled_name` is
    an institution stage 6 filled in, a word source like the fields."""
    fields = raw.get("extracted_fields")
    fields = fields if isinstance(fields, dict) else {}
    values = " ".join(str(v) for v in fields.values() if v)
    text = str(raw.get("text") or "")
    hierarchy = raw.get("hierarchy")
    headings = [str(h) for h in hierarchy] if isinstance(hierarchy, list) else []
    headings.append(str(raw.get("context_heading") or ""))
    start_years = (_FOUR_DIGIT_YEAR_RE.findall(str(fields.get("start_date") or ""))
                   or _FOUR_DIGIT_YEAR_RE.findall(text))
    entry = _DatedEntry(raw.get("element_idx_start"),
                        str(raw.get("taxonomy_code") or ""), text,
                        "\n".join(headings),
                        _attribution_tokens(f"{text} {values} {filled_name}"),
                        start_years[0] if start_years else None,
                        visiting=is_visiting_title(fields.get("title")))
    return entry, set(_FOUR_DIGIT_YEAR_RE.findall(f"{text} {values}"))


def _mark_latest_rank(entries: list[tuple[_DatedEntry, set[str]]]
                      ) -> list[tuple[_DatedEntry, set[str]]]:
    """Mark the CV's latest DATE_CELL_LATEST_RANK_CODE rows (no later row of
    that code by start year) as keeping an open range by decision. A
    visiting title is not marked: stage 6 denies it the same "-Present"
    (`positions.is_visiting_title`, #1342)."""
    rank_years = [entry.start_year for entry, _ in entries
                  if entry.code == DATE_CELL_LATEST_RANK_CODE and entry.start_year]
    if not rank_years:
        return entries
    latest = max(rank_years)
    return [(entry._replace(open_by_decision=True)
             if entry.code == DATE_CELL_LATEST_RANK_CODE and entry.start_year == latest
             and not entry.visiting else entry, years)
            for entry, years in entries]


def _date_shapes(match: re.Match) -> tuple[str, ...]:
    """The wrong shapes of one matched date expression; empty if none."""
    start, end = match["start"], match["end"]
    if end is None:
        return (DATE_SHAPE_RAW_VALUE,) if _RAW_SIDE_RE.fullmatch(start) else ()
    shapes = []
    open_end = bool(_OPEN_END_RE.fullmatch(end))
    if open_end:
        shapes.append(DATE_SHAPE_OPEN_RANGE)
    sides = (start,) if open_end else (start, end)
    if any(_RAW_SIDE_RE.fullmatch(side) or _ISO_MONTH_RE.fullmatch(side)
           for side in sides):
        shapes.append(DATE_SHAPE_RAW_VALUE)
    if not open_end and norm(start) == norm(end):
        shapes.append(DATE_SHAPE_SAME_ENDS)
    return tuple(shapes)


def _date_end(match: re.Match) -> int:
    """Where the matched date expression ends in the matched text."""
    return match.end("end") if match["end"] is not None else match.end("start")


def _rendered_date(text: str, match: re.Match, context: str) -> _RenderedDate | None:
    """The date `match` found in `text`, or None when its shape is fine or
    it has no four-digit year to tie it to an entry by."""
    shapes = _date_shapes(match)
    year = _FOUR_DIGIT_YEAR_RE.search(match["start"])
    if not shapes or year is None:
        return None
    return _RenderedDate(text[match.start("start"):_date_end(match)],
                         year.group(0), shapes, _attribution_tokens(context))


def _is_label_cell(cell: str) -> bool:
    return cell.rstrip().endswith(":")


def _table_dates(table_rows: list[list[list[str]]]) -> list[_RenderedDate]:
    """Wrongly shaped dates in table cells. A date's context is the rest of
    its row. A row that labels its date ("Mentoring Period: | 2019-2019")
    is in a label/value table, one record per table (a mentee, a grant), so
    there the context is every value cell of the table."""
    found = []
    for table in table_rows:
        values = [cell for row in table for cell in dict.fromkeys(row)
                  if cell and not _is_label_cell(cell)]
        for row in table:
            cells = list(dict.fromkeys(cell for cell in row if cell))
            neighbours = values if any(map(_is_label_cell, cells)) else cells
            for cell in cells:
                context = " ".join(c for c in neighbours
                                   if c != cell and not _is_label_cell(c))
                for line in cell.split("\n"):
                    match = _DATE_CELL_RE.fullmatch(line)
                    if match is None:
                        continue
                    date = _rendered_date(line, match, context)
                    if date is not None:
                        found.append(date)
    return found


def _paragraph_dates(blocks: list[tuple[str, str]]) -> list[_RenderedDate]:
    """Wrongly shaped dates that open a body paragraph ("2013-2013 - Lecture,
    ..."), outside the Appendix, which is the CV's own text by contract. The
    context is the rest of the paragraph."""
    found = []
    in_appendix = False
    for kind, text in blocks:
        line = str(text or "")
        if kind != "p":
            continue
        if line.strip() == _APPENDIX_HEADER:
            in_appendix = True
            continue
        if _output_section_header(line) is not None:
            in_appendix = False
            continue
        match = None if in_appendix else _DATED_LINE_RE.match(line)
        if match is None:
            continue
        date = _rendered_date(line, match, line[_date_end(match):])
        if date is not None:
            found.append(date)
    return found


def _attributed_entry(date: _RenderedDate,
                      by_year: dict[str, list[_DatedEntry]]) -> _DatedEntry | None:
    """The one entry holding the date's start year that shares the most
    words with its context: at least DATE_CELL_MIN_SHARED_TOKENS, and
    strictly more than any other entry. None when no entry does."""
    candidates = by_year.get(date.start_year, [])
    scores = sorted(((len(entry.tokens & date.context), i)
                     for i, entry in enumerate(candidates)), reverse=True)
    if not scores or scores[0][0] < DATE_CELL_MIN_SHARED_TOKENS:
        return None
    if len(scores) > 1 and scores[1][0] == scores[0][0]:
        return None
    return candidates[scores[0][1]]


def _shape_is_defect(shape: str, date: _RenderedDate, entry: _DatedEntry) -> bool:
    """Whether `shape` is wrong for this entry. A date printed the way the
    entry's own text writes it is the CV's wording, never a defect. An open
    range is a defect only outside DATE_CELL_OPEN_BY_DECISION_CODES and the
    CV's latest D1 rank, and only when neither the entry's text nor its
    headings carry an open marker, any source hyphen read as "-"
    (`normalise_hyphens`: "2015\u2011" is open). A dotted date is raw
    however the source writes it."""
    if date.rendered in entry.text and not _DOTTED_RE.search(date.rendered):
        return False
    if shape != DATE_SHAPE_OPEN_RANGE:
        return True
    if entry.code in DATE_CELL_OPEN_BY_DECISION_CODES or entry.open_by_decision:
        return False
    text = normalise_hyphens(entry.text)
    return not (_OPEN_MARKER_WORD_RE.search(f"{text}\n{entry.headings}")
                or _OPEN_MARKER_DASH_RE.search(text))


def _filled_heading_names(stage4: dict, stage6_report: dict | None) -> dict[int, str]:
    """{place in stage 4's entries of a row stage 6 filled from an
    institution sub-heading (#985), consumed or kept as its own row: that
    heading's text}. Stage 4's JSON has neither the fill nor the removal; the
    render-warnings sidecar records both, by element_idx_start
    (`stage6.institution_headings.heading_fills`). Only an entry of a code
    stage 6 fills (`FILL_FIELD_BY_CODE`) is read, so a K or L line sharing a
    filled row's index is not. An index is filled only when the record lists
    it once per stage-4 record its entries hold (`_split_child_records`):
    listed fewer times, a record stage 6 fanned out of it was not filled."""
    entries = stage4.get("entries", [])
    fills = heading_fills((stage6_report or {}).get("warnings") or [])
    texts = {raw.get("element_idx_start"): str(raw.get("text") or "") for raw in entries}
    names = {row: texts.get(heading, "") for heading, rows in fills.items() for row in rows}
    listed = Counter(row for rows in fills.values() for row in rows)
    fillable = {place: raw.get("element_idx_start") for place, raw in enumerate(entries)
                if raw.get("taxonomy_code") in FILL_FIELD_BY_CODE}
    records: Counter[object] = Counter()
    for place, index in fillable.items():
        records[index] += max(1, len(_split_child_records(entries[place])))
    return {place: names[index] for place, index in fillable.items()
            if index in names and listed[index] >= records[index]}


def lint_date_cell_shape(stage4: dict, table_rows: list[list[list[str]]],
                         blocks: list[tuple[str, str]] | None = None,
                         stage6_report: dict | None = None) -> list[dict]:
    """Rendered dates that read wrong (EBYSBC E9/E21): an open range the
    source never states, a raw stored value, a range whose two ends are the
    same. One finding per entry and shape, WARN for an open range and INFO
    for the other two. A raw value or same-ended range that no entry can be
    tied to is still reported, in one INFO per shape that names no entry.
    A row stage 6 filled from a consumed heading (#985) is read with that
    heading's name, so the name does not tie its date to another entry that
    holds it (SXPHOG 426: a webinar at the society the committee rows now
    name)."""
    by_year = _dated_entries(stage4, _filled_heading_names(stage4, stage6_report))
    per_entry: dict[tuple[object, str, str], list[str]] = defaultdict(list)
    unattributed: dict[str, list[str]] = defaultdict(list)
    for date in _table_dates(table_rows) + _paragraph_dates(blocks or []):
        entry = _attributed_entry(date, by_year)
        for shape in date.shapes:
            if entry is None:
                if shape != DATE_SHAPE_OPEN_RANGE:
                    unattributed[shape].append(date.rendered)
            elif _shape_is_defect(shape, date, entry):
                per_entry[(entry.element_idx, entry.code, shape)].append(date.rendered)
    findings = []
    for (element_idx, code, shape), rendered in per_entry.items():
        findings.append(_finding(
            "date_cell_shape",
            "WARN" if shape == DATE_SHAPE_OPEN_RANGE else "INFO",
            f"entry {element_idx} ({code}): {shape}: {_DATE_SHAPE_MESSAGES[shape]}",
            list(dict.fromkeys(rendered))[:DATE_CELL_EVIDENCE_LIMIT]))
    for shape, rendered in unattributed.items():
        findings.append(_finding(
            "date_cell_shape", "INFO",
            f"{shape}: {len(rendered)} rendered date(s) tied to no stage-4 "
            f"entry: {_DATE_SHAPE_MESSAGES[shape]}",
            list(dict.fromkeys(rendered))[:DATE_CELL_EVIDENCE_LIMIT]))
    return findings


# Lint junk_or_header_row (EBYSBC E8, E10, E29): a stage-4 entry that is no
# record of its own -- a group header, a lead-in label, a date fragment, a
# dateless copy of a dated appointment -- rendered as a row or bullet.
#
#   date_fragment     the entry's text has no word, only a date or number
#                     ('47.', '1983- 1984.', '1997-'): a wrapped line's tail
#   label             a short line ending in ':' ('Widget Advisor:',
#                     'Widget committees:'): a lead-in for the lines below
#   header_only       stage 4 found only an institution or organization,
#                     perhaps with a place (with a date span only under
#                     teaching), and the row shows next to nothing else:
#                     a group header, or a record whose title was lost
#   undated_duplicate a D1 with no date whose title is a dated D1's: the CV
#                     banner's current titles repeated as an appointment
#   role_only         an undated sentence whose row shows only the role
#                     stage 4 read from it: the duty it describes is lost
#                     (RCBKFG GKAQHB 79, 84)
#   description_only  stage 4 found no name, title or role, only a
#                     description, perhaps placed: the sentence fills the
#                     record's name cell (RCBKFG GKAQHB 94). A narrative
#                     alone is a research statement, written as prose.
#   non_record_line   page furniture, a note or a column-header row with no
#                     closing ':' ('<heading> (continued)', '*Held
#                     virtually', 'Name Degree Dates'): section_consistency's
#                     non_record_line_as_record names the stage-3b code, at
#                     INFO, whether or not the line renders; this is the
#                     line rendered as a row of exactly its own words
JUNK_SHAPE_DATE_FRAGMENT = "date_fragment"
JUNK_SHAPE_LABEL = "label"
JUNK_SHAPE_HEADER_ONLY = "header_only"
JUNK_SHAPE_UNDATED_DUPLICATE = "undated_duplicate"
JUNK_SHAPE_ROLE_ONLY = "role_only"
JUNK_SHAPE_DESCRIPTION_ONLY = "description_only"
JUNK_SHAPE_NON_RECORD_LINE = "non_record_line"

#: Severity of every finding. Measured 2026-10-04 over the 63-run
#: EBYSBC/s7ab/pilot farm (origin/dev fb466a0f renders): 104 hits, 65 on an
#: entry a verified autopsy finding names; all 104 hand-read, 102 a header,
#: label, fragment or banner row and 2 partly so. PRECISION.md has the row.
JUNK_ROW_SEVERITY = "WARN"

_JUNK_SHAPE_MESSAGES = MappingProxyType({
    JUNK_SHAPE_DATE_FRAGMENT: "a date or number fragment with no words "
                              "renders as a record of its own",
    JUNK_SHAPE_LABEL: "a lead-in label ending in ':' renders as a record "
                      "of its own",
    JUNK_SHAPE_HEADER_ONLY: "renders as a row with only an institution or "
                            "organization: a group header, or a record "
                            "whose title was not extracted",
    JUNK_SHAPE_UNDATED_DUPLICATE: "an undated appointment whose title a "
                                  "dated D1 row already shows renders as "
                                  "a row with no date",
    JUNK_SHAPE_ROLE_ONLY: "a sentence renders as a row with only the "
                          "role stage 4 read from it",
    JUNK_SHAPE_DESCRIPTION_ONLY: "a sentence with no name, title or role "
                                 "renders as a record of its own",
    JUNK_SHAPE_NON_RECORD_LINE: "page furniture, a note or a column-header "
                                "row renders as a record of its own",
})

#: Taxonomy letters the lint does not judge. A is Personal Data, rendered as
#: fields; T is the Appendix, the CV's own text by contract; S is the
#: bibliography. For B, C, F and I an institution or organization with dates
#: and nothing else IS the record: a school attended, a licensing state, a
#: society one belongs to.
JUNK_ROW_SKIP_LETTERS = frozenset("ABCFIST")

#: Fields that hold or place a record but never name it.
_JUNK_HOLDER_FIELDS = frozenset({"institution", "organization", "unit_program",
                                 "division_department", "department", "school"})
_JUNK_DATE_FIELDS = frozenset({"start_date", "end_date", "date", "year",
                               "dates", "dates_attended"})
#: The schema's other one-date fields (`config/field_schemas_v1.1.json`): an
#: entry dated by one of these is a dated record too. An L2 project row with
#: its `launch_date` and its name on the line above is no lost duty sentence
#: (126-run farm/batch corpus: web40 150 and 154). Only `_has_dated_field`
#: reads them; the header and description shapes read _JUNK_DATE_FIELDS.
_JUNK_OTHER_DATE_FIELDS = frozenset({
    "launch_date", "issue_date", "filing_date", "effective_date",
    "expiration_date", "submission_date", "recertification_date"})
_JUNK_PLACEMENT_FIELDS = (_JUNK_HOLDER_FIELDS | _JUNK_DATE_FIELDS
                          | {"location", "state_country", "setting"})
#: The one taxonomy letter whose dated institution-only entries are headers.
JUNK_DATED_HEADER_LETTER = "K"

#: Words that make another appointment of the same title: an undated
#: 'Assistant Professor' beside a dated 'Clinical Assistant Professor' is a
#: second post, not a repeat (EBYSBC E4).
_RANK_QUALIFIERS = frozenset({"clinical", "adjunct", "visiting", "research",
                              "associate", "assistant", "emeritus", "courtesy",
                              "affiliate", "acting", "interim", "instructor"})
#: Stage-4 bookkeeping, not a value the record carries.
_JUNK_IGNORED_FIELDS = frozenset({"stage4_records"})

#: A label longer than this is a sentence with a list after it, not a
#: lead-in ('Developed and taught the following courses at ...:').
JUNK_LABEL_MAX_WORDS = 10
#: A rendered row that is itself a label may lack this many of the entry's
#: words: stage 6 cut the lead-in's first word (RCBKFG JJUQDF 326).
JUNK_LABEL_CUT_WORDS = 1

#: The fields that name the owner's role, in the order read. Not `title`:
#: for a talk or a grant that is the work's own name.
_JUNK_ROLE_FIELDS = ("leadership_role", "role")
#: A role-only paragraph stands for an entry whose text is a sentence: at
#: least this many lowercase words, and more of them than capitalised ones
#: (the multi-record lint's prose test).
JUNK_ROLE_ONLY_MIN_LOWERCASE = 4
#: ... and at least this many words the role does not hold: a role that is
#: the whole sentence renders the sentence (EBYSBC JFBPNC 79).
JUNK_ROLE_ONLY_MIN_LOST_WORDS = 4
#: The field a description-only record carries besides its placement.
_JUNK_DESCRIPTION_FIELDS = frozenset({"description"})

#: Words a rendered row may carry beyond the entry's own before it reads as
#: another record: a label like "Teaching Activities", or the city and
#: state stage 5b adds to an institution. Numbers do not count.
JUNK_ROW_EXTRA_WORDS = 2

#: A word in a date fragment's sense: three letters or more, other than an
#: open end ("1997-present" is still a fragment).
_JUNK_WORD_RE = re.compile(r"[^\W\d_]{3,}")
_JUNK_OPEN_WORDS = frozenset({"present", "current", "ongoing"})


class _RenderedRow(NamedTuple):
    """One rendered record: a body paragraph, or a table row's distinct
    non-empty cells joined with TABLE_ROW_JOINER."""
    text: str
    tokens: frozenset[str]
    cells: tuple[frozenset[str], ...]
    has_year: bool


class _JunkCandidate(NamedTuple):
    """A stage-4 entry of one junk shape, and the words that must show for
    a rendered row to be it."""
    element_idx: object
    code: str
    shape: str
    core: frozenset[str]
    allowed: frozenset[str]
    extra_words: int
    #: Whether the entry's text or a date field carries a year: its own
    #: row shows one exactly when it does.
    dated: bool


def _junk_rendered_rows(table_rows: list[list[list[str]]],
                        blocks: list[tuple[str, str]]) -> list[_RenderedRow]:
    """Every rendered record line: body paragraphs that are not section
    headings, and table rows."""
    rows = []
    for kind, text in blocks:
        line = str(text or "").strip()
        if kind != "p" or not line or _output_section_header(line):
            continue
        rows.append(_RenderedRow(line, frozenset(_name_tokens(line)),
                                 (frozenset(_name_tokens(line)),),
                                 bool(_FOUR_DIGIT_YEAR_RE.search(line))))
    for table in table_rows:
        for row in table:
            cells = list(dict.fromkeys(cell for cell in row if cell.strip()))
            if not cells:
                continue
            line = TABLE_ROW_JOINER.join(cells)
            rows.append(_RenderedRow(
                line, frozenset(_name_tokens(line)),
                tuple(frozenset(_name_tokens(cell)) for cell in cells),
                bool(_FOUR_DIGIT_YEAR_RE.search(line))))
    return rows


def _filled_fields(raw: dict) -> dict[str, object]:
    fields = raw.get("extracted_fields")
    if not isinstance(fields, dict):
        return {}
    return {key: value for key, value in fields.items()
            if value not in (None, "", [], {}) and key not in _JUNK_IGNORED_FIELDS}


def _field_tokens(fields: dict[str, object], keys: frozenset[str]) -> frozenset[str]:
    return frozenset(_name_tokens(" ".join(str(fields[key]) for key in keys
                                           if key in fields)))


def _has_dated_field(fields: dict[str, object]) -> bool:
    return any(_FOUR_DIGIT_YEAR_RE.search(str(fields.get(key) or ""))
               for key in _JUNK_DATE_FIELDS | _JUNK_OTHER_DATE_FIELDS)


class _DatedRanks(NamedTuple):
    """The CV's D1 entries that carry a year: each one's title and
    institution words, and the first and last of their entry positions."""
    tokens: tuple[frozenset[str], ...]
    first: float
    last: float


def _entry_position(raw: dict) -> float | None:
    try:
        return float(raw.get("element_idx_start"))
    except (TypeError, ValueError):
        return None


def _dated_ranks(stage4: dict) -> _DatedRanks | None:
    """The dated D1 entries, or None when the CV has none."""
    tokens, positions = [], []
    for raw in stage4.get("entries", []):
        fields = _filled_fields(raw)
        position = _entry_position(raw)
        if (raw.get("taxonomy_code") == DATE_CELL_LATEST_RANK_CODE
                and _has_dated_field(fields) and position is not None):
            tokens.append(_field_tokens(fields, frozenset({"title", "institution"})))
            positions.append(position)
    if not tokens:
        return None
    return _DatedRanks(tuple(tokens), min(positions), max(positions))


def _is_header_only(code: str, fields: dict[str, object]) -> bool:
    """Whether stage 4 found only where the entry sits: an institution or
    organization, perhaps with a place, and no title, role or name. With
    dates too, only under teaching (K): a CV groups its courses under an
    institution and its years, while elsewhere "1998-2004 <organization>"
    is how a CV lists a consultancy or a board seat, and the row is the
    source's own wording. And only a span: one dated day at a place is a
    session of its own (a training given at a site), not a header."""
    keys = fields.keys()
    if not keys <= _JUNK_PLACEMENT_FIELDS:
        return False
    if not keys & _JUNK_DATE_FIELDS:
        return True
    return code.startswith(JUNK_DATED_HEADER_LETTER) and "start_date" in keys


def _undated_duplicate_core(position: float | None, fields: dict[str, object],
                            dated: _DatedRanks | None) -> frozenset[str] | None:
    """The first ';'-part of an undated D1 title whose words a dated D1's
    title and institution all carry (the banner joins several titles).
    Only above or below the dated appointments: an undated row inside the
    list is an appointment whose date was lost, not the CV's banner."""
    if (dated is None or position is None or _has_dated_field(fields)
            or dated.first <= position <= dated.last):
        return None
    for part in str(fields.get("title") or "").split(";"):
        tokens = frozenset(_name_tokens(part))
        if tokens and any(tokens <= other and not (other - tokens) & _RANK_QUALIFIERS
                          for other in dated.tokens):
            return tokens
    return None


def _junk_shape(raw: dict, code: str, text: str, fields: dict[str, object],
                dated: _DatedRanks | None) -> _JunkCandidate | None:
    """The entry's junk shape, first match in the order the shapes are
    listed above; None for a record of its own. A date fragment's row, and
    a dated header's, may show no word beyond the entry's own: a dated row
    with one more word is a record."""
    candidate = functools.partial(
        _JunkCandidate, raw.get("element_idx_start"), code,
        dated=bool(_FOUR_DIGIT_YEAR_RE.search(text)) or _has_dated_field(fields))
    text_tokens = frozenset(_name_tokens(text))
    words = [w for w in _JUNK_WORD_RE.findall(text) if w.lower() not in _JUNK_OPEN_WORDS]
    if not words:
        return candidate(JUNK_SHAPE_DATE_FRAGMENT, text_tokens, text_tokens, 0)
    if text.endswith(":") and len(text.split()) <= JUNK_LABEL_MAX_WORDS:
        return candidate(JUNK_SHAPE_LABEL, text_tokens, text_tokens, JUNK_ROW_EXTRA_WORDS)
    holder = _field_tokens(fields, _JUNK_HOLDER_FIELDS)
    # A header with no institution or organization has no word to look for;
    # it may still be a non-record line, read last.
    if holder and _is_header_only(code, fields):
        dated_header = bool(fields.keys() & _JUNK_DATE_FIELDS)
        return candidate(JUNK_SHAPE_HEADER_ONLY, holder,
                         _field_tokens(fields, _JUNK_PLACEMENT_FIELDS),
                         0 if dated_header else JUNK_ROW_EXTRA_WORDS)
    core = (_undated_duplicate_core(_entry_position(raw), fields, dated)
            if code == DATE_CELL_LATEST_RANK_CODE else None)
    if core is not None:
        return candidate(JUNK_SHAPE_UNDATED_DUPLICATE, core, core, 0)
    role = _role_only_core(text, fields)
    if role:
        return candidate(JUNK_SHAPE_ROLE_ONLY, role, role, 0)
    if _is_description_only(fields):
        described = _field_tokens(fields, _JUNK_DESCRIPTION_FIELDS)
        return candidate(JUNK_SHAPE_DESCRIPTION_ONLY, described,
                         _field_tokens(fields, _JUNK_DESCRIPTION_FIELDS | _JUNK_PLACEMENT_FIELDS),
                         JUNK_ROW_EXTRA_WORDS)
    if is_non_record_text(text, str((raw.get("hierarchy") or [""])[-1])):
        return candidate(JUNK_SHAPE_NON_RECORD_LINE, text_tokens, text_tokens, 0)
    return None


def _role_only_core(text: str, fields: dict[str, object]) -> frozenset[str]:
    """The words of the entry's role when its text is an undated sentence
    (see JUNK_ROLE_ONLY_MIN_LOWERCASE); else empty."""
    role_key = next((key for key in _JUNK_ROLE_FIELDS if key in fields), None)
    if role_key is None or _has_dated_field(fields):
        return frozenset()
    words = _JUNK_WORD_RE.findall(text)
    lowercase = sum(1 for word in words if word[0].islower())
    if lowercase < JUNK_ROLE_ONLY_MIN_LOWERCASE or lowercase <= len(words) - lowercase:
        return frozenset()
    role = frozenset(_name_tokens(str(fields[role_key])))
    lost = frozenset(_name_tokens(text)) - role
    return role if len(lost) >= JUNK_ROLE_ONLY_MIN_LOST_WORDS else frozenset()


def _is_description_only(fields: dict[str, object]) -> bool:
    """Whether stage 4 found only a description of the record, perhaps with
    where and when: no name, title or role."""
    keys = fields.keys()
    return bool(keys & _JUNK_DESCRIPTION_FIELDS) and keys <= (
        _JUNK_DESCRIPTION_FIELDS | _JUNK_PLACEMENT_FIELDS)


def _junk_candidate(raw: dict, dated: _DatedRanks | None) -> _JunkCandidate | None:
    """The entry as a junk candidate, or None: a record of its own, a code
    the lint does not judge, or a shape with no word to look for."""
    code = str(raw.get("taxonomy_code") or "")
    text = str(raw.get("text") or "").strip()
    if not text or code[:1] in JUNK_ROW_SKIP_LETTERS:
        return None
    candidate = _junk_shape(raw, code, text, _filled_fields(raw), dated)
    # No core word, nothing to find: a punctuation-only text, or a header
    # with dates and a place but no institution or organization.
    return candidate if candidate is not None and candidate.core else None


def _extra_words(row: _RenderedRow, allowed: frozenset[str]) -> int:
    return sum(1 for tok in row.tokens - allowed
               if not tok.isdigit() and tok not in _JUNK_OPEN_WORDS)


def _junk_row_rendered(candidate: _JunkCandidate,
                       rows: list[_RenderedRow]) -> _RenderedRow | None:
    """The rendered row that is this entry and nothing more. Of the rows
    that match, the first whose year agrees with the entry's, else the
    first: an undated society header's own row shows no year, while the
    dated membership row before it shows the same name and one extra word
    (QTATUP 1252, 1253, 1261)."""
    matches = [row for row in rows if _junk_row_matches(candidate, row)]
    return next((row for row in matches if row.has_year == candidate.dated),
                matches[0] if matches else None)


def _junk_row_matches(candidate: _JunkCandidate, row: _RenderedRow) -> bool:
    """Whether the row shows every core word and at most the candidate's
    extra words. An undated duplicate's row is a table row with no year
    whose title cell carries the title."""
    if candidate.shape == JUNK_SHAPE_UNDATED_DUPLICATE:
        return not row.has_year and len(row.cells) > 1 and any(
            candidate.core <= cell for cell in row.cells)
    if (candidate.core <= row.tokens
            and _extra_words(row, candidate.allowed) <= candidate.extra_words):
        return True
    return candidate.shape == JUNK_SHAPE_LABEL and _is_cut_label_row(candidate, row)


def _role_only_row(candidate: _JunkCandidate, rows: list[_RenderedRow],
                   taken: set[int]) -> _RenderedRow | None:
    """The first row of the role's words alone that no other entry took;
    it joins `taken`. One per entry, so two entries with one role never
    both claim the same row."""
    for i, row in enumerate(rows):
        if i not in taken and row.tokens == candidate.core:
            taken.add(i)
            return row
    return None


def _is_cut_label_row(candidate: _JunkCandidate, row: _RenderedRow) -> bool:
    """A rendered row that is itself the label, less up to
    JUNK_LABEL_CUT_WORDS of its words."""
    return (row.text.rstrip(" |").endswith(":") and bool(row.tokens)
            and row.tokens <= candidate.core
            and len(candidate.core - row.tokens) <= JUNK_LABEL_CUT_WORDS)


def lint_junk_or_header_row(stage4: dict, table_rows: list[list[list[str]]],
                            blocks: list[tuple[str, str]] | None = None,
                            stage6_report: dict | None = None) -> list[dict]:
    """Stage-4 entries that are no record of their own, rendered as one
    (EBYSBC E8, E10, E29): a group header, a lead-in label, a date fragment,
    or a dateless repeat of a dated D1 appointment. One finding per entry,
    named by its element_idx_start, quoting the rendered row. A heading stage
    6 consumed into the rows under it (#985, read from `stage6_report`)
    renders no row, and is not read: its name is now in its rows' cells, and
    a short row holding it would otherwise be quoted as the header's
    (NJIKGI 172). A society line stage 6 kept as its own row is read as
    before (`stage6.institution_headings.consumed_headings`)."""
    dated = _dated_ranks(stage4)
    rows = _junk_rendered_rows(table_rows, blocks or [])
    consumed = consumed_headings((stage6_report or {}).get("warnings") or [])
    findings = []
    taken: set[int] = set()
    for raw in stage4.get("entries", []):
        if raw.get("element_idx_start") in consumed:
            continue
        candidate = _junk_candidate(raw, dated)
        if candidate is None:
            continue
        if candidate.shape == JUNK_SHAPE_ROLE_ONLY:
            row = _role_only_row(candidate, rows, taken)
        else:
            row = _junk_row_rendered(candidate, rows)
        if row is None:
            continue
        findings.append(_finding(
            "junk_or_header_row", JUNK_ROW_SEVERITY,
            f"entry {candidate.element_idx} ({candidate.code}): {candidate.shape}: "
            f"{_JUNK_SHAPE_MESSAGES[candidate.shape]}",
            [row.text]))
    return findings


# Lint group_header_context (X6 E8 and E11): a CV's group header -- a society
# or employer line, a course, a dated block, a lead line over a list -- whose
# context never reached the lines below it, so the rows that render lose it.
# junk_or_header_row reports the header row itself; this reports what its
# lines lost. Stage 4 stamps a header's organization on the lines below only
# when stage 3b codes the header T; coded as a record, the header renders as
# a row of its own and every line under it renders without it (X6 KJJVVO-01:
# five societies, 37 records).
#
#   children_lost_header      an organization or institution alone, followed
#                             under its heading by lines of the same family
#                             (society, employer, teaching) that name none;
#                             their rows do not show the header's name
#   role_without_holder       a line that is a bare role and its dates
#                             ('Chair 2010-2011') rendered as the role alone,
#                             without the course, committee or society it was
#                             a role in (RINASX-06). The finding names the
#                             line above when it can hold them, else the
#                             first role: that line may be a date alone or
#                             a sibling (RGUNJV 2987, DTFNOR 31)
#   header_coded_unlike_list  an undated lead line coded unlike the dated
#                             list below it, which shares one code: the lead
#                             line renders alone in one section and its list
#                             in another (IEUPKK-18, RINASX-14)
#   parent_dates_lost         an undated role at an institution, directly
#                             under a dated entry of its section letter: the
#                             block's dates were not carried to it, and its
#                             row shows none (IEUPKK-14, IEUPKK-17)
GROUP_SHAPE_CHILDREN_LOST_HEADER = "children_lost_header"
GROUP_SHAPE_ROLE_WITHOUT_HOLDER = "role_without_holder"
GROUP_SHAPE_HEADER_CODED_UNLIKE_LIST = "header_coded_unlike_list"
GROUP_SHAPE_PARENT_DATES_LOST = "parent_dates_lost"

#: Severity per shape. Measured 2026-10-06 (X6-header in PRECISION.md).
GROUP_HEADER_SEVERITY = MappingProxyType({
    GROUP_SHAPE_CHILDREN_LOST_HEADER: "WARN",
    GROUP_SHAPE_ROLE_WITHOUT_HOLDER: "WARN",
    GROUP_SHAPE_HEADER_CODED_UNLIKE_LIST: "INFO",
    GROUP_SHAPE_PARENT_DATES_LOST: "INFO",
})

_GROUP_SHAPE_MESSAGES = MappingProxyType({
    GROUP_SHAPE_CHILDREN_LOST_HEADER: "a group header's name (an organization or "
                                      "institution) is missing from the rows of the "
                                      "lines under it",
    GROUP_SHAPE_ROLE_WITHOUT_HOLDER: "a role renders alone, without the course, committee "
                                     "or society it was held in",
    GROUP_SHAPE_HEADER_CODED_UNLIKE_LIST: "a lead line is coded unlike the dated list under "
                                          "it, so it renders apart from its list",
    GROUP_SHAPE_PARENT_DATES_LOST: "a role under a dated entry renders with no dates: the "
                                   "block's dates were not carried to it",
})

#: Taxonomy letters a lead line is not read under: Personal Data, the
#: Appendix and the bibliography (see JUNK_ROW_SKIP_LETTERS). A group header
#: and its lines need a family (`_GROUP_FAMILIES`), which none of these has.
GROUP_SKIP_LETTERS = frozenset("AST")

#: Codes whose rows carry the group's name in a cell of their own: a
#: society's offices, committees and memberships; an employer's posts,
#: committees and leadership roles; a teaching institution's courses. A
#: header and its lines must share one family: an honor or a talk under a
#: society line is a list of its own.
_GROUP_FAMILIES = MappingProxyType({
    **dict.fromkeys(("I", "Q1", "Q2", "Q3"), "society"),
    **dict.fromkeys(("D1", "D2", "D3", "G", "L1", "L2", "L3", "O", "P"), "employer"),
    **dict.fromkeys(("K1", "K2", "K3", "K4", "K5"), "teaching"),
})

#: The fields that hold only a role, and the extra date fields a role line
#: carries (a second span after the first).
_GROUP_ROLE_FIELDS = frozenset({"role", "leadership_role", "teaching_role",
                                "membership_type"})
_GROUP_EXTRA_DATE_FIELDS = frozenset({"additional_dates", "additional_periods"})
#: The field that names a committee: dated, a committee line is a membership.
_GROUP_COMMITTEE_FIELD = "committee_name"
#: A role's own word: a K2 'teaching_role' of '<session name>'
#: is a session's name stage 4 filed as a role, and that line names what it
#: is (RINASX 39).
_GROUP_ROLE_WORD_RE = re.compile(
    r"\b(?:(?:vice[- ]|co-?)?(?:chair\w*|president\w*|director)|member|leader|lead"
    r"|coordinator|instructor|lecturer|facilitator|tutor|preceptor|supervisor|mentor"
    r"|organi[sz]er|advis[eo]r|secretary|treasurer|officer|liaison|delegate"
    r"|representative|editor|reviewer|fellow|head|dean|councill?or|trustee|governor"
    r"|moderator|convener|founder)\b", re.IGNORECASE)
#: A role that names what it is held in: 'Chair, <committee>', 'Dean for
#: <area>', 'Director of <program>'. Its row is whole.
_GROUP_ROLE_NAMES_HOLDER_RE = re.compile(r",|\b(?:of|for|on|in|at)\b", re.IGNORECASE)
#: A bare role may hold this many words besides role words (a four-word
#: '<a b c> Leader' role, RINASX 32); more is a name, such as an award a
#: reviewer judged.
GROUP_ROLE_MAX_OTHER_WORDS = 3
#: Words a bare role line may hold besides the role and its dates.
_GROUP_ROLE_LINE_FILLER = frozenset({"and", "to", "present", "current", "ongoing"})
#: Codes whose row needs what a role was held in: a society's or an
#: employer's office, or a role in a course (RINASX-06: 'Course Director').
_GROUP_ROLE_CODES = frozenset({"I", "Q1", "Q2", "Q3", "O", "P",
                               "K1", "K2", "K3", "K4", "K5"})

#: A lead line is short: longer, it is a record with no year.
GROUP_LEAD_MAX_WORDS = 12
#: The list under a lead line: at least this many dated entries in a row,
#: sharing one code.
GROUP_LIST_MIN_ENTRIES = 3
#: A numbered, lettered or bulleted line is an item of a list, not its lead.
_GROUP_ENUMERATED_RE = re.compile(r"^\W*(?:\(?\d{1,3}[.)]|\(?[A-Za-z][.)]\s|[-–•·◦*])")

#: A date with no four-digit year: '3/91', '11/04'. An entry that writes one
#: has dates of its own (QZWBKQ 45), whatever stage 4 read from them.
_GROUP_SHORT_DATE_RE = re.compile(r"\b\d{1,2}/\d{2}\b")
#: The section letters whose undated roles take a dated block's years, and
#: the fields that name such a role and its institution.
_GROUP_DATED_BLOCK_LETTERS = frozenset("DK")
_GROUP_NAME_FIELDS = frozenset({"title", "role", "teaching_role", "activity_title",
                                "course_title"})

#: A row shows a header's name when it holds at least this share of its
#: words: stage 5b and stage 6 respell a name ('Dept.' as 'Department').
GROUP_HEADER_SHOWN_SHARE = 0.5
#: Child entries a finding names in its evidence, and the characters of a
#: list entry's text quoted.
GROUP_EVIDENCE_LIMIT = 3
GROUP_EVIDENCE_TEXT_CHARS = 80


class _GroupEntry(NamedTuple):
    """The stage-4 fields this lint reads, taken once at the boundary."""
    element_idx: object
    code: str
    text: str
    heading: tuple[str, ...]
    fields: dict[str, object]
    #: Whether the text or a date field carries a four-digit year.
    dated: bool
    #: Whether the text carries any date: a year, or a short form ('3/91').
    any_date: bool
    #: Whether stage 2 joined more than one source line into the entry.
    multi_line: bool
    #: The sub-heading name the record says stage 6 filled into the row's
    #: institution or organization cell (#985, `_filled_heading_names`);
    #: "" when none.
    filled_name: str


def _group_entries(stage4: dict, filled_names: Mapping[int, str]) -> list[_GroupEntry]:
    """The entries in source order, each with a position, and with the name
    `filled_names` gives its row by its place in stage 4's entries, if any."""
    entries = []
    for place, raw in enumerate(stage4.get("entries", [])):
        position = _entry_position(raw)
        if position is None:
            continue
        fields = _filled_fields(raw)
        text = str(raw.get("text") or "").strip()
        hierarchy = raw.get("hierarchy")
        dated = bool(_FOUR_DIGIT_YEAR_RE.search(text)) or _has_dated_field(fields)
        try:
            multi_line = float(raw.get("element_idx_end")) > position
        except (TypeError, ValueError):
            multi_line = False
        entries.append((position, _GroupEntry(
            raw.get("element_idx_start"), str(raw.get("taxonomy_code") or ""), text,
            tuple(str(h) for h in hierarchy) if isinstance(hierarchy, list) else (),
            fields, dated, dated or bool(_GROUP_SHORT_DATE_RE.search(text)), multi_line,
            filled_names.get(place, ""))))
    return [entry for _, entry in sorted(entries, key=lambda pair: pair[0])]


def _letter_tokens(text: str) -> frozenset[str]:
    return frozenset(tok for tok in _name_tokens(text) if not tok.isdigit())


def _value_tokens(entry: _GroupEntry, keys: frozenset[str]) -> frozenset[str]:
    """The letter words of the entry's values under `keys`."""
    return frozenset(tok for tok in _field_tokens(entry.fields, keys) if not tok.isdigit())


def _is_group_header(entry: _GroupEntry) -> bool:
    """An organization or institution alone, perhaps placed, and dated only
    by a span: one dated day at a place is a session of its own (see
    `_is_header_only`)."""
    keys = entry.fields.keys()
    return (bool(keys) and keys <= _JUNK_PLACEMENT_FIELDS and bool(keys & _JUNK_HOLDER_FIELDS)
            and (not keys & _JUNK_DATE_FIELDS or "start_date" in keys))


def _is_role_and_dates(entry: _GroupEntry) -> bool:
    keys = entry.fields.keys()
    return bool(keys & _GROUP_ROLE_FIELDS) and keys <= (
        _GROUP_ROLE_FIELDS | _JUNK_DATE_FIELDS | _GROUP_EXTRA_DATE_FIELDS)


def _lost_children(entries: list[_GroupEntry], index: int) -> list[_GroupEntry]:
    """The lines under the header at `index`: same heading, same family, no
    holder of their own. Under a dated header, only bare roles: a dated
    society line is a membership of its own, and the committee after it may
    be another body's (MUHLLD 82, 84 in one flat membership list). Stops at
    the first line that is not one."""
    header = entries[index]
    family = _GROUP_FAMILIES.get(header.code)
    children = []
    for entry in entries[index + 1:]:
        keys = entry.fields.keys()
        if (entry.heading != header.heading or family is None
                or _GROUP_FAMILIES.get(entry.code) != family or not keys
                or keys & _JUNK_HOLDER_FIELDS or keys <= _JUNK_PLACEMENT_FIELDS
                or (header.dated and not _is_role_and_dates(entry))):
            break
        children.append(entry)
    return children


def _rows_showing(entry: _GroupEntry, core: frozenset[str],
                  rows: list[_RenderedRow]) -> list[_RenderedRow]:
    """The rows showing every `core` word and every year the entry's
    fields hold."""
    if not core:
        return []
    years = frozenset(_FOUR_DIGIT_YEAR_RE.findall(" ".join(
        str(entry.fields[key]) for key in entry.fields.keys() & _JUNK_DATE_FIELDS)))
    return [row for row in rows if core <= row.tokens and years <= row.tokens]


def _tightest_row(shown: list[_RenderedRow], allowed: frozenset[str]) -> _RenderedRow | None:
    """Of `shown`, the row with the fewest words beyond `allowed`: a short
    role like 'Chair' also shows inside longer rows."""
    return min(shown, key=lambda row: len(_letter_tokens(row.text) - allowed), default=None)


def _entry_row(entry: _GroupEntry, core: frozenset[str], allowed: frozenset[str],
               rows: list[_RenderedRow]) -> _RenderedRow | None:
    """The entry's rendered row, or None when no row shows it."""
    return _tightest_row(_rows_showing(entry, core, rows), allowed)


def _child_lost_header(child: _GroupEntry, header_name: frozenset[str],
                       rows: list[_RenderedRow]) -> _RenderedRow | None:
    """The child's rendered row, when no row showing the child shows the
    header's name (at GROUP_HEADER_SHOWN_SHARE of its words); else None.
    Any row, not only the tightest: a short child ('Assistant Professor')
    also shows inside another entry's row, and its own row may be the one
    that carries the name (ATUVAL 95)."""
    core = _value_tokens(child, frozenset(child.fields) - _JUNK_DATE_FIELDS)
    shown = _rows_showing(child, core, rows)
    if any(_shows_name(header_name, row) for row in shown):
        return None
    return _tightest_row(shown, core)


def _shows_name(name: frozenset[str], row: _RenderedRow) -> bool:
    """Whether the row shows the name, at GROUP_HEADER_SHOWN_SHARE of its
    words."""
    return len(name & row.tokens) >= len(name) * GROUP_HEADER_SHOWN_SHARE


def _prints_filled_name(entry: _GroupEntry, rows: list[_RenderedRow]) -> bool:
    """Whether a row showing the entry shows the name stage 6 filled into it
    (#985): the record says what stage 6 wrote, a row what printed."""
    core = _value_tokens(entry, frozenset(entry.fields) - _JUNK_DATE_FIELDS)
    name = _letter_tokens(entry.filled_name)
    return any(_shows_name(name, row) for row in _rows_showing(entry, core, rows))


def _is_bare_role(entry: _GroupEntry) -> bool:
    """A line that is a role and its dates, and nothing more."""
    if entry.code not in _GROUP_ROLE_CODES or not _is_role_and_dates(entry):
        return False
    role = _value_tokens(entry, frozenset(_GROUP_ROLE_FIELDS))
    role_text = " ".join(str(entry.fields[key]) for key in entry.fields.keys() & _GROUP_ROLE_FIELDS)
    other_words = [word for word in _NAME_WORD_RE.findall(role_text)
                   if not _GROUP_ROLE_WORD_RE.fullmatch(word)]
    return (bool(role) and _letter_tokens(entry.text) <= role | _GROUP_ROLE_LINE_FILLER
            and bool(_GROUP_ROLE_WORD_RE.search(role_text))
            and not _GROUP_ROLE_NAMES_HOLDER_RE.search(role_text)
            and len(other_words) <= GROUP_ROLE_MAX_OTHER_WORDS)


def _bare_role_row(entry: _GroupEntry, rows: list[_RenderedRow],
                   taken: set[int]) -> _RenderedRow | None:
    """The first row no other entry took that shows the role and no other
    word; it joins `taken`."""
    role = _value_tokens(entry, frozenset(_GROUP_ROLE_FIELDS))
    for i, row in enumerate(rows):
        if i not in taken and frozenset(t for t in row.tokens if not t.isdigit()) - \
                _GROUP_ROLE_LINE_FILLER == role:
            taken.add(i)
            return row
    return None


def _states_its_role(entry: _GroupEntry) -> bool:
    """A role the text itself writes, beside what it is held in ('Chair,
    <campaign>'): a record of its own, not a lead line (WYMVGU 492)."""
    role_keys = entry.fields.keys() & (_GROUP_ROLE_FIELDS | {"title"})
    text = _letter_tokens(entry.text)
    return "," in entry.text and any(
        _letter_tokens(str(entry.fields[key])) <= text for key in role_keys)


def _is_lead_line(entry: _GroupEntry) -> bool:
    """An undated short line that is no list item and states no role. A
    line ending in ':' is junk_or_header_row's label."""
    return (entry.code[:1] not in GROUP_SKIP_LETTERS and not entry.dated
            and not entry.text.endswith(":")
            and len(entry.text.split()) <= GROUP_LEAD_MAX_WORDS
            and not _GROUP_ENUMERATED_RE.match(entry.text)
            and not _states_its_role(entry))


def _list_code(entries: list[_GroupEntry], index: int) -> str | None:
    """The one code of the dated list directly under the lead line at
    `index`, when it differs from the lead line's section letter."""
    lead = entries[index]
    below = entries[index + 1:index + 1 + GROUP_LIST_MIN_ENTRIES]
    codes = {entry.code for entry in below}
    if (len(below) < GROUP_LIST_MIN_ENTRIES or len(codes) != 1
            or any(entry.heading != lead.heading or not entry.dated for entry in below)):
        return None
    code = codes.pop()
    return code if code[:1] not in GROUP_SKIP_LETTERS | {lead.code[:1]} else None


def _undated_role_at_institution(entry: _GroupEntry) -> bool:
    keys = entry.fields.keys()
    return (entry.code[:1] in _GROUP_DATED_BLOCK_LETTERS and not entry.any_date
            and bool(keys & _GROUP_NAME_FIELDS) and bool(keys & _JUNK_HOLDER_FIELDS)
            and not _GROUP_ENUMERATED_RE.match(entry.text))


def _dated_parent(entries: list[_GroupEntry], index: int) -> int | None:
    """The index of the dated block of the same section letter directly
    above the entry at `index`, past undated roles like it; None when
    another line comes first. A block is a dated entry stage 2 joined from
    several source lines (IEUPKK 64: the dates, the rank, the department,
    the school), or a dated group header: one dated line above an undated
    one is a list whose next line has no date in the source (RNKYST 18-21,
    WWSEWY 27-28)."""
    entry = entries[index]
    for above_index in range(index - 1, -1, -1):
        above = entries[above_index]
        if above.heading != entry.heading or above.code[:1] != entry.code[:1]:
            return None
        if above.dated:
            is_block = above.multi_line or _is_group_header(above)
            return above_index if is_block and not _GROUP_ENUMERATED_RE.match(above.text) else None
        if not _undated_role_at_institution(above):
            return None
    return None


class _GroupHit(NamedTuple):
    """One finding before it is built: the shape, the entry it is about,
    and its lines, each with its rendered row (or, for a lead line's list,
    its text)."""
    shape: str
    subject: _GroupEntry
    members: list[tuple[_GroupEntry, str]]


def _group_message(hit: _GroupHit) -> tuple[str, str, list[str]]:
    """(severity, message, evidence) of one finding, quoting up to
    GROUP_EVIDENCE_LIMIT of its lines."""
    plural = len(hit.members) != 1
    if hit.shape == GROUP_SHAPE_HEADER_CODED_UNLIKE_LIST:
        count = ""
    elif hit.shape == GROUP_SHAPE_ROLE_WITHOUT_HOLDER:
        count = f"; {len(hit.members)} role line{'s' if plural else ''}"
    else:
        count = f"; {len(hit.members)} entr{'ies' if plural else 'y'} below it"
    # A role finding named by its first role quotes the roles after it, so
    # no entry is named twice; a lone role still quotes its own row. A lead
    # line quotes its own row first, on purpose.
    quoted = hit.members
    if hit.shape == GROUP_SHAPE_ROLE_WITHOUT_HOLDER:
        quoted = [member for member in hit.members if member[0] is not hit.subject] or quoted
    return (GROUP_HEADER_SEVERITY[hit.shape],
            f"entry {hit.subject.element_idx} ({hit.subject.code}): {hit.shape}: "
            f"{_GROUP_SHAPE_MESSAGES[hit.shape]}{count}",
            [f"entry {entry.element_idx} ({entry.code}): {shown}"
             for entry, shown in quoted[:GROUP_EVIDENCE_LIMIT]])


def _children_lost_header_hits(entries: list[_GroupEntry], rows: list[_RenderedRow],
                                   reported: set[int]) -> list[_GroupHit]:
    hits = []
    for index, header in enumerate(entries):
        if not _is_group_header(header):
            continue
        header_name = _value_tokens(header, _JUNK_HOLDER_FIELDS)
        lost = []
        for offset, child in enumerate(_lost_children(entries, index), index + 1):
            row = _child_lost_header(child, header_name, rows)
            if row is not None:
                lost.append((child, row.text))
                reported.add(offset)
        if lost:
            hits.append(_GroupHit(GROUP_SHAPE_CHILDREN_LOST_HEADER, header, lost))
    return hits


def _role_without_holder_hits(entries: list[_GroupEntry], rows: list[_RenderedRow],
                                  reported: set[int]) -> list[_GroupHit]:
    """One finding per run of bare roles under a line of their heading,
    named by the line above when it can hold them (a course, committee or
    society line: RINASX 29 over 30-34), else by the run's first role. A
    bare role whose row prints the sub-heading name stage 6 filled in (#985)
    is passed over: it takes no row and does not end the run, as when no
    row showed its role alone. Read as a bare role, it took another entry's
    headless row of the same role (ZDCXIV 333)."""
    hits = []
    taken: set[int] = set()
    above: _GroupEntry | None = None
    run: list[tuple[_GroupEntry, str]] = []
    for index, entry in enumerate(entries):
        if entry.filled_name and _is_bare_role(entry) and _prints_filled_name(entry, rows):
            continue
        if not _is_bare_role(entry) or index in reported:
            if run:
                hits.append(_role_run_hit(above, run))
            above, run = entry, []
            continue
        row = _bare_role_row(entry, rows, taken)
        if row is not None and above is not None and above.heading == entry.heading:
            run.append((entry, row.text))
    if run:
        hits.append(_role_run_hit(above, run))
    return hits


def _holds_roles(entry: _GroupEntry) -> bool:
    """Whether a line can be what the bare roles under it were held in: it
    names something besides its dates, holds no role of its own, and is no
    dated committee line. A date-only line (RGUNJV 2987) or a sibling role
    line (DTFNOR 31) cannot; a dated committee is a membership of its own,
    and the offices after it may be its society's (DUTAVD 78, PFBSNH 82)."""
    keys = entry.fields.keys()
    return (bool(keys - _JUNK_DATE_FIELDS - _JUNK_OTHER_DATE_FIELDS - _GROUP_EXTRA_DATE_FIELDS)
            and not keys & _GROUP_ROLE_FIELDS
            and not (entry.dated and _GROUP_COMMITTEE_FIELD in keys))


def _role_run_hit(above: _GroupEntry | None,
                  run: list[tuple[_GroupEntry, str]]) -> _GroupHit:
    subject = above if above is not None and _holds_roles(above) else run[0][0]
    return _GroupHit(GROUP_SHAPE_ROLE_WITHOUT_HOLDER, subject, run)


def _header_coded_unlike_list_hits(entries: list[_GroupEntry],
                                       rows: list[_RenderedRow]) -> list[_GroupHit]:
    hits = []
    for index, lead in enumerate(entries):
        if not _is_lead_line(lead) or _list_code(entries, index) is None:
            continue
        allowed = _value_tokens(lead, frozenset(lead.fields)) | _letter_tokens(lead.text)
        core = _value_tokens(lead, frozenset(lead.fields)) & _letter_tokens(lead.text)
        row = _entry_row(lead, core, allowed, rows)
        if (row is not None and not row.has_year
                and len(_letter_tokens(row.text) - allowed) <= JUNK_ROW_EXTRA_WORDS):
            below = entries[index + 1:index + 1 + GROUP_LIST_MIN_ENTRIES]
            hits.append(_GroupHit(
                GROUP_SHAPE_HEADER_CODED_UNLIKE_LIST, lead,
                [(lead, row.text)] + [(entry, entry.text[:GROUP_EVIDENCE_TEXT_CHARS])
                                           for entry in below[:GROUP_EVIDENCE_LIMIT - 1]]))
    return hits


def _parent_dates_lost_hits(entries: list[_GroupEntry],
                                rows: list[_RenderedRow]) -> list[_GroupHit]:
    """One finding per dated parent, naming its undated roles."""
    by_parent: dict[int, list[tuple[_GroupEntry, str]]] = {}
    for index, entry in enumerate(entries):
        if not _undated_role_at_institution(entry):
            continue
        parent = _dated_parent(entries, index)
        if parent is None:
            continue
        row = _entry_row(entry, _value_tokens(entry, _GROUP_NAME_FIELDS),
                         _value_tokens(entry, frozenset(entry.fields)), rows)
        if row is not None and not row.has_year:
            by_parent.setdefault(parent, []).append((entry, row.text))
    return [_GroupHit(GROUP_SHAPE_PARENT_DATES_LOST, entries[parent], members)
            for parent, members in by_parent.items()]


def lint_group_header_context(stage4: dict, table_rows: list[list[list[str]]],
                              blocks: list[tuple[str, str]] | None = None,
                              stage6_report: dict | None = None) -> list[dict]:
    """Lines whose group header's context did not reach their rendered rows
    (X6 E8, E11): one finding per header, lead line or dated parent, named
    by its element_idx_start, quoting up to three of its lines' rows. A row
    stage 6 filled from a sub-heading, consumed or kept (#985, read from
    `stage6_report`), carries that heading's name; when it prints it, the
    row is no headless role (`_role_without_holder_hits`)."""
    entries = _group_entries(stage4, _filled_heading_names(stage4, stage6_report))
    rows = _junk_rendered_rows(table_rows, blocks or [])
    reported: set[int] = set()
    hits = (_children_lost_header_hits(entries, rows, reported)
            + _role_without_holder_hits(entries, rows, reported)
            + _header_coded_unlike_list_hits(entries, rows)
            + _parent_dates_lost_hits(entries, rows))
    return [_finding("group_header_context", *_group_message(hit)) for hit in hits]


# Lint fanout_cell_residue (#1445; EOAHMI DUTAVD-01, WYMVGU-01, BRUSUZ-01): a
# record stage 6 fanned out of a multi-record entry (`STAGE4_RECORDS_KEY`,
# #1406) whose table row prints leftover text of the parent entry in a name,
# organization or committee cell. Before #1449 the last record kept the
# parent's whole line, and a renderer that fell back to the text for an empty
# cell printed the other records again: the first two terms' years as the
# organization of a third term, or '93 <first role>' (the sibling's role and
# the tail of '1992-93') beside the second role. #1449 fixed the fallbacks it
# knew of; this lint guards the shape in any grid table, for any code.
#
#   sibling_year   a year another record of the entry holds, and this one
#                  does not
#   year_stub      a two-digit tail of one of the entry's years ('93')
#   bare_to        a cell that opens or ends on the range word 'to'
#   built_line     a built record line ('<role> | 1981 | 1981') in one cell
#   sibling_value  another record's value (its role, venue, committee) with
#                  more text around it
#
# A row is a record's when more of its cells equal that record's values (and
# its date cell that record's years) than any other record's; a tie is no
# one's row. A cell is read only when every word of it is in the parent's
# text: the residue came from there, and a cell stage 5b or a default filled
# is not leftover text. A record's own years in its name cell are not read:
# a renderer that prints a whole line in its name cell does that to every
# entry (EBYSBC MQSUIC 611), not only to split ones.
FANOUT_RESIDUE_SIBLING_YEAR = "sibling_year"
FANOUT_RESIDUE_YEAR_STUB = "year_stub"
FANOUT_RESIDUE_BARE_TO = "bare_to"
FANOUT_RESIDUE_BUILT_LINE = "built_line"
FANOUT_RESIDUE_SIBLING_VALUE = "sibling_value"

#: Severity of every finding. Measured 2026-10-05 (FAN-RES in PRECISION.md):
#: every hit on the dev-248 render and on the 102 fresh dev renders was read
#: against its stage-4 entry and its rendered row.
FANOUT_RESIDUE_SEVERITY = "WARN"
#: Stage 6 fans an entry out at this many records (`fan_out._MIN_RECORDS`).
FANOUT_RESIDUE_MIN_RECORDS = 2
#: Rendered rows quoted per finding.
FANOUT_RESIDUE_EVIDENCE_LIMIT = 3
#: A year's tail as a CV abbreviates a range's end ('1992-93').
FANOUT_YEAR_STUB_DIGITS = 2
#: The range word a cut date leaves behind ('1990 to').
FANOUT_RANGE_WORD = "to"
#: A sibling value counts only with a word this long: a bare 'Dr' or a
#: number is no value of its own.
FANOUT_SIBLING_MIN_WORD_CHARS = 3
#: A grid table's date column, by its header ('Dates (yyyy-yyyy)', 'Year
#: Awarded', 'Date of issue'). A table with none is a label/value table, one
#: record per table, which has no row to misplace text in.
_DATE_HEADER_RE = re.compile(r"\bdates?\b|\byears?\b", re.IGNORECASE)
_LETTER_WORD_RE = re.compile(r"[^\W\d_]+")


class _SplitRecord(NamedTuple):
    """One stage-4 record: its non-date values as rendered cells read them
    (`norm`), their words, and its years."""
    values: frozenset[str]
    tokens: frozenset[str]
    years: frozenset[str]
    value_tokens: tuple[frozenset[str], ...]


class _SplitEntry(NamedTuple):
    """A multi-record stage-4 entry: its records, every year they hold, and
    the words of the parent's text."""
    element_idx: object
    code: str
    records: tuple[_SplitRecord, ...]
    years: frozenset[str]
    text_tokens: frozenset[str]


def _split_record(record: Mapping) -> _SplitRecord:
    values = [str(value) for key, value in record.items()
              if isinstance(value, (str, int, float)) and str(value).strip()
              and not _fan_out_date_key(key)]
    years = frozenset(year for key, value in record.items() if _fan_out_date_key(key)
                      for year in _FOUR_DIGIT_YEAR_RE.findall(str(value or "")))
    value_tokens = tuple(frozenset(_name_tokens(value)) for value in values)
    return _SplitRecord(frozenset(norm(value) for value in values if _name_tokens(value)),
                        frozenset().union(*value_tokens), years, value_tokens)


def _split_entries(stage4: dict) -> list[_SplitEntry]:
    """The entries stage 4 kept two or more records for."""
    entries = []
    for raw in stage4.get("entries", []):
        fields = raw.get("extracted_fields")
        records = fields.get(STAGE4_RECORDS_KEY) if isinstance(fields, Mapping) else None
        if (not isinstance(records, list) or len(records) < FANOUT_RESIDUE_MIN_RECORDS
                or not all(isinstance(record, Mapping) for record in records)):
            continue
        split = tuple(_split_record(record) for record in records)
        entries.append(_SplitEntry(
            raw.get("element_idx_start"), str(raw.get("taxonomy_code") or ""), split,
            frozenset().union(*(record.years for record in split)),
            frozenset(_name_tokens(str(raw.get("text") or "")))))
    return entries


def _row_record(entry: _SplitEntry, cells: list[str], date_years: set[str]) -> int | None:
    """The index of the one record this row renders, or None: no record's
    value is a cell of it, or two records match it equally well."""
    scores = []
    for record in entry.records:
        exact = sum(1 for cell in cells if norm(cell) in record.values)
        dated = bool(exact) and bool(record.years) and record.years == date_years
        scores.append(exact + dated)
    best = max(scores)
    if not best or scores.count(best) > 1:
        return None
    index = scores.index(best)
    years = entry.records[index].years
    return None if years and not years & date_years else index


def _sibling_value_in(cell_tokens: frozenset[str], record: _SplitRecord,
                      siblings: list[_SplitRecord]) -> bool:
    """Whether the cell holds another record's value, with more around it:
    a cell that IS that value is a value both records render (a default
    role, a shared organization)."""
    return any(tokens and not tokens <= record.tokens and tokens < cell_tokens
               and any(len(tok) >= FANOUT_SIBLING_MIN_WORD_CHARS and not tok.isdigit()
                       for tok in tokens)
               for sibling in siblings for tokens in sibling.value_tokens)


def _cell_residue(cell: str, entry: _SplitEntry, index: int) -> list[str]:
    """The residue shapes in one cell of the row of record `index`."""
    tokens = frozenset(_name_tokens(cell))
    if not tokens or not tokens <= entry.text_tokens:
        return []
    record = entry.records[index]
    shapes = []
    if set(_FOUR_DIGIT_YEAR_RE.findall(cell)) & (entry.years - record.years - record.tokens):
        shapes.append(FANOUT_RESIDUE_SIBLING_YEAR)
    if any(len(tok) == FANOUT_YEAR_STUB_DIGITS and tok.isdigit() and tok not in record.tokens
           and any(year.endswith(tok) for year in entry.years) for tok in tokens):
        shapes.append(FANOUT_RESIDUE_YEAR_STUB)
    words = _LETTER_WORD_RE.findall(norm(cell))
    if (words and FANOUT_RANGE_WORD in (words[0], words[-1])
            and FANOUT_RANGE_WORD not in record.tokens):
        shapes.append(FANOUT_RESIDUE_BARE_TO)
    parts = [part.strip() for part in cell.split(TABLE_ROW_JOINER.strip())]
    if len(parts) > 1 and any(_FOUR_DIGIT_YEAR_RE.fullmatch(part) for part in parts):
        shapes.append(FANOUT_RESIDUE_BUILT_LINE)
    siblings = [other for i, other in enumerate(entry.records) if i != index]
    if _sibling_value_in(tokens, record, siblings):
        shapes.append(FANOUT_RESIDUE_SIBLING_VALUE)
    return shapes


def _table_residue(entry: _SplitEntry, table: list[list[str]]) -> list[tuple[str, list[str]]]:
    """Each row of a grid table that one of the entry's records renders with
    residue: the row joined, and its shapes."""
    if not table:
        return []
    date_cols = {i for i, head in enumerate(table[0]) if _DATE_HEADER_RE.search(head)}
    if not date_cols:
        return []
    found = []
    for row in table[1:]:
        cells = [cell for i, cell in enumerate(row) if cell.strip() and i not in date_cols]
        date_years = set(_FOUR_DIGIT_YEAR_RE.findall(
            " ".join(cell for i, cell in enumerate(row) if i in date_cols)))
        index = _row_record(entry, cells, date_years) if cells else None
        if index is None:
            continue
        shapes = [shape for cell in cells if norm(cell) not in entry.records[index].values
                  for shape in _cell_residue(cell, entry, index)]
        if shapes:
            found.append((TABLE_ROW_JOINER.join(c for c in row if c.strip()), shapes))
    return found


def lint_fanout_cell_residue(stage4: dict,
                             table_rows: list[list[list[str]]]) -> list[dict]:
    """Records of a multi-record entry whose table row prints the parent's
    leftover text -- another record's years or value, a cut year, a range
    word, a built line -- in a name, organization or committee cell (#1445).
    One finding per entry, named by its element_idx_start, quoting rows."""
    findings = []
    for entry in _split_entries(stage4):
        rows = [found for table in table_rows for found in _table_residue(entry, table)]
        if not rows:
            continue
        shapes = sorted({shape for _, row_shapes in rows for shape in row_shapes})
        findings.append(_finding(
            "fanout_cell_residue", FANOUT_RESIDUE_SEVERITY,
            f"entry {entry.element_idx} ({entry.code}): {', '.join(shapes)}: a record "
            f"split from this entry prints the entry's leftover text in a name, "
            f"organization or committee cell",
            list(dict.fromkeys(text for text, _ in rows))[:FANOUT_RESIDUE_EVIDENCE_LIMIT]))
    return findings
# identical_rendered_rows (EOAHMI recheck: QTATUP-04, BRUSUZ-01): rows of one
# rendered table that a reader cannot tell apart. `duplicate_records` cannot
# see them: its block rule compares enumerated paragraphs, and `blocks` holds
# a whole table as one block; its record rule pairs citations and grants by
# title, and each grant is a table of its own. Stage 4 says what the rows
# are. A row is matched to the stage-4 records whose words hold all of the
# row's words, and fires in two shapes:
#   - distinct_records: identical rows whose matched records disagree on a
#     field both fill, so the row hides what tells them apart: a talk given
#     on seven dates rendered as seven year-only rows (QTATUP 980).
#   - fused_repeat: a multi-record entry whose whole text renders as one
#     row while one of its records also renders as its own row, so that
#     record shows twice (BRUSUZ 228, 249, 265 on the dev-248 render).
# Identical rows whose records agree are silent: the CV lists that record
# twice ("31." and "32." with one text, or a membership under two headings),
# and the document repeats it faithfully. A third shape, fewer matched
# records than identical rows, was measured and dropped: its 3 hits on the
# 102 dev renders were all a membership the CV lists twice, one copy with an
# open year to which stage 6 adds "Present", so only one copy matched.

#: A row with fewer words than this (`_name_tokens`) is not compared: a
#: bare year or a lone word repeats by design.
IDENTICAL_ROW_MIN_WORDS = 2
#: A stage-4 entry whose `stage4_records` holds at least this many records
#: is one source line stage 4 split; only such an entry can render fused.
IDENTICAL_ROW_MIN_RECORDS = 2
#: The fused row must carry at least this much of the entry's text (letters
#: and digits only), so a two-word entry cannot match a row by chance. On
#: the 111 measured runs any floor up to 26 gives the same hits; the
#: shortest fused entry found, DUTAVD 79 (26), is a true one.
IDENTICAL_ROW_FUSED_MIN_CHARS = 20
IDENTICAL_ROW_SEVERITY = "WARN"
#: A finding quotes the row and, for at most this many of its records, the
#: values the row hides.
IDENTICAL_ROW_EVIDENCE_RECORDS = 3
#: Stage-4 bookkeeping and formatted copies: none tells one record from
#: another.
_IDENTICAL_ROW_IGNORED_FIELDS = frozenset({
    STAGE4_RECORDS_KEY, "target_name", "formatted_text", "formatting_source",
    "formatted_citation"})
#: Words stage 6 writes into a row that no field holds: the open end of a
#: date range with no end ("2013-Present" from start_date 2013).
_IDENTICAL_ROW_RENDER_WORDS = frozenset({"present"})
_NON_ALNUM_RE = re.compile(r"[\W_]+")

IDENTICAL_SHAPE_DISTINCT = "distinct_records"
IDENTICAL_SHAPE_FUSED = "fused_repeat"


class _IdenticalRowRecord(NamedTuple):
    """One stage-4 record: its entry, its words, and its filled field
    values, which tell it from another record."""
    element_idx: object
    code: str
    tokens: frozenset[str]
    values: Mapping[str, str]


def _identical_row_record(entry: _FieldsEntry, fields: Mapping) -> _IdenticalRowRecord:
    values = {key: norm(str(value)) for key, value in fields.items()
              if key not in _IDENTICAL_ROW_IGNORED_FIELDS
              and value not in (None, "", [], {})}
    return _IdenticalRowRecord(entry.element_idx, entry.code,
                               frozenset(_name_tokens(" ".join(values.values()))),
                               MappingProxyType(values))


def _split_records(fields: Mapping) -> list[Mapping]:
    """The records of a multi-record entry, or [] for a one-record entry."""
    children = fields.get(STAGE4_RECORDS_KEY)
    records = ([child for child in children if isinstance(child, Mapping)]
               if isinstance(children, list) else [])
    return records if len(records) >= IDENTICAL_ROW_MIN_RECORDS else []


def _identical_row_records(stage4: dict) -> list[_IdenticalRowRecord]:
    records = []
    for entry in _fields_entries(stage4):
        children = _split_records(entry.fields) or [entry.fields]
        records += [_identical_row_record(entry, child) for child in children]
    return records


def _table_row_text(row: list[str]) -> str:
    """A table row's distinct non-empty cells, whitespace collapsed, joined
    with TABLE_ROW_JOINER (a merged cell repeats in `row`)."""
    cells = dict.fromkeys(" ".join(cell.split()) for cell in row if cell.strip())
    return TABLE_ROW_JOINER.join(cells)


def _row_words(text: str) -> set[str]:
    return _name_tokens(text) - _IDENTICAL_ROW_RENDER_WORDS


def _disagreeing_fields(records: list[_IdenticalRowRecord]) -> list[str]:
    """The fields two of `records` fill with different values, sorted. A
    field only one of them fills is no disagreement: "2007" beside
    "2007-present" can be one membership listed twice."""
    return sorted({key for i, first in enumerate(records) for second in records[i + 1:]
                   for key in first.values.keys() & second.values.keys()
                   if first.values[key] != second.values[key]})


def _distinct_records_message(text: str, count: int, matched: list[_IdenticalRowRecord],
                              fields: list[str]) -> tuple[str, list[str]]:
    """Message and evidence for identical rows standing for `matched`
    records that differ in `fields`: the row, then the values it hides."""
    first = matched[0]
    others = ", ".join(str(idx) for idx in dict.fromkeys(
        record.element_idx for record in matched[1:]) if idx != first.element_idx)
    shown = [f"entry {record.element_idx}: " + "; ".join(
        f"{key}={record.values.get(key, '')}" for key in fields)
        for record in matched[:IDENTICAL_ROW_EVIDENCE_RECORDS]]
    return (f"entry {first.element_idx} ({first.code}): {IDENTICAL_SHAPE_DISTINCT}: "
            f"{count} identical rows in one table stand for {len(matched)} stage-4 "
            f"records{' (also entries ' + others + ')' if others else ''} that differ in "
            f"{', '.join(fields)}; the row hides what tells them apart", [text] + shown)


def _distinct_record_rows(table_rows: list[list[list[str]]],
                          records: list[_IdenticalRowRecord]) -> list[tuple[str, list[str]]]:
    """(message, evidence) per group of identical rows in one table whose
    matched records disagree."""
    found = []
    for table in table_rows:
        counts = Counter(_table_row_text(row) for row in table)
        for text, count in counts.items():
            words = _row_words(text)
            if count < 2 or len(words) < IDENTICAL_ROW_MIN_WORDS:
                continue
            matched = [record for record in records if words <= record.tokens]
            fields = _disagreeing_fields(matched)
            if fields:
                found.append(_distinct_records_message(text, count, matched, fields))
    return found


def _fused_repeat(texts: list[str], key: str, own: list[frozenset[str]]
                  ) -> tuple[str, str] | None:
    """(record row, fused row) when one row of `texts` carries the entry's
    whole text (`key`) and another, the nearest, is one of its records."""
    fused = next((i for i, text in enumerate(texts)
                  if key in _NON_ALNUM_RE.sub("", norm(text))), None)
    if fused is None:
        return None
    fused_words = _row_words(texts[fused])
    repeats = [i for i, text in enumerate(texts) if i != fused
               and len(_row_words(text)) >= IDENTICAL_ROW_MIN_WORDS
               and _row_words(text) <= fused_words
               and any(_row_words(text) <= tokens for tokens in own)]
    if not repeats:
        return None
    return texts[min(repeats, key=lambda i: abs(i - fused))], texts[fused]


def _fused_repeat_rows(stage4: dict, table_rows: list[list[list[str]]]
                       ) -> list[tuple[str, list[str]]]:
    """(message, evidence) per multi-record entry rendered fused beside one
    of its own records."""
    found = []
    for entry in _fields_entries(stage4):
        children = _split_records(entry.fields)
        key = _NON_ALNUM_RE.sub("", norm(entry.text))
        if not children or len(key) < IDENTICAL_ROW_FUSED_MIN_CHARS:
            continue
        own = [_identical_row_record(entry, child).tokens for child in children]
        for table in table_rows:
            pair = _fused_repeat([_table_row_text(row) for row in table], key, own)
            if pair is not None:
                found.append((
                    f"entry {entry.element_idx} ({entry.code}): {IDENTICAL_SHAPE_FUSED}: "
                    f"the entry's whole text renders as one row while one of its "
                    f"{len(children)} records also renders as its own row", list(pair)))
    return found


def lint_identical_rendered_rows(stage4: dict,
                                 table_rows: list[list[list[str]]]) -> list[dict]:
    """Rows of one rendered table a reader cannot tell apart, where stage 4
    shows distinct records, or one record rendered twice (EOAHMI QTATUP-04,
    BRUSUZ-01). One finding per group of identical rows, or per fused
    entry, quoting the rows. Reads the docx's table rows (`w:ins` text
    included) and stage 4."""
    found = (_distinct_record_rows(table_rows, _identical_row_records(stage4))
             + _fused_repeat_rows(stage4, table_rows))
    return [_finding("identical_rendered_rows", IDENTICAL_ROW_SEVERITY, message, evidence)
            for message, evidence in found]


# Lint 14bd, cross_section_duplicate (#1435; MIX11 MJQYFH-04/05, MOCDRL-07/08,
# OXCCQM-16, KGXMLK-17, ZDKMKD-12): one fact the CV states under two of its
# own top-level headings, rendered twice. The owner decided (2026-10-30) that
# such a fact renders once, in the template-correct section. Neither
# duplicate lint sees it: `duplicate_records` pairs only citations and
# grants, and `identical_rendered_rows` keeps quiet on identical rows whose
# records agree, and compares no rows that read differently. Two stage-4
# records (an entry, or each record of a split entry) are one fact when
#   - their entries sit under different top-level source headings (the same
#     heading twice is the CV's own list, #446's to judge),
#   - they state the same years (first and last), and
#   - they share a grant or award number, or the words of their fields other
#     than place and funder that they share are most of each one's weight
#     (`_one_fact`), each word weighted by how few of the CV's entries use
#     it, and a role when either names one.
# A pair fires only when the words they share render in two or three rows
# (or record-shaped paragraphs) of the document outside the Appendix: a copy
# stage 6's dedup dropped is not on the page. Precision: CSD-1 in
# doctor/PRECISION.md (348 of 407 hand-labelled findings true). Publications, talks and the
# Appendix are out (`CROSS_SECTION_SKIPPED_CODES`): a talk repeats by design,
# and `duplicate_records` owns citations. A grant that is both a funding
# table and an award row is in: the owner's ruling counts it as one fact.

#: Codes never compared: personal data, employment status, effort, research
#: activities and the summary, talks, publications, the Appendix.
CROSS_SECTION_SKIPPED_CODES = ("A", "E", "J", "M1", "R", "S", "T")
#: Fields that say where a record was, not what it was: two records sharing
#: only these are two facts at one place (a degree and a teaching post at
#: one university, OXCCQM 12/48).
_CROSS_SECTION_PLACE_FIELDS = frozenset({
    "institution", "location", "city", "state", "country", "address",
    "department", "division_department", "division",
    # Who gave an award or a grant: an award and a membership of one
    # society are two facts (2068 47/1120 on the farm).
    "granting_body", "agency", "funding_agency", "sponsor", "funder",
})
#: Words that name no fact on their own.
_CROSS_SECTION_STOPWORDS = frozenset({
    "and", "of", "the", "for", "in", "at", "to", "on", "with", "by", "an", "or",
    "present", "current", "university", "department", "school", "college",
    "medicine", "medical", "hospital", "center", "centre", "institute",
})
#: A number shorter than this (a volume, a count) is no word of a fact; a
#: grant or award number is.
CROSS_SECTION_MIN_NUMBER_DIGITS = 5
#: Shared words a pair needs, at the least.
CROSS_SECTION_MIN_SHARED = 2
#: The weighted share of the shorter record's words the pair must share.
CROSS_SECTION_MIN_OVERLAP = 0.6
#: ... and of the longer one's: a residency beside a committee of that
#: residency shares the residency's words, which are all of the residency
#: and little of the committee (2071 11/171 on the farm).
CROSS_SECTION_MIN_LARGER_OVERLAP = 0.5
#: What someone was or did, by stem: two records that each name a role and
#: share none are two facts at one place (a society's councilor and its
#: finance committee member; a fellowship and a lectureship in its track),
#: however many other words they share.
_CROSS_SECTION_ROLE_PREFIXES = (
    "direct", "codirect", "chair", "president", "member", "represent", "lectur",
    "instruct", "coordinat", "committee", "council", "fellow", "residen", "chief",
    "lead", "founder", "editor", "review", "faculty", "advis", "mentor", "particip",
    "organiz", "course", "treasur", "secretar", "officer", "dean", "head", "manag",
    "liaison", "award", "prize", "scholar", "professor", "trainee", "intern",
    "student", "speaker", "moderat", "judge", "examin", "consult", "attending",
    "physician", "associate", "assistant",
)
#: The weighted share of the shared words a rendered row must hold.
CROSS_SECTION_RENDER_SHARE = 0.8
#: More rows than this holding the shared words means they name a place or
#: a programme many rows share, not one fact.
CROSS_SECTION_MAX_COPIES = 3
#: A paragraph longer than this is a summary or a narrative, not a record.
CROSS_SECTION_MAX_PARAGRAPH_CHARS = 300
CROSS_SECTION_SEVERITY = "WARN"
#: Evidence quotes each copy, cut to this many characters.
CROSS_SECTION_EVIDENCE_CHARS = 120


class _CrossSectionRecord(NamedTuple):
    """One stage-4 record as this lint compares it."""
    element_idx: object
    code: str
    heading: str
    years: tuple[str, str]
    tokens: frozenset[str]
    #: The words of its fields other than where it was (`_CROSS_SECTION_PLACE_FIELDS`).
    fact_tokens: frozenset[str]


def _fact_words(text: str) -> frozenset[str]:
    return frozenset(token for token in _name_tokens(text)
                     if token not in _CROSS_SECTION_STOPWORDS
                     and (not token.isdigit() or len(token) >= CROSS_SECTION_MIN_NUMBER_DIGITS))


def _cross_section_record(entry: _FieldsEntry, fields: Mapping) -> _CrossSectionRecord | None:
    """`fields` as a record, or None when it states no year or no word."""
    years, words, place = [], [], []
    for key, value in fields.items():
        if key in _IDENTICAL_ROW_IGNORED_FIELDS or not isinstance(value, (str, int)):
            continue
        if _fan_out_date_key(key):
            years += _FOUR_DIGIT_YEAR_RE.findall(str(value))
        else:
            (place if key in _CROSS_SECTION_PLACE_FIELDS else words).append(str(value))
    facts = _fact_words(" ".join(words))
    if not years or not facts or not entry.hierarchy:
        return None
    return _CrossSectionRecord(entry.element_idx, entry.code, norm(entry.hierarchy[0]),
                               (min(years), max(years)), facts | _fact_words(" ".join(place)),
                               facts)


def _cross_section_records(stage4: dict) -> list[_CrossSectionRecord]:
    records = []
    for entry in _fields_entries(stage4):
        if not entry.code or entry.code.startswith(CROSS_SECTION_SKIPPED_CODES):
            continue
        for child in _split_records(entry.fields) or [entry.fields]:
            record = _cross_section_record(entry, child)
            if record is not None:
                records.append(record)
    return records


def _role_keys(tokens: frozenset[str]) -> frozenset[str]:
    """The role words among `tokens`, each as its `_CROSS_SECTION_ROLE_PREFIXES` stem."""
    return frozenset(prefix for token in tokens for prefix in _CROSS_SECTION_ROLE_PREFIXES
                     if token.startswith(prefix))


def _token_weights(records: list[_CrossSectionRecord]) -> dict[str, float]:
    """log(entries / entries using the word), per word."""
    users: dict[str, set] = defaultdict(set)
    for record in records:
        for token in record.tokens:
            users[token].add(record.element_idx)
    total = len({record.element_idx for record in records})
    return {token: math.log((total + 1) / len(idx)) for token, idx in users.items()}


def _one_fact(first: _CrossSectionRecord, second: _CrossSectionRecord,
              weights: Mapping[str, float]) -> bool:
    """Whether two records of different headings and the same years state
    one fact: a shared grant or award number (OXCCQM 33/85: an award row and
    the grant's table, whose title shares nothing else), or most of each
    one's weighted words and, when either names a role, a role."""
    facts = first.fact_tokens & second.fact_tokens
    if any(sum(char.isdigit() for char in token) >= CROSS_SECTION_MIN_NUMBER_DIGITS
           for token in facts):
        return True
    if len(facts) < CROSS_SECTION_MIN_SHARED:
        return False
    weight = sum(weights[token] for token in facts)
    smaller, larger = sorted(sum(weights[token] for token in record.fact_tokens)
                             for record in (first, second))
    roles = _role_keys(first.fact_tokens), _role_keys(second.fact_tokens)
    return (weight >= CROSS_SECTION_MIN_OVERLAP * smaller
            and weight >= CROSS_SECTION_MIN_LARGER_OVERLAP * larger
            and bool(roles[0] & roles[1] or not roles[0] | roles[1]))


def _cross_section_pairs(records: list[_CrossSectionRecord], weights: Mapping[str, float]
                         ) -> list[tuple[_CrossSectionRecord, _CrossSectionRecord, frozenset]]:
    """(first, second, the words they share) per pair stating one fact."""
    return [(first, second, first.tokens & second.tokens)
            for i, first in enumerate(records) for second in records[i + 1:]
            if first.element_idx != second.element_idx and first.heading != second.heading
            and first.years == second.years and _one_fact(first, second, weights)]


class _RenderedUnit(NamedTuple):
    """One rendered record: a table row, a label table (a grant's "Award
    Source:" and "Project title:" rows are one record), or a short
    paragraph that is no prose."""
    section: str
    text: str
    tokens: frozenset[str]
    years: frozenset[str]


def _rendered_unit(section: str, text: str) -> _RenderedUnit:
    return _RenderedUnit(section, text, frozenset(_name_tokens(text)),
                         frozenset(_FOUR_DIGIT_YEAR_RE.findall(text)))


def _duplicate_is_label_table(rows: list[list[str]]) -> bool:
    """Whether every filled row of a table opens on a label ("Award Source:")."""
    firsts = [next((cell for cell in row if cell.strip()), "") for row in rows]
    return bool(firsts) and all(cell.rstrip().endswith(":") for cell in firsts if cell)


def _duplicate_rendered_units(table_rows: list[list[list[str]]],
                              blocks: list[tuple[str, str]] | None) -> list[_RenderedUnit]:
    """The document's rendered records outside the Appendix, each under its
    section (`blocks`' last section header before it; "" without blocks)."""
    appendix = norm(_APPENDIX_HEADER[3:])
    sections, units, section = [], [], ""
    for kind, text in blocks or []:
        text = str(text or "")
        header = _output_section_header(text) if kind == "p" else None
        if kind == "table":
            sections.append(section)
        elif header is not None:
            section = header
        elif (section != appendix and len(text) <= CROSS_SECTION_MAX_PARAGRAPH_CHARS
              and not is_prose(text)):
            units.append(_rendered_unit(section, text))
    for table, rows in enumerate(table_rows):
        section = sections[table] if table < len(sections) else ""
        texts = [text for text in map(_table_row_text, rows) if text]
        if section == appendix or not texts:
            continue
        units += ([_rendered_unit(section, " ".join(texts))] if _duplicate_is_label_table(rows)
                  else [_rendered_unit(section, text) for text in texts])
    return units


def _rendered_copies(shared: frozenset, years: tuple[str, str], weights: Mapping[str, float],
                     units: list[_RenderedUnit]) -> list[_RenderedUnit]:
    """The units printing both `years` (or no four-digit year at all: a
    grant's "01/09-12/09") and at least CROSS_SECTION_RENDER_SHARE of the
    weight of `shared` (a column stage 6 leaves out, often the institution,
    is no missing copy)."""
    total = sum(weights[token] for token in shared)
    return [unit for unit in units if (not unit.years or set(years) <= unit.years)
            and sum(weights[token] for token in shared & unit.tokens)
            >= CROSS_SECTION_RENDER_SHARE * total]


# The mentee shape (#1435, HFQYOM KYRYIJ-09): a CV that lists its fellows
# twice, once in a "post-training positions" list and again in the mentoring
# roster, words each copy differently (the later job against a fellow
# label), so `_one_fact` pairs few of them. Two mentee records under
# different top-level headings that name one person (`_mentee_name_key`) and
# state the same years are one mentee, rendered twice. The same person in two
# rosters under one parent heading is the CV's own pair of lists (#2161), and
# the same person with another period is another stint: neither pairs.
# Precision: CSD-2 in doctor/PRECISION.md (15 of 15 hand-checked true).

#: Degree and credential words a mentee's name carries ("Jane Doe, MD PhD"):
#: one copy may print them and the other not.
_MENTEE_NAME_CREDENTIALS = frozenset({
    "md", "phd", "do", "ms", "msc", "mph", "mba", "ma", "ba", "bs", "bsc", "mbbs",
    "dds", "dmd", "pharmd", "rn", "np", "pa", "mscr", "facp", "jr", "sr",
})
#: Name words a key needs: a given name and a surname. A surname alone names
#: a family, not a mentee.
MENTEE_NAME_MIN_WORDS = 2


class _MenteeRecord(NamedTuple):
    """One mentee record, as the mentee pairing compares it."""
    element_idx: object
    code: str
    heading: str
    years: tuple[str, str]
    name: frozenset[str]


def _mentee_name_key(value: object) -> frozenset[str]:
    """The words of a mentee's name, credentials left out, or an empty set
    when the value names no one (`MENTEE_NAME_MIN_WORDS`)."""
    words = frozenset(_name_tokens(str(value or ""))) - _MENTEE_NAME_CREDENTIALS
    return words if len(words) >= MENTEE_NAME_MIN_WORDS else frozenset()


def _mentee_records(stage4: dict) -> list[_MenteeRecord]:
    """Each mentee record (a mentee-code entry, or each record of a split
    one) that names a mentee and states a year, under a heading."""
    records = []
    for entry in _fields_entries(stage4):
        if entry.code not in MENTEE_CODES or not entry.hierarchy:
            continue
        for child in _split_records(entry.fields) or [entry.fields]:
            name = _mentee_name_key(child.get(MENTEE_NAME_FIELD))
            years = [year for key, value in child.items() if _fan_out_date_key(key)
                     for year in _FOUR_DIGIT_YEAR_RE.findall(str(value))]
            if name and years:
                records.append(_MenteeRecord(entry.element_idx, entry.code,
                                             norm(entry.hierarchy[0]),
                                             (min(years), max(years)), name))
    return records


def _mentee_pairs(records: list[_MenteeRecord]) -> list[tuple[_MenteeRecord, _MenteeRecord]]:
    """Pairs of records naming one mentee, with one period, under two
    top-level headings."""
    return [(first, second) for i, first in enumerate(records) for second in records[i + 1:]
            if first.heading != second.heading and first.name == second.name
            and first.years == second.years]


def _mentee_copies(record: _MenteeRecord, units: list[_RenderedUnit]) -> list[_RenderedUnit]:
    """The units printing the mentee's whole name and the record's years
    (or no four-digit year)."""
    return [unit for unit in units if record.name <= unit.tokens
            and (not unit.years or set(record.years) <= unit.years)]


def _cross_section_message(first: _CrossSectionRecord | _MenteeRecord,
                           second: _CrossSectionRecord | _MenteeRecord,
                           copies: list[_RenderedUnit], what: str) -> str:
    """A finding's message: a pair of records (`what` they are), and where
    its copies render."""
    sections = sorted({unit.section for unit in copies if unit.section})
    return (f"entry {first.element_idx} ({first.code}) repeats as entry {second.element_idx} "
            f"({second.code}): {what} the CV lists under two of its headings renders "
            f"{len(copies)} times ({', '.join(sections) or 'no section named'}); keep one "
            f"copy, in the section the template asks for")


def lint_cross_section_duplicate(stage4: dict, table_rows: list[list[list[str]]],
                                 blocks: list[tuple[str, str]] | None = None) -> list[dict]:
    """One fact the CV states under two top-level headings, rendered twice
    (#1435): a pair of records `_one_fact` pairs by their words, or one
    mentee by name and period (`_mentee_pairs`). One finding per pair,
    quoting both rendered copies. Reads
    stage 4 and the docx's table rows; its paragraphs, for the section names
    and paragraph records, when present."""
    units = _duplicate_rendered_units(table_rows, blocks)
    records = _cross_section_records(stage4)
    weights = _token_weights(records)
    found = [(first, second, _rendered_copies(shared, first.years, weights, units),
              "one fact")
             for first, second, shared in _cross_section_pairs(records, weights)]
    found += [(first, second, _mentee_copies(first, units), "one mentee")
              for first, second in _mentee_pairs(_mentee_records(stage4))]
    findings, seen = [], set()
    for first, second, copies, what in found:
        # Two pairs over the same rendered rows (each record listed twice,
        # one copy of each dropped by stage 6's dedup; a mentee pair the
        # text pairing also found) are one duplicate.
        key = tuple(sorted(unit.text for unit in copies))
        if not 2 <= len(copies) <= CROSS_SECTION_MAX_COPIES or key in seen:
            continue
        seen.add(key)
        findings.append(_finding(
            "cross_section_duplicate", CROSS_SECTION_SEVERITY,
            _cross_section_message(first, second, copies, what),
            [unit.text[:CROSS_SECTION_EVIDENCE_CHARS] for unit in copies]))
    return findings


# split_child_unsourced (EOAHMI recheck DUTAVD-03, WYMVGU-02): a record
# stage 4 split out of an entry (`stage4_records`, #1406) shows a place or a
# date range that does not come from its own text. Two shapes:
#
# - institution_from_outside_entry (DUTAVD-03): a record with no institution
#   or organization, whose siblings name one, renders in a row whose place
#   cell holds words the entry's text does not. Stage 6 filled the blank
#   from a neighbouring entry. A record whose siblings name no place either
#   is skipped: an entry under an employer or society heading takes its
#   place from that heading.
# - date_from_sibling (WYMVGU-02): two or more records carry one range the
#   entry writes fewer times than that, while another record carries its own
#   range outside it. One leading range over a list ("2020-present A; B; C",
#   the true negative #1458 names) has no record of its own beside it and is
#   spared, as is a sentence about the records ("In 2016 I was awarded A,
#   B and C"). With the docx read, two of the records must render the range.
#   Not separable from this shape: "2015 talk A, talk B, 2016 talk C", where
#   the year is printed once over two talks (#1449 keeps that date). No
#   split entry on the measured farms has that layout (PRECISION.md, SC-1).
SPLIT_CHILD_SEVERITY = "INFO"
SPLIT_SHAPE_INSTITUTION = "institution_from_outside_entry"
SPLIT_SHAPE_DATE = "date_from_sibling"
#: The fields that name where a record was held.
_SPLIT_PLACE_FIELDS = ("institution", "organization")
#: Fields that hold, place, date or annotate a record but never name it.
_SPLIT_NON_IDENTITY_FIELDS = _JUNK_PLACEMENT_FIELDS | {
    "agency", "granting_body", "notes", "note", "description", "narrative", "status"}
#: A place cell shows at least this many words the entry's text lacks. One
#: word is the role stage 6 supplies when a record has none ("Member").
SPLIT_FOREIGN_PLACE_MIN_WORDS = 2
#: A split entry has at least this many records, and a shared range is
#: carried by at least this many.
SPLIT_MIN_RECORDS = 2
SPLIT_EVIDENCE_CHARS = 200


class _SplitRange(NamedTuple):
    """A record's first start year and its end (a year or an open word)."""
    start: str
    end: str


def _split_child_records(raw: dict) -> list[Mapping]:
    """The entry's stage-4 records, when stage 4 split it into two or more."""
    fields = raw.get("extracted_fields")
    records = fields.get(STAGE4_RECORDS_KEY) if isinstance(fields, Mapping) else None
    if not isinstance(records, list):
        return []
    records = [record for record in records if isinstance(record, Mapping)]
    return records if len(records) >= SPLIT_MIN_RECORDS else []


def _record_years(record: Mapping) -> frozenset[str]:
    return frozenset(_FOUR_DIGIT_YEAR_RE.findall(
        " ".join(str(record.get(key) or "") for key in _JUNK_DATE_FIELDS)))


def _identity_tokens(record: Mapping) -> frozenset[str]:
    """The words of the values that name the record: its role, title, name."""
    return frozenset(_name_tokens(" ".join(
        value for key, value in record.items()
        if key not in _SPLIT_NON_IDENTITY_FIELDS and isinstance(value, str))))


def _unplaced_records(records: list[Mapping]) -> list[Mapping]:
    """Records with no place of their own beside a sibling that has one."""
    placed = [any(record.get(key) for key in _SPLIT_PLACE_FIELDS) for record in records]
    if not any(placed):
        return []
    return [record for record, has_place in zip(records, placed) if not has_place]


def _record_rows(record: Mapping, rows: list[_RenderedRow]) -> list[_RenderedRow]:
    """The table rows that are this record: a cell of its identity words and
    nothing else, and the record's years."""
    identity = _identity_tokens(record)
    if not identity:
        return []
    years = _record_years(record)
    return [row for row in rows if identity in row.cells
            and frozenset(_FOUR_DIGIT_YEAR_RE.findall(row.text)) == years]


def _foreign_place_row(record: Mapping, text_tokens: frozenset[str],
                       rows: list[_RenderedRow]) -> _RenderedRow | None:
    """The record's row, when a cell other than its name and dates shows a
    place the entry's text does not hold."""
    identity = _identity_tokens(record)
    for row in _record_rows(record, rows):
        for cell in row.cells:
            if cell == identity or any(_FOUR_DIGIT_YEAR_RE.fullmatch(tok) for tok in cell):
                continue
            foreign = [tok for tok in cell - text_tokens if not tok.isdigit()]
            if len(foreign) >= SPLIT_FOREIGN_PLACE_MIN_WORDS:
                return row
    return None  # no row of the record's shows a foreign place


def _record_range(record: Mapping) -> _SplitRange | None:
    start = _FOUR_DIGIT_YEAR_RE.findall(
        str(record.get("start_date") or record.get("date") or record.get("year") or ""))
    if not start:
        return None
    end_text = str(record.get("end_date") or "").strip().lower()
    end = _FOUR_DIGIT_YEAR_RE.findall(end_text)
    return _SplitRange(start[0], end[0] if end else end_text)


def _shared_ranges(text: str, records: list[Mapping]) -> list[tuple[_SplitRange, list[Mapping]]]:
    """Each range two or more records carry that the text writes fewer
    times, beside a record whose own range starts outside it, with the
    records that carry it."""
    by_range: dict[_SplitRange, list[Mapping]] = defaultdict(list)
    for record in records:
        span = _record_range(record)
        if span is not None:
            by_range[span].append(record)
    shared = []
    for span, carriers in by_range.items():
        if len(carriers) < SPLIT_MIN_RECORDS:
            continue
        written = len(re.findall(rf"(?<!\d){span.start}(?!\d)", text))
        own = [other for other, holders in by_range.items()
               if len(holders) == 1 and other.start not in span]
        if written < len(carriers) and own:
            shared.append((span, carriers))
    return shared


def _date_problems(text: str, records: list[Mapping],
                   rows: list[_RenderedRow] | None) -> list[tuple[str, list[str]]]:
    """(what, evidence) per shared range; with the docx read, only when two
    or more of its records render it (#1449 drops WYMVGU 865's copied date
    on origin/dev 8b287ec2, so that render is right)."""
    if is_prose(text):
        return []
    problems = []
    for span, carriers in _shared_ranges(text, records):
        shown = carriers if rows is None else [
            row for record in carriers for row in _record_rows(record, rows)[:1]]
        if len(shown) < SPLIT_MIN_RECORDS:
            continue
        evidence = [text[:SPLIT_EVIDENCE_CHARS]] if rows is None else [row.text for row in shown]
        problems.append((
            f"{len(shown)} split records show {span.start}-{span.end}, which the entry "
            f"writes fewer times, beside a record with its own dates ({SPLIT_SHAPE_DATE})",
            evidence))
    return problems


def _place_problems(text: str, records: list[Mapping],
                    rows: list[_RenderedRow]) -> list[tuple[str, list[str]]]:
    """(what, evidence) per unplaced record rendered with a foreign place."""
    text_tokens = frozenset(_name_tokens(text))
    problems = []
    for record in _unplaced_records(records):
        row = _foreign_place_row(record, text_tokens, rows)
        if row is not None:
            problems.append((
                f"a split record with no institution of its own renders a place its "
                f"entry does not name ({SPLIT_SHAPE_INSTITUTION})", [row.text]))
    return problems


def lint_split_child_unsourced(stage4: dict,
                               table_rows: list[list[list[str]]] | None = None) -> list[dict]:
    """A record stage 4 split out of an entry that shows a place or a date
    range from outside its own text (EOAHMI recheck DUTAVD-03, WYMVGU-02).
    One finding per record or shared range. The place shape reads the
    rendered tables, so it runs only when the docx was read; without it the
    date shape reports what stage 4 holds."""
    rows = _junk_rendered_rows(table_rows, []) if table_rows is not None else None
    findings = []
    for raw in stage4.get("entries", []):
        records = _split_child_records(raw)
        text = str(raw.get("text") or "")
        problems = _date_problems(text, records, rows)
        if rows is not None:
            problems += _place_problems(text, records, rows)
        findings += [_finding(
            "split_child_unsourced", SPLIT_CHILD_SEVERITY,
            f"entry {raw.get('element_idx_start')} ({raw.get('taxonomy_code')}): {what}",
            evidence) for what, evidence in problems]
    return findings


# licensure_fallback_truncated (#1576, YUYVIG HXBPCT 145-155): an F1 entry
# with no jurisdiction and no number renders its raw text in the Licensure
# State cell (`_license_record`'s fallback). Until #1605 that text was cut at
# 100 characters, mid-word and silently. With the cap gone this is a
# regression guard: a State cell, in a row with no number, that holds the
# start of such an entry's text but not all of it.
LICENSURE_CODE = "F1"
LICENSURE_FALLBACK_SEVERITY = "WARN"
LICENSURE_TAIL_EXCERPT_CHARS = 60
_WHITESPACE_RE = re.compile(r"\s+")


class _FallbackLicence(NamedTuple):
    """An F1 entry stage 6 renders by its raw text alone."""
    element_idx: object
    text: str  # whitespace-normalized raw text, as the State cell shows it


def _no_space(text: str) -> str:
    """`text` without whitespace: a line break in the raw text reads back as
    a newline or a space, depending on how the cell was written."""
    return _WHITESPACE_RE.sub("", text)


def _licensure_rows(table_rows: list[list[list[str]]]) -> list[list[str]]:
    """The data rows of every table whose header row is the licensure
    table's own (`_LICENSURE_HEADER_CELLS`, as `_is_licensure_table`)."""
    rows = []
    for table in table_rows:
        if not table:
            continue
        header = tuple(" ".join(cell.split()).lower() for cell in table[0])
        if header == _LICENSURE_HEADER_CELLS[:len(header)]:
            rows += [row for row in table[1:] if len(row) >= 2]
    return rows


def _licensure_entries(stage4: dict) -> tuple[list[_FallbackLicence], frozenset[str]]:
    """The F1 entries stage 6 renders by raw text, and the State cell every
    F1 entry renders whole (whitespace removed), by the renderer's own
    `_license_record`."""
    fallbacks, whole = [], set()
    for raw in stage4.get("entries", []):
        if raw.get("taxonomy_code") != LICENSURE_CODE:
            continue
        entry = _normalize_licensure_entry(raw)
        record = _license_record(entry)
        if record is None:
            continue
        whole.add(_no_space(record.state))
        if not entry.state and not entry.number:
            fallbacks.append(_FallbackLicence(raw.get("element_idx_start"),
                                              " ".join(entry.original_text.split())))
    return fallbacks, frozenset(whole)


def _truncated_cells(fallback: _FallbackLicence, cells: list[str],
                     whole: frozenset[str]) -> list[str]:
    """The cells holding the start of `fallback`'s text but not all of it.
    A cell some F1 entry renders whole is none: that is the entry's own
    text, or a shorter credential's that opens the same way."""
    text = _no_space(fallback.text)
    return [cell for cell in cells
            if _no_space(cell) not in whole and text.startswith(_no_space(cell))]


def lint_licensure_fallback_truncated(stage4: dict,
                                      table_rows: list[list[list[str]]]) -> list[dict]:
    """An F1 entry with no jurisdiction and no number whose Licensure State
    cell shows only the start of its raw text (#1576). One finding per entry,
    naming its element_idx_start. Reads stage 4 and the docx's table rows."""
    cells = [row[0] for row in _licensure_rows(table_rows) if row[0] and not row[1]]
    fallbacks, whole = _licensure_entries(stage4)
    findings = []
    for fallback in fallbacks:
        truncated = _truncated_cells(fallback, cells, whole)
        if not truncated:
            continue
        shown = " ".join(truncated[0].split())
        tail = fallback.text[len(shown):].strip()
        findings.append(_finding(
            "licensure_fallback_truncated", LICENSURE_FALLBACK_SEVERITY,
            f"entry {fallback.element_idx} ({LICENSURE_CODE}): the Licensure State cell "
            f"shows {len(shown)} of the entry's {len(fallback.text)} characters, and the "
            f"rest is in no licence row: '{tail[:LICENSURE_TAIL_EXCERPT_CHARS]}'",
            truncated))
    return findings


# --- licensure_row_not_licence (#1577 shape 3, lint 14bf) ---------------------
#
# A certificate, a course or a credential that is no licence, rendered as a
# Licensure row; one rendered as a Board Certification row that the shared
# predicate homes in Other Educational Experiences; and a certification
# rendered as an award in Honors. Stage 6's licensure guard moves what
# `core.credential_lines` names out of both credential tables, so this reads
# what it leaves: a raw-text Licensure row that states a certification and
# names no licence (MIX11 HTGWYH-05, "Certified in <skill>"), a nursing
# first-assistant certification beside its "Registered Nurse" (RUISZG-02),
# and an Honors row that names a certification of proficiency (KGXMLK-05).
#: WARN: 24 / 24 hand-checked true over fresh renders (LRNL-1 in
#: doctor/PRECISION.md).
LICENSURE_ROW_NOT_LICENCE_SEVERITY = "WARN"
#: A cell that states a certification, a certificate, a credential or a
#: course: no licence wording. Read only once `names_licence` and
#: `names_identifier` have said the cell names no licence.
_CERTIFICATION_WORDING_RE = re.compile(
    r"\bcertified\b|\bcertificat(?:e|es|ion|ions)\b|\bcredential(?:ed|s)?\b"
    r"|\bcourse\b|\bpermit\b", re.IGNORECASE)
#: A nursing certification written after the licence it builds on
#: ("Registered Nurse, First Assist (RNFA)"): the RN words name the
#: prerequisite, not the row's own credential.
_NURSING_CERTIFICATION_RE = re.compile(r"\bfirst\s+assist(?:ant)?\b|\bC?RNFA\b", re.IGNORECASE)
_REGISTERED_NURSE_RE = re.compile(r"\bregistered\s+nurse\b", re.IGNORECASE)
#: An Honors name cell that states a certification the owner earned, not an
#: award a body gave: a certificate of competency, completion or training,
#: a certification of proficiency, a line opening "Certified". A certificate
#: of merit, appreciation, recognition or excellence is an award.
_HONORS_CERTIFICATION_RE = re.compile(
    r"\bcertification\s+(?:of\s+proficiency|in)\b|\bcertified\s+(?:in|as)\b|^\W*certified\b"
    r"|\bboard[\s-]+certif"
    r"|\bcertificate\s+(?:of\s+(?:competency|completion|proficiency|attendance|training)|in)\b",
    re.IGNORECASE)
#: A Board Certification row that names a certificate (not the board's own
#: "Board Certificate"), or a life-support course spelled with stops
#: ("A.C.L.S."), which the shared predicate reads only undotted.
_BOARD_ROW_CERTIFICATE_RE = re.compile(
    r"(?<!board\s)\bcertificate\b|\b(?:A\.?C|B|P\.?A)\.L\.S\.?", re.IGNORECASE)
#: The cell a table prints when its section has nothing.
_EMPTY_SECTION_CELL = "N/A"
#: Where a stage-4 record's text splits into the cells stage 6 may render
#: one per row: a source table row's " | " and tab joins, and its lines.
_RECORD_CELL_SPLIT_RE = re.compile(r"\s*\|\s*|[\t\n]")
#: The fewest cells an all-empty record needs to read as a header row.
EMPTY_RECORD_MIN_CELLS = 2


class _MisplacedCredential(NamedTuple):
    """One rendered row that holds a credential its table is not for."""
    table: str
    reason: str
    cell: str


def _licensure_row_credential(state_cell: str) -> str | None:
    """Why a Licensure row's State cell is a credential and no licence, or
    None: the shared predicate homes it elsewhere
    (`misfiled_credential_home`), or it states a certification
    (`_CERTIFICATION_WORDING_RE`) and names no licence and no identifier.
    A nursing first-assistant certification's "Registered Nurse" names no
    licence of the row's own."""
    home = misfiled_credential_home(state_cell, LICENCE_CODE)
    if home is not None:
        return f"{home.kind.replace('_', ' ')}, which belongs under {home.code}"
    if names_identifier(state_cell):
        return None
    licence_text = (_REGISTERED_NURSE_RE.sub(" ", state_cell)
                    if _NURSING_CERTIFICATION_RE.search(state_cell) else state_cell)
    if names_licence(licence_text):
        return None
    if _NURSING_CERTIFICATION_RE.search(state_cell) or _CERTIFICATION_WORDING_RE.search(state_cell):
        return "a certification or certificate that names no licence"
    return None


def _board_row_credential(row_text: str) -> str | None:
    """Why a Board Certification row is no board certification, or None:
    the shared predicate homes it in Other Educational Experiences, or it
    names a certificate or a dotted life-support course
    (`_BOARD_ROW_CERTIFICATE_RE`)."""
    home = misfiled_credential_home(row_text, BOARD_CODE)
    if home is not None and home.code == OTHER_EDUCATION_CODE:
        return f"{home.kind.replace('_', ' ')}, which belongs under {home.code}"
    if _BOARD_ROW_CERTIFICATE_RE.search(row_text):
        return f"a certificate or course, which belongs under {OTHER_EDUCATION_CODE}"
    return None


def _is_board_certification_table(header: list[str]) -> bool:
    """Whether a table's header row is the Board Certification table's
    (`_is_certification_header_line`, the renderer's own header test)."""
    return bool(header) and _is_certification_header_line(" | ".join(header))


def _empty_record_cells(stage4: Mapping | None) -> frozenset[str]:
    """The cells of every stage-4 record whose fields are all empty: a
    source template's column-header row ("Full Name of Board | Certificate #
    | Date"), which stage 4 extracts as a record with nothing in it. Stage 6
    may still render its labels as rows; the row then holds no credential
    of the owner's, so no misplaced one either (ZXVGAC, held-out replay
    2026-11-05). A record of one cell is left out: that is a line stage 4
    extracted nothing from, which stage 6 may render whole, and the lint
    reads it."""
    cells: set[str] = set()
    for entry in (stage4 or {}).get("entries", []):
        fields = entry.get("extracted_fields")
        if (not isinstance(fields, Mapping) or not fields
                or any(value.strip() for value in _leaf_strings(fields))):
            continue
        record = {" ".join(cell.split())
                  for cell in _RECORD_CELL_SPLIT_RE.split(str(entry.get("text") or "")) if cell.strip()}
        if len(record) >= EMPTY_RECORD_MIN_CELLS:
            cells |= record
    return frozenset(cells)


def _row_is_empty_record(row: list[str], empty_cells: frozenset[str]) -> bool:
    """Whether every non-blank cell of ``row`` is a cell of an all-empty
    stage-4 record (`_empty_record_cells`)."""
    shown = [" ".join(cell.split()) for cell in row if cell.strip()]
    return bool(shown) and all(cell in empty_cells for cell in shown)


def _misplaced_credentials(table_rows: list[list[list[str]]],
                           empty_cells: frozenset[str] = frozenset()) -> list[_MisplacedCredential]:
    """Every Licensure, Board Certification and Honors row the lint reports,
    in document order. A row made only of an all-empty stage-4 record's
    cells (`_empty_record_cells`) is skipped."""
    found = []
    for table in table_rows:
        if not table or not table[0]:
            continue
        data = [row for row in table[1:] if any(cell.strip() for cell in row)
                and not _row_is_empty_record(row, empty_cells)]
        if _licensure_rows([table]):
            for row in data:
                cell = " ".join(row[0].split())
                reason = cell and cell != _EMPTY_SECTION_CELL and _licensure_row_credential(cell)
                if reason:
                    found.append(_MisplacedCredential("Licensure", reason, cell))
        elif _is_board_certification_table(table[0]):
            for row in data:
                text = " ".join(" ".join(cell.split()) for cell in row if cell.strip())
                reason = text and text != _EMPTY_SECTION_CELL and _board_row_credential(text)
                if reason:
                    found.append(_MisplacedCredential("Board Certification", reason, text))
        else:
            header = _honors_header(table)
            name_i = _alias_col(header, _AWARD_NAME_ALIASES) if header else None
            for row in data if name_i is not None else ():
                name = " ".join(row[name_i].split()) if name_i < len(row) else ""
                if _HONORS_CERTIFICATION_RE.search(name):
                    found.append(_MisplacedCredential(
                        "Honors", "a certification the owner earned, not an award", name))
    return found


def lint_licensure_row_not_licence(table_rows: list[list[list[str]]],
                                   stage4: Mapping | None = None) -> list[dict]:
    """A rendered row holding a credential its table is not for (#1577
    shape 3): a certificate, a course or another credential in Licensure, an
    exam, course or certificate in Board Certification, a certification in
    Honors. WARN, one finding per row. Reads the docx's table rows, and,
    when given, stage 4, whose all-empty records' rows it skips."""
    return [_finding(
        "licensure_row_not_licence", LICENSURE_ROW_NOT_LICENCE_SEVERITY,
        f"{found.table} row holds {found.reason}: its home is not the {found.table} table",
        [found.cell]) for found in _misplaced_credentials(table_rows, _empty_record_cells(stage4))]


# --- glyph_field -------------------------------------------------------------
#
# A list glyph the source used as a bullet, read as text and rendered as a
# field: Word's level-2 bullet is a Courier "o", and one CV rendered six Q1
# rows with Organization "o" (#1584, SXPHOG-02). #1630 folds the glyph onto its
# item in the PDF converter, and stage 6's Organization fallback no longer
# takes a one- or two-character residue (`_organization_clause`); this lint
# checks both stay so. A rendered table cell is WARN: the reader sees it. A
# stage-4 field value of the same shape that no cell shows is INFO: the
# record holds it, but it did not reach the page.

#: The glyphs a source CV bullets with: pdf_to_docx's BULLET_GLYPHS (not
#: imported: that module loads pdfplumber), Word's Courier "o" and Wingdings
#: section mark, a middle dot, an asterisk and the dashes.
GLYPH_FIELD_CHARS = frozenset("•▪◦‣●○■□─o§·*-–—")
#: A field of at most this many characters, every one a glyph, is a glyph.
GLYPH_FIELD_MAX_CHARS = 2
#: Values quoted per finding.
GLYPH_FIELD_EVIDENCE_LIMIT = 5


def _is_glyph(value: str) -> bool:
    value = value.strip()
    return 0 < len(value) <= GLYPH_FIELD_MAX_CHARS and set(value) <= GLYPH_FIELD_CHARS


def _glyph_cells(table_rows: list[list[list[str]]]) -> list[str]:
    """Each rendered row with a glyph cell, its cells joined."""
    return [TABLE_ROW_JOINER.join(cell.strip() for cell in row if cell.strip())
            for table in table_rows for row in table if any(map(_is_glyph, row))]


def _glyph_fields(stage4: dict | None) -> list[str]:
    """'entry N (code): key' for each stage-4 field whose value is a glyph."""
    if not stage4:
        return []
    return [f"entry {entry.element_idx} ({entry.code}): {key} = {leaf.strip()!r}"
            for entry in _fields_entries(stage4) for key, value in entry.fields.items()
            for leaf in _leaf_strings(value) if _is_glyph(leaf)]


def lint_glyph_field(table_rows: list[list[list[str]]], stage4: dict | None) -> list[dict]:
    """A rendered table cell, or a stage-4 field value, that is nothing but
    one or two list glyphs (#1584). WARN for the rendered rows, one finding
    quoting them; INFO for the stage-4 fields, one finding, when no cell
    shows a glyph."""
    rows = _glyph_cells(table_rows)
    if rows:
        return [_finding(
            "glyph_field", "WARN",
            f"{len(rows)} rendered table row(s) hold a cell that is only a list "
            f"glyph -- a source bullet read as a field value",
            rows[:GLYPH_FIELD_EVIDENCE_LIMIT])]
    fields = _glyph_fields(stage4)
    if fields:
        return [_finding(
            "glyph_field", "INFO",
            f"{len(fields)} stage-4 field value(s) are only a list glyph; no "
            f"rendered cell shows one",
            fields[:GLYPH_FIELD_EVIDENCE_LIMIT])]
    return []


# --- session_title_missing ---------------------------------------------------
#
# A talk or session that stage 4 found no title for (EBYSBC E23, #1346). Two
# shapes, both INFO until their precision is measured on more runs:
#  - Q2: `committee_name` is empty and the source line quotes a title no field
#    holds, so the row reads only '<meeting> | Moderator | <year>' (KYOPUV 450,
#    451, 454). Reads stage 4; with the docx, a title the document shows
#    anywhere is not lost (BZZNRL 131 renders its raw line).
#  - R: the Title cell is the source line itself -- it holds a year and
#    equals an R entry's raw text, or opens with the year (RNKYST 259 before
#    #1785, VVRTUC 339 after). Reads the docx's table rows as well; a cell that is
#    some R entry's own stage-4 title is the title, even when it opens with a
#    year ("2020 update on ..."), and a cell with no year restates no Dates
#    cell.
SESSION_TITLE_SEVERITY = "INFO"
SESSION_TITLE_Q2_CODE = "Q2"
SESSION_TITLE_R_CODE = "R"
SESSION_TITLE_SHAPE_Q2 = "q2_quoted_title_unheld"
SESSION_TITLE_SHAPE_R = "r_raw_line_title"
#: The committee field a Q2 row's Name of Committee cell shows.
_SESSION_COMMITTEE_FIELD = "committee_name"
#: The stage-4 fields an R row's Title cell shows: the ones
#: `_fill_presentations` reads it from.
_TALK_TITLE_FIELDS = PRESENTATION_TITLE_FIELDS
#: The R tables' header row, as the template writes it (Regional, National and
#: International all share it).
_TALK_TABLE_HEADER = ("title", "institution/location", "dates (yyyy)")
#: A quoted span of a source line: straight or curly double quotes.
_QUOTED_SPAN_RE = re.compile(r"[\"“”]([^\"“”]+)[\"“”]")
#: A quoted span with fewer words than this is a nickname or a label
#: ("the 'Grand Rounds'"), not a session title.
SESSION_TITLE_MIN_WORDS = 2
#: A Title cell opening with a four-digit year is the source line's date.
_LEADING_YEAR_CELL_RE = re.compile(r"^\s*(?:19|20)\d{2}(?!\d)")
#: Characters of a quoted title or a cell repeated in a finding.
SESSION_TITLE_EXCERPT_CHARS = 80
#: Punctuation a quoted title may close on inside its quotes ("... liver.").
_QUOTED_TITLE_EDGES = " .,;:"
#: Placeholder strings stage 4 writes for "no value".
_EMPTY_FIELD_STRINGS = frozenset({"", "none", "null", "n/a"})


def _squash(text: str) -> str:
    """`text` with whitespace runs collapsed, casefolded."""
    return " ".join(str(text).split()).casefold()


def _is_empty_value(value: object) -> bool:
    return value is None or (isinstance(value, str)
                             and value.strip().casefold() in _EMPTY_FIELD_STRINGS)


def _unheld_quoted_titles(entry: _FieldsEntry) -> list[str]:
    """The quoted spans of `entry`'s source line, of at least
    `SESSION_TITLE_MIN_WORDS` words, that no stage-4 field value holds."""
    held = [_squash(leaf) for leaf in _leaf_strings(entry.fields)]
    spans = [" ".join(span.split()) for span in _QUOTED_SPAN_RE.findall(entry.text)]
    return [span for span in spans
            if len(_LETTER_WORD_RE.findall(span)) >= SESSION_TITLE_MIN_WORDS
            and not any(_squash(span) in value for value in held)]


def _q2_untitled_problems(stage4: dict, shown: str | None) -> list[tuple[str, list[str]]]:
    """(message, evidence) per Q2 entry with a record whose `committee_name`
    is empty while the source line quotes a title no field holds and, when
    `shown` (the document's text, squashed) is given, the document does not
    show."""
    problems = []
    for entry in _fields_entries(stage4):
        if entry.code != SESSION_TITLE_Q2_CODE:
            continue
        if not any(_is_empty_value(record.get(_SESSION_COMMITTEE_FIELD))
                   for record in _split_records(entry.fields) or [entry.fields]):
            continue
        titles = [title for title in _unheld_quoted_titles(entry)
                  if shown is None or _squash(title.strip(_QUOTED_TITLE_EDGES)) not in shown]
        if titles:
            problems.append((
                f"entry {entry.element_idx} ({entry.code}): {_SESSION_COMMITTEE_FIELD} is "
                f"empty, and the source line quotes a title no field holds: "
                f"'{titles[0][:SESSION_TITLE_EXCERPT_CHARS]}'",
                [f"shape: {SESSION_TITLE_SHAPE_Q2}", *titles]))
    return problems


def _talk_title_cells(table_rows: list[list[list[str]]]) -> list[str]:
    """The non-empty Title cell of every data row of every R table."""
    cells = []
    for table in table_rows:
        if not table:
            continue
        header = tuple(_squash(cell) for cell in table[0])
        if header[:len(_TALK_TABLE_HEADER)] == _TALK_TABLE_HEADER:
            cells += [" ".join(row[0].split()) for row in table[1:] if row and row[0].strip()]
    return cells


def _talk_cell_entry(cell: str, talks: list[_FieldsEntry]) -> _FieldsEntry | None:
    """The R entry whose source line holds `cell`, else the first whose line
    holds every word of it (stage 6 cut the venue out of the middle)."""
    squashed = _squash(cell)
    words = set(_LETTER_WORD_RE.findall(squashed))
    return (next((talk for talk in talks if squashed in _squash(talk.text)), None)
            or next((talk for talk in talks
                     if words <= set(_LETTER_WORD_RE.findall(_squash(talk.text)))), None))


def _r_raw_line_problems(stage4: dict,
                         table_rows: list[list[list[str]]]) -> list[tuple[str, list[str]]]:
    """(message, evidence) per R Title cell that holds a year and is an R entry's
    whole source line or opens with that year, unless it is an R entry's
    stage-4 title."""
    talks = [entry for entry in _fields_entries(stage4) if entry.code == SESSION_TITLE_R_CODE]
    raw_lines = {_squash(talk.text) for talk in talks if talk.text.strip()}
    titles = {_squash(leaf) for talk in talks for key in _TALK_TITLE_FIELDS
              for record in _split_records(talk.fields) or [talk.fields]
              for leaf in _leaf_strings(record.get(key))}
    problems = []
    for cell in _talk_title_cells(table_rows):
        squashed = _squash(cell)
        # A line with no year restates no Dates cell: it may be all the
        # source says ("<department> Grand Rounds", JNATFN 494).
        if squashed in titles or not _FOUR_DIGIT_YEAR_RE.search(cell):
            continue
        if squashed in raw_lines:
            why = "is the entry's whole source line, year included"
        elif _LEADING_YEAR_CELL_RE.match(cell):
            why = "opens with a year"
        else:
            continue
        talk = _talk_cell_entry(cell, talks)
        where = (f"entry {talk.element_idx} ({talk.code})" if talk
                 else f"an {SESSION_TITLE_R_CODE} row")
        problems.append((
            f"{where}: stage 4 found no talk title, and the Title cell {why}: "
            f"'{cell[:SESSION_TITLE_EXCERPT_CHARS]}'",
            [f"shape: {SESSION_TITLE_SHAPE_R}", cell]))
    return problems


def lint_session_title_missing(stage4: dict,
                               table_rows: list[list[list[str]]] | None = None,
                               blocks: list[tuple[str, str]] | None = None) -> list[dict]:
    """A Q2 session or R talk stage 4 found no title for (#1346): a Q2 entry
    whose `committee_name` is empty while its source line quotes a title the
    document does not show, and an R Title cell that is the raw source line.
    INFO, one finding per entry or cell. The R shape reads the docx's table
    rows, so it runs only when the docx was read."""
    shown = None if blocks is None else _squash(" ".join(text for _, text in blocks))
    problems = _q2_untitled_problems(stage4, shown)
    if table_rows is not None:
        problems += _r_raw_line_problems(stage4, table_rows)
    return [_finding("session_title_missing", SESSION_TITLE_SEVERITY, message, evidence)
            for message, evidence in problems]


# --------------------------------------------------------------------------
# Lint 14bc open_end_unsupported (#1342 residual; MIX11 MOCDRL-01, RSRRUF-04):
# a record the document shows as open-ended ("2031-Present", "03/31-Present")
# whose own source line closes it: a span with an end ("3/2031-3/2032",
# "2031 to 2033") or a one-year cohort ("Class of 2031"), and no open marker.
#
# date_cell_shape's open_range reads the WHOLE entry's text for an open
# marker, skips I rows, and reads only four-digit years, so it is silent when
# the marker belongs to a sibling record of the same entry (a project line's
# "-present" beside its award's closed span), on an I record stage 4 gave an
# invented "present" end, and on a grant's "MM/YY-Present". This lint reads
# each record of a split entry against the source line that holds its start
# year and its own words; an unsplit record owns the entry's whole text, as
# in date_cell_shape, and a range date_cell_shape already judges is left to
# it. A bare start year ("2031 Member") is not a closed span: I rows keep
# "<start>-Present" by Paul's 2026-10-30 decision on #1342, and
# date_cell_shape covers a bare year on every other code.
OPEN_END_SEVERITY = "WARN"
#: Characters of the rendered unit and of the source line quoted per finding.
OPEN_END_EVIDENCE_CHARS = 200

#: What splits an entry's text into the lines its records sit on: a tab, a
#: line break, a bullet glyph, or a " | " cell joiner.
_OPEN_END_LINE_SPLIT_RE = re.compile(r"[\t\n\u2022\u25e6\u25aa\u2023\u00b7]|\s\|\s")
_OPEN_END_DASH = r"(?:[-\u2013\u2014]|\bto\b|\bthrough\b|\buntil\b)"
_OPEN_END_WORDS = r"(?:present|current|ongoing)\b"
#: A start year, a spaced dash, and words ("2031 - Mentor on ..."): read as
#: open, as `_OPEN_MARKER_DASH_RE` reads a line that opens so.
_OPEN_END_SPACED_DASH_RE = re.compile(r"(?<!\d)\d{4}\s+[-\u2013\u2014]\s+[A-Za-z]")
#: A label/value table holds one record when at least this many of its rows,
#: and at least half, open with a label cell ("Duration of support:").
OPEN_END_MIN_LABEL_ROWS = 2


class _OpenEndRecord(NamedTuple):
    """One stage-4 record read for this lint (§8.1)."""
    element_idx: object
    code: str
    start_year: str
    tokens: frozenset[str]
    own_tokens: frozenset[str]
    has_siblings: bool
    value_tokens: frozenset[str]


def _record_value_tokens(record: Mapping) -> frozenset[str]:
    """The words of a record's string values, its dates left out."""
    return _attribution_tokens(" ".join(
        value for key, value in record.items()
        if key not in _JUNK_DATE_FIELDS and isinstance(value, str)))


def _open_end_records(raw: dict) -> list[_OpenEndRecord]:
    """The entry's records (its stage-4 split, else its own fields) that have
    a four-digit start year: their `start_date`'s, or for an unsplit entry
    with none the first year of its text, as `_dated_entry` reads it, so a
    row stage 4 gave no date can still claim its own rendered range. An
    unsplit record's words are its values' and its text's (a mentee's name
    may be in neither field), a split record's its own values'; its
    `value_tokens`, the words of its values alone, are what a rendered row
    must show a share of, so a long description does not hide its row.
    `own_tokens` are the words no sibling record carries, so a record can be
    told from the siblings it shares a title with."""
    fields = raw.get("extracted_fields")
    if not isinstance(fields, Mapping):
        return []
    records = _split_child_records(raw) or [fields]
    values = [_record_value_tokens(record) for record in records]
    tokens = values
    if len(records) == 1:
        tokens = [values[0] | _attribution_tokens(str(raw.get("text") or ""))]
    found = []
    for place, record in enumerate(records):
        start = _FOUR_DIGIT_YEAR_RE.search(str(record.get("start_date") or ""))
        if start is None and len(records) == 1:
            start = _FOUR_DIGIT_YEAR_RE.search(str(raw.get("text") or ""))
        if start is None:
            continue
        others = frozenset().union(*(t for i, t in enumerate(tokens) if i != place))
        found.append(_OpenEndRecord(raw.get("element_idx_start"),
                                    str(raw.get("taxonomy_code") or ""),
                                    start.group(0), tokens[place],
                                    tokens[place] - others, len(records) > 1,
                                    values[place] or tokens[place]))
    return found


def _closed_span_re(year: str) -> re.Pattern:
    """A span that opens in `year` and states an end ("3/2031-3/2032",
    "2031 to June 2033", "2031-33"), or a one-year cohort ("Class of 2031")."""
    return re.compile(
        rf"(?<!\d)(?:\d{{1,2}}[/.])?{year}\s*{_OPEN_END_DASH}\s*"
        rf"(?:{_MONTH_WORD}\s+)?(?:\d{{1,2}}[/.])?(?:(?:19|20)\d{{2}}|\d{{2}})(?!\d)"
        rf"|\bclass\s+of\s+'?{year}\b", re.IGNORECASE)


#: A rendered open range: its start (a year, or a month and a two-digit
#: year, "03/31") and an open word.
_RENDERED_OPEN = (rf"(?<![\d/])(?:\d{{1,2}}/)?(?P<year>(?:19|20)\d{{2}}|\d{{2}})\s*"
                  rf"[-\u2013\u2014]\s*{_OPEN_END_WORDS}")
#: A table cell that is wholly an open range ("2031-Present").
_RENDERED_OPEN_CELL_RE = re.compile(rf"\s*{_RENDERED_OPEN}\s*", re.IGNORECASE)
#: A paragraph that opens with an open range ("2031-Present - Example Role, ..."),
#: or closes with one ("Director, Example Center, 2031-Present").
_RENDERED_OPEN_LEAD_RE = re.compile(
    rf"\s*{_RENDERED_OPEN}(?=\s*(?:[-\u2013\u2014:,|]|\t)\s*\S)", re.IGNORECASE)
_RENDERED_OPEN_TAIL_RE = re.compile(rf"(?:,|\|)\s*{_RENDERED_OPEN}\s*\.?\s*$",
                                    re.IGNORECASE)

#: Share of a record's words a rendered unit must show for the open range in
#: it to be read as that record's.
OPEN_END_MIN_TOKEN_SHARE = 0.5
#: Share of the top record's shared words at which a rival record whose
#: source is open could be the one shown, so the range is not read. A
#: rival with fewer is a neighbour sharing an institution's name (MOCDRL 75:
#: the award table shows 30 of its 30 words, an open curriculum row 7).
OPEN_END_RIVAL_SHARE = 0.5


def _line_is_open(line: str) -> bool:
    return bool(_OPEN_MARKER_WORD_RE.search(line) or _OPEN_MARKER_DASH_RE.search(line)
                or _OPEN_END_SPACED_DASH_RE.search(line))


def _source_closes(record: _OpenEndRecord, text: str) -> str | None:
    """The source line that holds the record's start year and its own words,
    when that line closes the record's span and has no open marker; None when
    it leaves the span open, no line holds the year, or two lines tie for it
    and one of them is open. A tie between closed lines still names one. A
    record with no sibling owns the entry's whole text, so an open marker
    anywhere in it spares the record."""
    year_re = re.compile(rf"(?<!\d){record.start_year}(?!\d)")
    text = normalise_hyphens(text)
    lines = ([line.strip() for line in _OPEN_END_LINE_SPLIT_RE.split(text)]
             if record.has_siblings else [text.strip()])
    lines = [line for line in lines if year_re.search(line)]
    if not lines:
        return None
    words = record.own_tokens or record.tokens
    scores = [len(words & _attribution_tokens(line)) for line in lines]
    best = [line for line, score in zip(lines, scores, strict=True) if score == max(scores)]
    closed = _closed_span_re(record.start_year)
    if all(closed.search(line) and not _line_is_open(line) for line in best):
        return best[0]
    return None


def _is_label_table(text: str) -> bool:
    """Whether a table's joined rows mostly open with a label cell."""
    rows = [line for line in text.split("\n") if TABLE_ROW_JOINER in line]
    labelled = sum(line.split(TABLE_ROW_JOINER, 1)[0].rstrip().endswith(":") for line in rows)
    return labelled >= max(OPEN_END_MIN_LABEL_ROWS, len(rows) / 2)


def _rendered_units(blocks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """(kind, text) of what one record renders as: a paragraph ("p"), a
    table line, a cell or a joined row ("table"), or a whole label/value
    table, which holds one record (a grant: its "Duration of support:" row
    and its "Award Source:" row)."""
    units = []
    for kind, text in blocks:
        text = str(text or "")
        if kind != "table":
            units.append(("p", text))
        elif _is_label_table(text):
            units.append(("table", text))
        else:
            units.extend(("table", line) for line in text.split("\n"))
    return units


def _rendered_open_dates(kind: str, unit: str) -> list[re.Match]:
    """The open ranges a unit renders as a date of its own: a table cell that
    is wholly one, or a paragraph's opening or closing date. A range inside
    running text, such as a name cell that quotes the CV's own
    "..., 2031-present", is the CV's wording, not a rendered date."""
    if kind != "p":
        return [match for cell in re.split(r"\n| \| ", unit)
                if (match := _RENDERED_OPEN_CELL_RE.fullmatch(cell))]
    return [match for match in (_RENDERED_OPEN_LEAD_RE.match(unit),
                                _RENDERED_OPEN_TAIL_RE.search(unit)) if match]


def _matching_records(year: str, words: frozenset[str],
                      records: list[_OpenEndRecord]) -> list[tuple[int, int]]:
    """(shared words, place in `records`) of every record that starts in
    `year` (four digits, or its last two) and shares with `words` at least
    DATE_CELL_MIN_SHARED_TOKENS, and as many as OPEN_END_MIN_TOKEN_SHARE of
    its values' words, most shared first."""
    matches = []
    for place, record in enumerate(records):
        if year not in (record.start_year, record.start_year[2:]):
            continue
        shared = len(record.tokens & words)
        if shared >= max(DATE_CELL_MIN_SHARED_TOKENS,
                         OPEN_END_MIN_TOKEN_SHARE * len(record.value_tokens)):
            matches.append((shared, place))
    return sorted(matches, reverse=True)


def _closed_owner(matches: list[tuple[int, int]],
                  lines: Mapping[int, str | None]) -> int | None:
    """The place of the record an open range is read as: the one match that
    shares the most words, strictly. None on a tie, and None when a rival
    match with an open source shares OPEN_END_RIVAL_SHARE of the top match's
    words, since that record may be the one on the page (VVRTUC 43: a later
    title, open in its source, beside the closed rank it began with)."""
    if not matches or (len(matches) > 1 and matches[1][0] == matches[0][0]):
        return None
    top_shared, top = matches[0]
    if lines.get(top) is None or any(
            lines.get(place) is None and shared >= OPEN_END_RIVAL_SHARE * top_shared
            for shared, place in matches[1:]):
        return None
    return top


def _date_cell_shape_reads(record: _OpenEndRecord, year: str) -> bool:
    """Whether date_cell_shape's open_range already judges this range: an
    unsplit record, of a code outside its by-decision exemption, shown with a
    four-digit start year. There both lints read the entry's whole text, so
    one rendered row is reported once."""
    return (not record.has_siblings and len(year) == 4
            and record.code not in DATE_CELL_OPEN_BY_DECISION_CODES)


def lint_open_end_unsupported(stage4: dict, blocks: list[tuple[str, str]]) -> list[dict]:
    """A record the document shows open-ended ("-Present") whose own source
    line states a closed span and no open marker (14bc; #1342, MIX11
    MOCDRL-01 and RSRRUF-04). WARN, one per record. Each open range on the
    page is tied to the one stage-4 record that starts in its year and shows
    the most of its words, and is not read when another record that could be
    the one shown is open in its source. An entry whose headings carry an
    open marker ("Current Grants") is not read: there the source itself
    calls the record open. A range date_cell_shape already judges
    (`_date_cell_shape_reads`) is left to it."""
    records, lines = [], {}
    for raw in stage4.get("entries", []):
        hierarchy = raw.get("hierarchy")
        headings = " ".join(map(str, hierarchy)) if isinstance(hierarchy, list) else ""
        heading_open = bool(_OPEN_MARKER_WORD_RE.search(
            f"{headings} {raw.get('context_heading') or ''}"))
        for record in _open_end_records(raw):
            records.append(record)
            if not heading_open:
                lines[len(records) - 1] = _source_closes(record, str(raw.get("text") or ""))
    shown: dict[int, tuple[str, str]] = {}
    for kind, unit in _rendered_units(blocks):
        words = _attribution_tokens(unit)
        for match in _rendered_open_dates(kind, unit):
            place = _closed_owner(_matching_records(match["year"], words, records), lines)
            if place is not None and not _date_cell_shape_reads(records[place], match["year"]):
                shown.setdefault(place, (match.group(0).strip(" ,|.\t"), unit))
    findings = []
    for place, (rendered, unit) in shown.items():
        line = lines[place]
        record = records[place]
        findings.append(_finding(
            "open_end_unsupported", OPEN_END_SEVERITY,
            f"entry {record.element_idx} ({record.code}): renders "
            f"'{rendered}', but its source line closes the span and has "
            f"no open marker",
            [unit[:OPEN_END_EVIDENCE_CHARS], line[:OPEN_END_EVIDENCE_CHARS]]))
    return findings
