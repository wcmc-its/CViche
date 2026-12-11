"""Section M2: research support -- current, past and pending funding (#398).

Unlike every other section here, M2 does not render into one template table. It
builds an individual label/value table per grant under the M2A/M2B/M2C headers,
which is why `_create_grant_table` is the largest thing in the module.

The section also re-buckets its own records. A grant coded M2A whose end date is
already past belongs under Past (Completed) Funding, and one whose status text
reads "Under review" belongs under Pending regardless of its dates. The status
rule lives in `normalization.grant_status_rebucket_target`, imported below; the
date rule is `reclassify_past_m2a_grants` here, and either move is annotated on
the grant as a comment.

Those rules, and the percent-effort rules above them, are module-level functions
taking plain data and returning plain data -- no `self`, no python-docx, and no
writes back into the records the caller handed in, which arrive copied
(`copy_entries_for_render`). `_fill_research_support` is the rendering half and
calls them. The verbose lines are a parsed contract (CODING_STANDARDS.md §7.1),
so the classifiers return their progress lines and the writer prints them,
rather than either half rewording one.

Known gap, unchanged by this move: `_create_grant_table` is a fixed-slot
`fields.get(...)` enumeration, so a stage-4 field it does not name is dropped
with no warning. `grant_number` used to be the standing example -- 528 of 537
corpus values reached no render -- until it was folded into the Award Source
label below; that fix is a one-off `.get()` addition, not a registry, so the
*next* unnamed field will drop exactly as silently. Adding a field means
editing this file, not just stage 4 (CODING_STANDARDS.md §7.3). What is new is
that the drop is at least *visible*: `CONSUMED_GRANT_FIELDS` lists every key the
renderer reads and `_create_grant_table` logs the leftovers at debug level. That
is a diagnostic, not a registry -- it tells you a field was dropped, it does not
render it.

Logging rule for this module: no `logger` call and no exception message
carries a value taken from the CV. Every one of them says what happened and why -- an effort figure was
discarded as unparseable or out of range, a title matched several project
names, a field was not consumed -- using counts, key names and module
constants only. The verbose `print` lines are the other channel and do quote
titles; those are the stage's parsed stdout contract (CODING_STANDARDS.md 7.1)
and are unchanged, word for word, from before this module was split out.
"""
import copy
import logging
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, NamedTuple, TypedDict, cast

try:
    from docx.oxml.xmlchemy import BaseOxmlElement
    from docx.table import Table
except ImportError as exc:
    raise ImportError(
        "python-docx is required for stage 6. Install with: pip install python-docx lxml"
    ) from exc

from unified_pipeline.core.honor_lines import (
    GRANT_MARKER,
    PI_ROLE_LEAD,
    heading_names_honors,
)
from unified_pipeline.core.text_norm import fold_quotes
from unified_pipeline.core.validators.grant_status_corrector import (
    AwardSpan,
    amount_digits,
    award_spans,
)

from ..formatting import (
    _format_currency,
    _set_cell_vertical_alignment,
    _set_font,
    _set_table_border,
    format_date_for_section,
    format_date_range,
    with_duration_span,
)
from ..normalization import (
    _deduplicate_repeated_content,
    grant_heading_is_past,
    grant_heading_rebucket_target,
    grant_heading_says_not_funded,
    grant_says_not_funded,
    grant_status_is_bucket_label,
    grant_status_is_empty_section_label,
    grant_status_rebucket_target,
    grant_status_says_running,
)
from ..parsing.dates import grant_end_date, grant_has_ended
from ..resolution import _get_cv_owner_name, _is_cv_owner
from ..sorting import sort_entries_reverse_chronological

logger = logging.getLogger(__name__)

# M2A/M2B/M2C -> WCM template section header text, in display order
# (docs/CODING_STANDARDS.md §8.2).
RESEARCH_SUPPORT_SECTIONS = (
    ('M2A', 'Current Research Funding'),
    ('M2B', 'Past (Completed) Funding'),
    ('M2C', 'Pending Funding'),
)
# The bucket whose amounts are requests, not awards (#1299, #1343).
PENDING_GRANT_CODE = 'M2C'
# The bucket of grants that have ended (Past (Completed) Funding).
PAST_GRANT_CODE = 'M2B'


class GrantFields(TypedDict, total=False):
    """One M2 record's `extracted_fields`, as this section reads it.

    The keys are the `fields.get(...)` slots in `_create_grant_table` and
    `_format_grant_duration`, plus `status`, which only the bucket rules read.
    Anything else stage 4 extracts for an M2 record reaches no row of the WCM
    grant block -- the module docstring's known gap -- so adding a
    `fields.get('x')` below means adding `x` here, or the key it now consumes
    still reads as dropped by `CONSUMED_GRANT_FIELDS`.

    `total=False`, and every value nullable, because that is what stage 4
    actually guarantees: it stores raw LLM JSON from a call made with
    `response_format={"type": "json_object"}` and no schema, and
    `coerce_field_value_types` (stage4/coercion.py) only joins lists of
    scalars, leaving every other shape as the model emitted it. This records
    the contract, it does not enforce it: every runtime `.get(...)` fallback
    and guard below stays exactly where it was (review thread 3932312407
    items 1 and 10).

    The value types are measured rather than assumed. The population is the
    335 records the 66-CV local corpus classifies M2A, M2B or M2C -- not the
    348 whose code merely starts "M2": the other 13 carry the bare parent
    code, which `RESEARCH_SUPPORT_SECTIONS` does not name, so this section
    never sees them. Those 335 carry these keys as `str` or as JSON null and
    as nothing else: `start_date` 285 str / 30 null, `title` 282/28, `end_date`
    267/48, `agency` 265/45, `pi_role` 229/81, `total_funding` 206/97,
    `grant_number` 97/213. Re-derive from `src/unified_pipeline/`::

        import collections, glob, json
        counts = collections.defaultdict(collections.Counter)
        for path in glob.glob('outputs/stage_4_field_extraction/*.json'):
            for entry in json.load(open(path)).get('entries') or []:
                if entry.get('taxonomy_code') in ('M2A', 'M2B', 'M2C'):
                    for key, value in (entry.get('extracted_fields') or {}).items():
                        counts[key][type(value).__name__] += 1

    Null is the ordinary case, not the exotic one --
    `fields.get('title', '')` really does hand back None on a record that
    carries the key empty, which is why the reads below are `or`-chained
    rather than defaulted, and why typing these `str` would have been a lie
    that hid it.

    Seven keys (`annual_direct_costs`, `funding_source`, `major_goals`,
    `narrative`, `non_financial_support`, `principal_investigator`, `status`)
    appear on no M2 record in that corpus at all, so their types come from
    their consumer rather than from data. The two money keys are the only ones
    widened past `str`: `_format_currency` documents "Number, string with
    digits, or empty value" and stage-4 coercion leaves a JSON number numeric.

    Structured stage-4 values -- a dict, or a list of record dicts -- are real
    and are what `normalization/fields.py` exists to absorb, but the shapes
    observed there are committee, address and phone fields, none of which are
    grant fields, and none of the 335 records shows one here.
    """

    agency: str | None
    funding_source: str | None
    sponsor: str | None
    annual_direct_costs: str | int | float | None
    # What the stage-4 M2 schema actually emits for a yearly amount
    # (`stage4/schemas.py`: "annual_funding": "Annual/yearly direct costs");
    # `annual_direct_costs` above is the older spelling, kept as the first read.
    annual_funding: str | int | float | None
    total_funding: str | int | float | None
    # M2C's schema spells a pending grant's amount and date these two ways (#1299).
    total_funding_requested: str | int | float | None
    submission_date: str | None
    # The CV owner's part of the award where the source table gives one beside
    # the total. Not an M2 schema field: stage 4 writes it under this key on
    # its own (#817, EBYSBC E14 YYVHNN-05).
    share_total: str | int | float | None
    pi_name: str | None
    principal_investigator: str | None
    date: str | None
    start_date: str | None
    end_date: str | None
    description: str | None
    major_goals: str | None
    narrative: str | None
    grant_number: str | None
    nct_number: str | None  # stage-4 output stored before #291 dropped the M4 schemas
    non_financial_support: str | None
    percent_effort: str | None
    pi_role: str | None
    role: str | None
    status: str | None
    notes: str | None
    co_investigators: str | None
    study_title: str | None
    text: str | None
    title: str | None
    trial_title: str | None


# Every stage-4 field key this section reads, derived from the record type above
# so the diagnostic and the contract cannot drift apart. Anything outside it
# reaches no row of the WCM grant block, which the module docstring's known gap
# says happens silently -- so `_create_grant_table` names the leftovers at debug
# level.
CONSUMED_GRANT_FIELDS: frozenset[str] = GrantFields.__optional_keys__

# "Individual's role in project including percent effort" and its variants: a
# source-table header row, not a grant. The phrase is searched over the first 60
# characters of the entry's FIRST line only (see `is_role_effort_header`), so a
# real grant that happens to mention a role or an effort further in survives.
_ROLE_EFFORT_PHRASES = r"(?:Individual's role|your role|role in project|percent effort)"
ROLE_EFFORT_HEADER_RE = re.compile(_ROLE_EFFORT_PHRASES, re.IGNORECASE)

# The same phrase followed, on its line, by a colon or pipe and then a value:
# "Percent Effort: | 35", "Role and percent effort: Example Co-I". That is a
# label|value grant row, not the template's header sentence, which is a bare
# phrase with nothing after it. The value must be something other than
# whitespace or a pipe, so "Percent Effort: |" (a label with a blank value cell)
# still reads as having no value.
ROLE_EFFORT_FIELD_ROW_RE = re.compile(
    _ROLE_EFFORT_PHRASES + r"[^\n]*?[:|]\s*[^\s|]", re.IGNORECASE
)
# A digit anywhere on the first line is a value written without a colon or pipe
# ("Percent effort 35%", "Role in project PI, 35% effort", "Example Agency
# Grant; role in project Co-I 55%"). The template's header sentence is words
# only, so a digit means a grant row, wherever on the line it sits.
ROLE_EFFORT_DIGIT_RE = re.compile(r"\d")
# How much of the first line is searched for the header PHRASE (unchanged from
# when the whole entry text was searched at this width). Only the phrase search
# is windowed: the digit and field-row checks read the whole first line, because
# a long label can put its value past this width ("Role in project and percent
# effort (calendar months per year): 1.2").
ROLE_EFFORT_HEADER_WINDOW = 60

# The only buckets a status rebucket may move a grant INTO. M2A is deliberately
# absent: `grant_status_rebucket_target` returns 'M2B', 'M2C' or None
# (normalization/records.py), and no status text promotes a grant back to
# Current. Kept as a named set so the rebucketer can say which code it was
# handed instead of dying on a dict lookup.
REBUCKET_TARGET_CODES = frozenset({'M2B', 'M2C'})

# One line under that header: "Project Title 0.01" / "Project Title .08FTE".
PROJECT_EFFORT_LINE_RE = re.compile(r'^(.+?)\s+(\d*\.?\d+)\s*(?:FTE)?$', re.IGNORECASE)

# A figure at or below this reads as a fraction of full time (0.08 -> 8%);
# above it, as a percentage already (25 -> 25%). Anything outside
# (0%, MAX_PERCENT_EFFORT] is not a percent effort at all and is dropped rather
# than rendered.
FRACTIONAL_EFFORT_CEILING = Decimal('1')
MAX_PERCENT_EFFORT = Decimal('100')
# Two decimal places: "1.5%" survives, ".08 FTE" does not become "8.00%", and a
# stray long decimal cannot render as a 12-digit percentage.
PERCENT_EFFORT_PRECISION = Decimal('0.01')

# End-date text that means "still running", so an M2A grant carrying it is
# never reclassified as completed however the year parses.
OPEN_ENDED_END_DATES = ('present', 'current', 'ongoing', '')

# The comment on a grant the CV marks running whose end date has passed: it
# stays under Current, and the faculty member is asked which is right (#2063).
ONGOING_PAST_END_NOTE = (
    'The CV lists this grant as ongoing, but its end date has passed. '
    'Please confirm its status.')

# The codes whose records `close_open_award_ends` reads: awarded funding.
AWARDED_GRANT_CODES = frozenset({'M2A', 'M2B'})
# A four-digit year inside a stage-4 date ("2019-03", "3/2019").
_FOUR_DIGIT_YEAR_RE = re.compile(r'\b((?:19|20)\d{2})\b')

# The goals phrase in a grant's own text or in a goals row of its own (#958),
# and four measured wording variants (#829): the WCM label "(Optional - The
# major goals of this project are): | <goal>", the plain "The major goals of
# this project are:<tab><goal>", the prose "The major goals of this project
# are to <goal>", singular "The major goal of this project is" (YME2VA),
# "...of this program are" (YME2VA), "...of this study are" (GHWROW, #1678),
# the bare "Major Goals:" / "Major Goals of (the) Project:" label with no
# project/program/study noun before the separator at all (BYFQBG), and A5IZ6Q's typo "The major gals of this project:" --
# plural only; the pattern below deliberately does not also accept the
# singular "gal", since no run has shown that typo. `proj` is the "of
# (this|the) project/program/study [are|is]" anchor. `sep` -- a colon, pipe, closing
# paren or tab -- is what makes the phrase a label rather than (with `proj`
# present) the start of the sentence; `rest` stops at the line end, since a
# table-form grant carries one source row per line. A bare label needs `sep`
# to read as a label at all -- checked in `parse_major_goals`, not here,
# because Python's `re` cannot express "`sep` required only when `proj` is
# absent" with one named group shared across alternatives. Without that
# check, a stray "major goal(s)" with neither anchor would swallow the rest
# of its line as if it were a whole-sentence claim.
#
# `_MAJOR_GOALS_ANCHOR_PATTERN` is factored out, rather than inlined twice,
# because `parse_major_goals` needs a *second*, shorter regex built from the
# same leading text: one that matches only the "major goal(s)" keyword itself,
# with none of the trailing groups below. Scanning occurrences of that short
# anchor (instead of `MAJOR_GOALS_LABEL_RE` itself) is what lets it walk past
# an unanchored "major goal(s)" mention to find a real, later label on the
# *same* line -- with the full pattern's own greedy `rest` group, a skipped,
# unanchored match's span already swallows the remainder of the line,
# including any real label in it, so nothing would be left to find.
#
# The leading determiner is part of the anchor because a whole-sentence goal
# (`proj` with no `sep`) is returned from the anchor's start: "This major goals
# of this project to ..." (ITMPWP, #2157 item 27) rendered "major goals of ...",
# its first word cut, when only "the" was accepted.
_MAJOR_GOALS_ANCHOR_PATTERN = r'(?:\b(?:the|this|these)\s+)?major\s+(?:goals?|gals)\b'
MAJOR_GOALS_LABEL_RE = re.compile(
    _MAJOR_GOALS_ANCHOR_PATTERN
    + r'(?P<proj>\s+of\s+(?:this\s+|the\s+)?(?:project|program|study)(?:\s+(?:are|is))?)?'
    + r'(?P<sep>[ \t]*[:|)\t][ \t:|)]*)?'
    + r'(?P<rest>[^\n]*)',
    re.IGNORECASE,
)
_MAJOR_GOALS_ANCHOR_RE = re.compile(_MAJOR_GOALS_ANCHOR_PATTERN, re.IGNORECASE)
# A paragraph-form grant tab-separates its fields, and the one observed after a
# goal is the role ("...prognosis.<tab>Role: PI"). Any other tab stays in the
# goal: a wrapped source line is tab-joined as well. A space-joined role ends
# the goal only as a "Role:" label (WWSEWY, #1678): "the role of" is prose.
MAJOR_GOALS_VALUE_END_RE = re.compile(
    r'\t(?=(?:your\s+)?role\b)|\s(?=(?:your\s+)?role\s*:)', re.IGNORECASE)


class UnsupportedRebucketTargetError(ValueError):
    """A status rule asked for a funding bucket this section cannot render into.

    Preventive, with no incident behind it: today
    `grant_status_rebucket_target` returns only 'M2B', 'M2C' or None, so this
    cannot fire. The point is what happens the day it returns something else --
    a bare KeyError off `bucket_lists[target]`, naming neither the code nor the
    grant, is a poor way to find that out (review thread 3932312407 item 2).
    """


def normalize_percent_effort(effort_value: str) -> str | None:
    """Render one raw effort figure as the percentage the WCM row shows.

    `0.015 -> '1.5%'`, `0.08 -> '8%'`, `1.5 -> '1.5%'`, `25 -> '25%'`; no
    trailing '.0'. Returns None for a figure this section will not show at all:
    unparseable, not a number, zero or negative, or over 100%.

    "Unparseable" and "not a number" are two guards, not one, because Decimal
    splits them: `Decimal('abc')` raises InvalidOperation from the constructor,
    but `Decimal('NaN')` constructs happily and then raises the same exception
    off the very next line -- every comparison against a NaN signals. The
    docstring promised None for both and the code only delivered one, so the
    `is_nan()` guard below makes the code match the contract rather than the
    contract match the code. Widened rather than narrowed on purpose: the
    function is module-public, `normalize_percent_effort` is what the M2 tests
    call directly, and a docstring that says "returns None for unparseable"
    while raising is the more expensive of the two lies. `Decimal('Infinity')`
    needs no guard -- it compares fine and the range check below already
    discards it, in both signs.

    Not reachable from the production call sites, the `PROJECT_EFFORT_LINE_RE`
    matches inside `_is_effort_pair` and `filter_role_effort_headers`: group 2
    is digits with at most one decimal point and no letter, so it can never
    hand over the string "nan". Stage 6 renders
    the same bytes either way -- this is a contract fix, not a bug fix.

    The two int() calls this replaces did not round, they truncated, and did it
    on both branches: `int(0.015 * 100)` rendered a 1.5% effort as "1%" and
    `int(1.5)` rendered a 1.5% effort as "1%" as well, while 0 rendered as "0%"
    and 150 as "150%" (review thread 3932312407 item 3). Decimal, not float, so
    the fraction branch cannot land on 1.4999999999999998.
    """
    try:
        value = Decimal(effort_value)
    except InvalidOperation:
        logger.debug("Discarded a percent effort figure: not a number")
        return None
    if value.is_nan():
        logger.debug("Discarded a percent effort figure: NaN")
        return None
    percent = value * 100 if value <= FRACTIONAL_EFFORT_CEILING else value
    if percent <= 0 or percent > MAX_PERCENT_EFFORT:
        logger.debug(
            "Discarded a percent effort figure: outside the range (0, %s] percent",
            MAX_PERCENT_EFFORT,
        )
        return None
    text = format(percent.quantize(PERCENT_EFFORT_PRECISION, rounding=ROUND_HALF_UP), 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return f"{text}%"


def _print_verbose(messages: list[str], verbose: bool) -> None:
    """Print what a pure classifier reported, if the generator is verbose.

    The classifiers below return their progress lines instead of printing them,
    because stage stdout is a parsed contract (CODING_STANDARDS.md 7.1) and the
    strings therefore have to survive the split from rendering unchanged.
    """
    if verbose:
        for message in messages:
            logger.debug(message)


#: The key a render copy carries the `id()` of the pipeline entry it was
#: copied from under (`copy_entries_for_render`). Later copies keep it, so a
#: grant's table rows are recorded against the entry dedup kept (#2174).
RENDER_ORIGIN_KEY = '_render_origin_id'


def copy_entries_for_render(entries: list[dict]) -> list[dict]:
    """Shallow-copy one bucket's entries so classification never writes through
    to the caller's pipeline records (review thread 3932312407 item 1).

    Both levels this section writes to are copied: the entry itself, which gains
    `reclassification_note`, and its `extracted_fields`, which gains
    `percent_effort`. Nothing here writes any deeper, so deeper values stay
    shared. A non-dict `extracted_fields` is passed through exactly as it
    arrived rather than coerced -- a malformed record still fails where it
    always did, instead of failing somewhere new. Each copy names its
    original under `RENDER_ORIGIN_KEY`.
    """
    copies: list[dict] = []
    for entry in entries:
        clone = dict(entry)
        clone.setdefault(RENDER_ORIGIN_KEY, id(entry))
        fields = clone.get('extracted_fields')
        if isinstance(fields, dict):
            clone['extracted_fields'] = dict(fields)
        copies.append(clone)
    return copies


def _is_effort_pair(line: str) -> bool:
    """True for a "<project> <effort>" line whose effort is a real percent effort.

    The shape alone (`PROJECT_EFFORT_LINE_RE`: anything, whitespace, a number at
    the end of the line) also fits "Years Inclusive: | 2031 - 2033" and "Total
    Direct Costs: | 12345", so the number has to normalize as well. The filter
    harvests nothing from a pair whose effort `normalize_percent_effort`
    rejects, so such a line is not something it reads.
    """
    match = PROJECT_EFFORT_LINE_RE.search(line)
    return match is not None and normalize_percent_effort(match.group(2)) is not None


def is_role_effort_header(text: str) -> bool:
    """True when an entry's text is the template's role/effort header row.

    The header is the entry's FIRST line, a bare phrase such as "Individual's
    role in project including percent effort", with the "<project> <effort>"
    pairs on the lines below it. Three things this refuses that the old
    first-60-characters test accepted, each of which silently dropped real
    grant values (#1227):

    * a phrase that only appears on a later line -- "Years Inclusive: | ...",
      then "Percent Effort: | 5" -- because the 60-character window reached
      across the newline;
    * a first line that is itself a label|value row, "Percent Effort: | 35":
      the phrase is a field label there, and what follows it is the value;
    * a first line carrying a value with no colon or pipe, "Percent effort
      35%" or "Role in project PI, 35% effort": the header sentence is words
      only, so a digit anywhere on that line marks a grant row.

    The digit and field-row checks read the WHOLE first line; only the phrase
    search is limited to the first 60 characters. A long label that puts its
    value past character 60 is still a grant row.

    One more refusal comes from the lines BELOW the first: every non-blank one
    must be a "<project> <effort>" pair whose effort normalizes (`_is_effort_pair`),
    the only thing `filter_role_effort_headers` reads out of a header. A first
    line that is a blank label ("Percent Effort: |") with "Total Direct Costs: |
    ..." or "Years Inclusive: | 2031 - 2033" under it is a grant fragment, not a
    header, and the filter would otherwise drop those rows with it. So a header
    is removed only when nothing is left under it or everything under it is a
    pair the filter reads. A pair whose effort `normalize_percent_effort`
    rejects (0, 150, a year) is not one, so a header over such a row is kept
    and surfaces, rather than losing the row. A blank label on its own, with
    nothing below it, still counts as a header row: there is nothing to lose
    and it keeps an empty line out of the Appendix.

    The decision is made on text shape, not on the stage-4 fields, because the
    real header row has fields too: stage 4 reads a `title` and a
    `percent_effort` off its first project line.
    """
    first_line, _, body = text.partition('\n')
    window = first_line[:ROLE_EFFORT_HEADER_WINDOW]
    if not ROLE_EFFORT_HEADER_RE.search(window):
        return False
    if ROLE_EFFORT_DIGIT_RE.search(first_line):
        return False
    if ROLE_EFFORT_FIELD_ROW_RE.search(first_line):
        return False
    body_lines = [line.strip() for line in body.split('\n') if line.strip()]
    return all(_is_effort_pair(line) for line in body_lines)


def filter_role_effort_headers(
    entries: list[dict], effort_lookup: dict[str, str]
) -> tuple[list[dict], list[str]]:
    """Split the role/effort header rows out of one bucket's entries.

    Such a row is not a grant: it is a source-table header whose body lists
    "<project name> <effort>" pairs, e.g. "Individual's role in project
    including percent effort" then "Project Alpha 0.01" on the next line. The
    pairs are added to `effort_lookup` (normalized project name -> "1%") and
    the row itself is dropped from the entries to render.

    `effort_lookup` is the section's own accumulator and is extended in place,
    because the count reported per header row is cumulative across all three
    buckets and always has been. Returns (entries to render, verbose lines).
    """
    filtered: list[dict] = []
    messages: list[str] = []
    for entry in entries:
        text = entry.get('text', '')
        if not is_role_effort_header(text):
            filtered.append(entry)
            continue
        for line in text.split('\n')[1:]:  # Skip the header line
            line = line.strip()
            if not line:
                continue
            effort_match = PROJECT_EFFORT_LINE_RE.search(line)
            if not effort_match:
                continue
            # Normalize to percentage (0.01 -> 1%, .08 -> 8%, 0.015 -> 1.5%)
            effort_pct = normalize_percent_effort(effort_match.group(2))
            if effort_pct is None:
                continue
            effort_lookup[effort_match.group(1).strip().lower()] = effort_pct
        messages.append(
            f"  Filtered role/effort header entry, extracted {len(effort_lookup)} effort values")
    return filtered, messages


def match_effort_for_title(title: str, effort_lookup: dict[str, str]) -> str | None:
    """Resolve one normalized grant title to an extracted percent effort.

    Normalized exact match first. Substring matching stays as the explicit
    fallback -- a source table really does write "Project Alpha" in the effort
    header and "Project Alpha: aims 1-3" in the grant list -- but it no longer
    guesses: a title that substring-matches more than one project name gets
    nothing.

    The old rule was substring-only and took the first hit in insertion order,
    so with both "Project Alpha" (1%) and "Project Alpha Extended" (8%) in the
    header, the *Extended* grant was handed Alpha's 1% (review thread
    3932312407 item 6). Exact-first settles that pair outright; the
    ambiguity rule covers the pairs no exact match settles.
    """
    exact = effort_lookup.get(title)
    if exact is not None:
        return exact
    candidates = [effort for project_name, effort in effort_lookup.items()
                  if project_name in title or title in project_name]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        logger.debug(
            "Assigned no percent effort: the grant title substring-matches %d "
            "project names in the effort header", len(candidates))
    return None


def apply_effort_to_grants(entries: list[dict], effort_lookup: dict[str, str]) -> list[str]:
    """Attach each extracted percent effort to the grant whose title it names.

    An effort already on the record wins -- the lookup only fills a gap.
    Writes land on this section's copies of the records (`copy_entries_for_render`),
    never on the caller's. Returns the verbose lines.
    """
    messages: list[str] = []
    for entry in entries:
        fields = cast(GrantFields, entry.get('extracted_fields') or {})
        title = (fields.get('title', '') or '').lower().strip()
        if not title or fields.get('percent_effort'):
            continue
        # Try to find matching effort in lookup
        effort = match_effort_for_title(title, effort_lookup)
        if effort is None:
            continue
        fields['percent_effort'] = effort
        messages.append(f"  Matched effort {effort} to '{title[:40]}...'")
    return messages


def explicit_status_target(entry: dict) -> tuple[str | None, str | None]:
    """The bucket a grant's own words put it in: its status field, or, when the
    status names no bucket (absent, or a word the vocabulary does not know, like
    "withdrawn", "Funded", "NCE"), the heading the CV filed it under (#981, #982).

    Judgement call, when both name a bucket and disagree: the status wins. It is
    the grant's own word, and #210 ruled an explicit status beats other signals.
    The hazard that argues for the heading ("Review completed" under a Pending
    heading filing the grant Completed) is closed in the vocabulary instead: a
    "completed" that follows "review" or "visit" names no bucket."""
    fields = cast(GrantFields, entry.get('extracted_fields') or {})
    heading_target = grant_heading_rebucket_target(entry.get('hierarchy') or [])
    status_target = grant_status_rebucket_target(str(fields.get('status') or ''))
    if not status_target[0]:
        return heading_target
    return status_target


def rebucket_grants_by_status(
    m2a_entries: list[dict], m2b_entries: list[dict], m2c_entries: list[dict]
) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """Move grants between buckets on their own extracted status text (#210).

    An explicit "Under review" / "Not funded" beats date inference, which is why
    this runs before `reclassify_past_m2a_grants`. Returns the three buckets in
    M2A/M2B/M2C order plus the verbose lines; the inputs are left as they were.

    Raises:
        UnsupportedRebucketTargetError: the status rule named a bucket outside
            REBUCKET_TARGET_CODES. Not swallowed and not defaulted to a bucket
            of our choosing: filing a grant under a guess is worse than
            stopping (CODING_STANDARDS.md 5.4).
    """
    current = list(m2a_entries)
    completed = list(m2b_entries)
    pending = list(m2c_entries)
    bucket_lists = {'M2B': completed, 'M2C': pending}
    messages: list[str] = []
    for source_code, source_list in (('M2A', current), ('M2B', completed)):
        for position, entry in enumerate(list(source_list)):
            fields = cast(GrantFields, entry.get('extracted_fields') or {})
            target, note = explicit_status_target(entry)
            if not target or target == source_code:
                continue
            title = str(fields.get('title') or 'Unknown')
            if target not in REBUCKET_TARGET_CODES:
                # The grant is identified by its position, not its title: this
                # message reaches a traceback and from there the pod logs, and a
                # grant title is CV content.
                raise UnsupportedRebucketTargetError(
                    f"grant_status_rebucket_target returned bucket {target!r} for "
                    f"{source_code} grant #{position}; research support renders "
                    f"only {sorted(REBUCKET_TARGET_CODES)}"
                )
            source_list.remove(entry)
            entry.setdefault('reclassification_note', note)
            bucket_lists[target].append(entry)
            messages.append(f"  Status rebucket {source_code}->{target}: '{title[:40]}'")
    return current, completed, pending, messages


def reclassify_past_m2a_grants(
    m2a_entries: list[dict], m2b_entries: list[dict], as_of: date
) -> tuple[list[dict], list[dict], list[str]]:
    """Move M2A grants whose end date is already past into M2B, with a note.

    "Past" is `grant_has_ended`: before `as_of` at the precision the end date
    states, so a grant that ended in April is Completed by October (#1713).
    `as_of` is a parameter rather than a clock read so the boundary is testable
    and re-rendering an old document reproduces the buckets it had (review
    thread 3932312407 item 7). Returns (M2A, M2B, verbose lines); the inputs are
    left as they were.

    A grant whose own status says it is running (`grant_status_says_running`:
    "Ongoing", "Active") stays under Current however its end date reads, with
    a comment asking the faculty member to confirm (#2063: three grants the
    CV marks 'Ongoing' rendered under Past with 'Status: Ongoing' in their own
    tables). Judgement call: only the status field counts, not an "Active"
    heading. A heading over a list the CV stopped updating is the case this
    rule exists for, and a grant's own status line is not.
    """
    current = list(m2a_entries)
    completed = list(m2b_entries)
    messages: list[str] = []

    # Check each M2A entry for past end dates
    entries_to_move = []
    for entry in current:
        fields = cast(GrantFields, entry.get('extracted_fields') or {})
        end_date = fields.get('end_date', '')

        # Parse end date to check if it's in the past
        if end_date and end_date.lower() not in OPEN_ENDED_END_DATES:
            end = grant_end_date(end_date, as_of, fields.get('start_date'))
            if end is None or not grant_has_ended(end, as_of):
                continue
            if grant_status_says_running(fields.get('status')):
                entry.setdefault('reclassification_note', ONGOING_PAST_END_NOTE)
                continue
            # This grant has ended - reclassify to M2B
            entries_to_move.append((entry, end_date, end.year))

    # Move entries and add reclassification comments
    for entry, end_date, end_year in entries_to_move:
        current.remove(entry)

        # Add reclassification note to the entry
        if 'reclassification_note' not in entry:
            entry['reclassification_note'] = f"Reclassified from Current (M2A) to Completed (M2B): end date {end_date} is before {as_of.isoformat()}"

        completed.append(entry)

        title = (entry.get('extracted_fields') or {}).get('title') or 'Unknown'
        messages.append(f"  Reclassified to M2B: '{title[:40]}...' (ended {end_year})")

    return current, completed, messages


def promote_open_ended_m2b_grants(
    m2a_entries: list[dict], m2b_entries: list[dict], as_of: date
) -> tuple[list[dict], list[dict], list[str]]:
    """Move M2B grants that are still running into M2A, with a note (#981).

    The mirror of `reclassify_past_m2a_grants`: an end date of 'present', or
    one that has not ended by `as_of` (`grant_has_ended`, #1713), is a current
    grant, however stage 3b coded it. A
    grant with no end date is left alone -- nothing says it is running -- and so
    is one whose own status or heading names its bucket
    (`explicit_status_target`) or a heading that files it as past, which beats
    date inference. Returns
    (M2A, M2B, verbose lines); the inputs are left as they were.
    """
    current = list(m2a_entries)
    completed = list(m2b_entries)
    messages: list[str] = []
    for entry in list(completed):
        fields = cast(GrantFields, entry.get('extracted_fields') or {})
        end_date = str(fields.get('end_date') or '').strip()
        if not end_date or 'reclassification_note' in entry:
            continue
        if explicit_status_target(entry)[0] or grant_heading_is_past(
                entry.get('hierarchy') or []):
            continue
        end = grant_end_date(end_date, as_of, fields.get('start_date'))
        if end_date.lower() in OPEN_ENDED_END_DATES:
            running = True
        else:
            running = end is not None and not grant_has_ended(end, as_of)
        if not running:
            continue
        completed.remove(entry)
        entry['reclassification_note'] = (
            f"Reclassified from Completed (M2B) to Current (M2A): end date "
            f"{end_date} is not before {as_of.isoformat()}"
        )
        current.append(entry)
        title = fields.get('title') or 'Unknown'
        messages.append(f"  Reclassified to M2A: '{title[:40]}...' (ends {end_date})")
    return current, completed, messages


def _year_of(date_text: object) -> int | None:
    """The four-digit year a stage-4 date names, or None."""
    match = _FOUR_DIGIT_YEAR_RE.search(str(date_text or ''))
    return int(match.group(1)) if match else None


def own_award_end(record: GrantFields, spans: list[AwardSpan]) -> str | None:
    """The end date the CV wrote on `record`'s own award line, when stage 4
    gave the record an open end ('present') instead (MOCDRL-01).

    The record's award line is the one `award_spans` line holding the
    record's own amount, and starting in the record's start year when it has
    one. Exactly one such line, and a closed one, or None: the record's open
    end is left as stage 4 wrote it."""
    end_date = str(record.get('end_date') or '').strip().lower()
    digits = amount_digits(record.get('total_funding'))
    if end_date not in OPEN_ENDED_END_DATES or not end_date or not digits:
        return None
    start_year = _year_of(record.get('start_date'))
    lines = [span for span in spans if digits in span.amounts
             and (start_year is None or span.start_year == start_year)]
    if len(lines) != 1:
        return None
    return lines[0].end or None  # an open line's `end` is '': it closes nothing


def close_open_award_ends(entries: list[dict], records_key: str) -> list[dict]:
    """`entries` with every awarded grant record's open end replaced by the
    closed end its own award line gives (`own_award_end`). Runs before
    fan-out, while each entry still holds its whole text.

    Stage 4 can copy a project's '9/2020-present' onto an award inside it
    whose line reads '$7,500 9/2020-8/2021', and the award then renders as
    current funding running to the present (MOCDRL-01, #1634 reopened). An
    entry this changes is copied (the entry, its fields and its records list);
    every other entry is passed through as it arrived."""
    out: list[dict] = []
    for entry in entries:
        fields = entry.get('extracted_fields')
        if entry.get('taxonomy_code') not in AWARDED_GRANT_CODES or not isinstance(fields, dict):
            out.append(entry)
            continue
        spans = award_spans(str(entry.get('text') or ''))
        ends = [own_award_end(cast(GrantFields, record), spans)
                for record in _grant_and_stage4_records(fields, records_key)]
        if not any(ends):
            out.append(entry)
            continue
        clone = copy.deepcopy(entry)
        targets = _grant_and_stage4_records(clone['extracted_fields'], records_key)
        for record, end in zip(targets, ends, strict=True):
            if end:
                record['end_date'] = end
        out.append(clone)
    return out


def _grant_and_stage4_records(fields: dict, records_key: str) -> list[dict]:
    """A grant's own fields, then each record dict stage 4 listed under `records_key`."""
    records = fields.get(records_key)
    listed = records if isinstance(records, list) else []
    return [fields, *(record for record in listed if isinstance(record, dict))]


def parse_major_goals(text: str | None) -> str | None:
    """The faculty member's own goal text after a goals label, verbatim (#958).

    Two shapes carry it. A label -- `MAJOR_GOALS_LABEL_RE` with a separator
    (`sep`) after the anchor -- is followed by the goal, which is returned
    without the label. Without a separator the phrase must still carry the "of
    (this|the) project/program/study [are|is]" anchor (`proj`): it opens the faculty
    member's own sentence ("The major goals of this project are to ..."), and
    the whole sentence is the goal. A match with neither `proj` nor `sep` --
    some other use of "major goal(s)" with no project/program/study noun and no
    separator -- is not a label at all, so it is left as grant content rather
    than treated as an unbounded whole-sentence claim.

    That "leave it as grant content" choice is per-match, not per-text: a
    single `.search()` would stop at the first "major goal(s)" mention even
    when it is the unanchored kind and a real, anchored label follows later in
    the same text -- on the same line or a later one -- silently dropping the
    real label. So this walks every occurrence of the bare "major goal(s)"
    anchor (`_MAJOR_GOALS_ANCHOR_RE`, not `MAJOR_GOALS_LABEL_RE` itself: its
    greedy `rest` group would swallow a same-line label into the very
    unanchored match being skipped) and, at each one, tries the full label
    pattern anchored to that position (`.match(text, pos)`), taking the first
    that is actually anchored (`proj` or `sep`). An unanchored mention is
    skipped rather than treated as the answer. Either way only surrounding
    whitespace is stripped. An empty label is no goal either: None, so no row
    renders.
    """
    text = text or ''
    match = next(
        (candidate for candidate in (
            MAJOR_GOALS_LABEL_RE.match(text, anchor.start())
            for anchor in _MAJOR_GOALS_ANCHOR_RE.finditer(text)
        ) if candidate and (candidate['proj'] or candidate['sep'])),
        None,
    )
    if match is None or not match['rest'].strip():
        return None
    goal = match['rest'] if match['sep'] else match.group(0)
    return MAJOR_GOALS_VALUE_END_RE.split(goal, maxsplit=1)[0].strip()


def fill_major_goals_from_text(entries: list[dict]) -> None:
    """Give a grant the goal written in its own text when stage 4 left none (#958).

    Stage 4 never extracts `major_goals` for M2 records, so a goal stated inside
    the grant entry reached no row. Writes land on this section's copies of the
    records (`copy_entries_for_render`), never on the caller's.
    """
    for entry in entries:
        fields = cast(GrantFields, entry.get('extracted_fields') or {})
        if not fields.get('major_goals'):
            fields['major_goals'] = parse_major_goals(entry.get('text'))


def _spans_element(entry: dict, element_idx: int) -> bool:
    """True when `element_idx` lies inside the entry's own source-element range."""
    start, end = entry.get('element_idx_start'), entry.get('element_idx_end')
    return isinstance(start, int) and isinstance(end, int) and start <= element_idx <= end


def claim_goal_rows(grants: list[dict], rows: list[dict]) -> list[tuple[dict, dict]]:
    """Attach each goals-row entry to the one grant whose source table holds it (#958).

    When the goals row sits in a table of its own, stage 2 emits it as a
    separate `table_row` entry whose `parent_idx` is a source element inside the
    grant's own `element_idx_start..element_idx_end` range, and 3b classifies it
    T, so it went to the Appendix. The signal is that range, not proximity: a
    row inside no grant's range, or inside two (ambiguous), is left alone, and
    so is one whose goal differs from a goal the grant already carries -- the
    row is then still the only place that text appears.

    Returns (row, grant) pairs. The grant's copied fields gain `major_goals`; the
    row itself is not touched. The caller decides which rows actually left the
    Appendix, because only a grant that rendered took its goal with it.
    """
    claimed: list[tuple[dict, dict]] = []
    for row in rows:
        goal = parse_major_goals(row.get('text'))
        parent_idx = row.get('parent_idx')
        if goal is None or not isinstance(parent_idx, int):
            continue
        owners = [grant for grant in grants if _spans_element(grant, parent_idx)]
        if len(owners) != 1:
            continue
        fields = cast(GrantFields, owners[0].get('extracted_fields') or {})
        existing = fields.get('major_goals')
        if existing and existing != goal:
            continue
        fields['major_goals'] = goal
        claimed.append((row, owners[0]))
    return claimed


# A grant row that only points back at an earlier one (#1485): "1979-81 NIH
# NS-10304 (see above), total $20,350." or "1989-92 NIH NS-21981 Renewal, PI".
# The key is the label the resolved row's title carries. "competing renewal" is
# listed before "renewal" so the longer phrase wins the alternation.
BACK_REFERENCE_KINDS = (
    ('see above', 'continuation'),
    ('continuation', 'continuation'),
    ('competing renewal', 'renewal'),
    ('renewal', 'renewal'),
)
BACK_REFERENCE_RE = re.compile(
    r'\b(' + '|'.join(re.escape(phrase) for phrase, _ in BACK_REFERENCE_KINDS) + r')\b',
    re.IGNORECASE,
)
_BACK_REFERENCE_LABELS = dict(BACK_REFERENCE_KINDS)
# A note that is nothing but the back-reference ("see above", "(Renewal)"): it
# says nothing once the title carries the label, so it is dropped.
BACK_REFERENCE_NOTE_RE = re.compile(
    r'^\W*(?:' + '|'.join(re.escape(phrase) for phrase, _ in BACK_REFERENCE_KINDS) + r')\W*$',
    re.IGNORECASE,
)
# A grant-number token identifies the award only when it carries this many
# digits: "NS-10304" does, a bare activity code like "R01" does not.
GRANT_ID_MIN_DIGITS = 4
_GRANT_ID_TOKEN_SPLIT_RE = re.compile(r'[\s,;()\[\]]+')
_TITLE_KEYS = ('title', 'trial_title', 'study_title')


def grant_id_tokens(grant_number: str | None) -> frozenset[str]:
    """The award identifiers in a grant number, normalized for comparison.

    "NIH NS-21981" and "NS-21981" both give {"NS21981"}: the agency word carries
    no digits and drops out, and punctuation inside a token is ignored.
    """
    tokens = (re.sub(r'[^0-9A-Z]', '', token.upper())
              for token in _GRANT_ID_TOKEN_SPLIT_RE.split(grant_number or ''))
    return frozenset(token for token in tokens
                     if sum(char.isdigit() for char in token) >= GRANT_ID_MIN_DIGITS)


def _grant_title(fields: GrantFields) -> str:
    return next((str(fields.get(key) or '').strip() for key in _TITLE_KEYS
                 if str(fields.get(key) or '').strip()), '')


def _back_reference_label(entry: dict) -> str | None:
    """'continuation' or 'renewal' for an untitled row that points back, else None."""
    fields = cast(GrantFields, entry.get('extracted_fields') or {})
    if _grant_title(fields):
        return None
    match = BACK_REFERENCE_RE.search(entry.get('text') or '')
    return _BACK_REFERENCE_LABELS[match.group(1).lower()] if match else None


def _source_start(entry: dict) -> int | None:
    start = entry.get('element_idx_start')
    return start if isinstance(start, int) else None


def _find_referent(row: dict, titled: list[dict]) -> dict | None:
    """The nearest earlier titled grant sharing an award identifier with `row`.

    The grant number, not proximity, is the link: in the RINASX record that
    raised #1485 none of the three back-reference rows points at the grant
    directly before it. No shared identifier, or no source position, is no match.
    """
    row_start = _source_start(row)
    row_ids = grant_id_tokens(cast(GrantFields, row['extracted_fields']).get('grant_number'))
    if row_start is None or not row_ids:
        return None
    earlier = [
        (start, grant) for grant in titled
        if (start := _source_start(grant)) is not None and start < row_start
        and row_ids & grant_id_tokens(
            cast(GrantFields, grant['extracted_fields']).get('grant_number'))
    ]
    return max(earlier, key=lambda pair: pair[0], default=(None, None))[1]


def _attach_to_referent(row: dict, referent: dict, label: str) -> None:
    """Give a back-reference row its referent's title, and PI when it names none."""
    fields = cast(GrantFields, row['extracted_fields'])
    source = cast(GrantFields, referent['extracted_fields'])
    fields['title'] = f'{_grant_title(source)} ({label})'
    if not fields.get('pi_name') and not fields.get('pi_role'):
        fields['pi_name'] = source.get('pi_name')
        fields['pi_role'] = source.get('pi_role')
    if BACK_REFERENCE_NOTE_RE.match(str(fields.get('notes') or '')):
        fields['notes'] = None


def resolve_grant_back_references(grants: list[dict]) -> int:
    """Title each "see above" / "Renewal" grant row after the grant it continues (#1485).

    A CV that lists a continuation or renewal as its own row gives it only a
    grant number, dates and money. Rendered as is, it is a grant with no title,
    and the reverse-date sort puts it under an unrelated grant, so "see above"
    names the wrong project. Such a row -- no title, a back-reference word in
    its text -- takes the title of the earlier grant with the same award
    identifier, labelled "(continuation)" or "(renewal)", plus that grant's PI
    name and role when the row states neither. A row with no such grant is left
    as it was. Writes land on this section's copies (`copy_entries_for_render`).

    Returns how many rows were resolved.
    """
    titled = [grant for grant in grants
              if _grant_title(cast(GrantFields, grant.get('extracted_fields') or {}))]
    resolved = 0
    for row in grants:
        label = _back_reference_label(row)
        referent = _find_referent(row, titled) if label else None
        if label and referent:
            _attach_to_referent(row, referent, label)
            resolved += 1
    return resolved


# A grant's own text often names its PI, and `co_investigators` (which resolve_pi_name
# no longer reads) sometimes held exactly that name. These are the shapes the
# corpus carries, tried in this order, first hit wins:
#
#   "PI: Lee", "(PI Park)", "[PI Dr. Ann B. Cole, ..."
#   "Principal Investigator: Sam Ortiz", "Principal Investigators: A & B"
#   "Nguyen (PI)", "Lee & Park (MPI)", "Dr. Ana Cruz (Principal Investigator)"
#   "M. Silva, Principal Investigator", "Rosa Diaz, PI"
#   "[PIs Dr. Ann Cole, Dr. Ben Hale, et al.]" (comma-separated names)
#
# Every shape wants a capitalised name, which is what keeps "PI: 75%",
# "Subcontract-PI: $103,886" and "PI: smith" from matching. "Co-PI:" and
# "Subcontract-PI:" are refused by the lookbehind (a hyphen or word character
# before the "PI"): they name someone who is not the grant's PI. The separator
# after a colon is spaces only, so a tab-delimited "PI:\t<next cell>" does not
# read the next cell as a name. A name is a capitalised, digit-free token plus up
# to PI_NAME_MAX_EXTRA_TOKENS more ("Dr." counts as a token), all on one line and
# starting at a word boundary; two names may join with "&" or "and". A name that
# would run past the token limit ("PI Kim Tu Thi Tran" at four tokens) does not
# match at all rather than truncating to a wrong name. The "Name, Principal
# Investigator" shape needs at least two tokens, so "Institute of Chicago,
# Principal Investigator" (the owner's own role) does not read "Chicago" as a PI.
PI_NAME_MAX_EXTRA_TOKENS = 3
_PI_NAME_TOKEN = r"[A-Z](?:[^\W\d_]|[.'\u2019-])*"
_PI_NAME_END = r"(?![\w'\u2019-]| +[A-Z])"


def _pi_name(min_extra_tokens: int) -> str:
    """A name pattern: `min_extra_tokens`..PI_NAME_MAX_EXTRA_TOKENS tokens after the first."""
    return (
        r"(?<![\w-])" + _PI_NAME_TOKEN
        + r"(?: +" + _PI_NAME_TOKEN + r"){%d,%d}" % (min_extra_tokens, PI_NAME_MAX_EXTRA_TOKENS)
        + _PI_NAME_END
    )


_PI_NAMES = _pi_name(0) + r"(?: +(?:&|and) +" + _pi_name(0) + r")*"
PI_LABEL_PATTERNS = (
    re.compile(r"(?:(?<![-\w])PI: *|[(\[]PI +)(" + _PI_NAMES + r")"),
    re.compile(r"(?<![-\w])Principal Investigators?: *(" + _PI_NAMES + r")"),
    re.compile(r"(" + _PI_NAMES + r") +\((?:PI|MPI|Principal Investigator)\)"),
    re.compile(r"(" + _pi_name(1) + r"), (?:Principal Investigator|PI)\b"),
    re.compile(r"[(\[]PIs +(" + _pi_name(0) + r"(?:, +" + _pi_name(0) + r")*)"),
)
# A role that is a bare PI label for the CV owner: "PI", "P.I.", "P. I.", "(PI)",
# "PI:", "Sole PI", in any case. Since #1410, stage 4 writes an owner labelled
# "Principal Investigator in ..." as pi_role "PI". The "principal" +
# "investigator" test in `_role_names_owner_as_pi` does not see that, so the
# owner's own grants rendered an empty PI-name cell (JIJRSN-01). Matched against the whole role, so "Co-PI",
# "Sub-PI", "MPI", "Multiple PI", "Site PI" and "Contact MPI" never read as the
# owner being the grant's PI. "Sole" is the only qualifier the corpus carries
# that still means the PI; "Contact PI" does not occur, so it is not accepted.
OWNER_IS_PI_ROLE_RE = re.compile(r"\(?\s*(?:sole\s+)?p\.?\s*i\.?\s*\)?\s*:?", re.IGNORECASE)
# Joins the owner's roles on one grant ("PI/Program Director", "PD/PI", #2157
# item 29). Such a role names the owner as PI only when one part is a bare PI
# label and every other part is a directorship (`_DIRECTORSHIP_ROLE_RE`): the
# training-grant PD/PI pair. Any other partner keeps the role unresolved --
# "Co-PD/PI", "Mentor/PI", "Administrator/PI", "Co-I/PI", "PI/Co-PI" -- since
# the part beside the PI may make someone else the grant's PI.
_COMBINED_ROLE_SEPARATOR = '/'
# A directorship part of a combined role: "Program Director", "Director", "PD",
# "P.D.", whole-part. A qualified one ("Co-PD", "Program Co-Director") fails it.
_DIRECTORSHIP_ROLE_RE = re.compile(r"(?:program\s+)?director|p\.?\s*d\.?", re.IGNORECASE)
# The long form "principal investigator", hyphen or space between the words.
_PI_PHRASE = r"principal[\s-]*investigator"
_PI_PHRASE_RE = re.compile(_PI_PHRASE, re.IGNORECASE)
# A long-form PI phrase that makes the owner someone other than the grant's PI
# (#1455): a co-, sub-, subcontract-, site-, multiple-/multi- or M- prefix
# ("Co-Principal Investigator", "Yale Site Principal Investigator",
# "Multiple Principal Investigator"), or "... of subcontract" after it
# ("Subcontractor (Principal Investigator of subcontract)"). The lookbehind keeps
# a prefix from matching a word's tail ("Program Principal ..." is not "M-").
# Survey of the eo/ndm/eb farms' stage-4 pi_role/role values, 2026-10-05.
_QUALIFIED_PI_PHRASE_RE = re.compile(
    r"(?<![^\W\d_])(?:co|sub|subcontract|site|multiple|multi|m)[\s-]*" + _PI_PHRASE
    + r"|" + _PI_PHRASE + r"\s+of\s+(?:an?\s+|the\s+)?sub-?contract",
    re.IGNORECASE)
# Words that name a sponsor, an award, a programme or a role, never a person.
# A label capture holding one is the text before the owner's own "(PI)" or
# ", Principal Investigator" label: "Society. Research Scholar Award (PI)",
# "Acme Foundation, Principal Investigator" (#1571, SLYBST and DYLJXC). Matched
# case-folded against whole tokens with a trailing period removed. "Grant" is
# left out on purpose: it is a given name and a surname, and every corpus
# capture it would catch already carries another word here or a sentence break.
SPONSOR_OR_AWARD_WORDS = frozenset({
    'award', 'awards', 'fellowship', 'fellowships', 'scholar', 'scholars',
    'scholarship', 'foundation', 'society', 'association', 'institute',
    'institutes', 'initiative', 'supplement', 'program', 'programs', 'project',
    'projects', 'study', 'studies', 'hospital', 'university', 'center', 'centre',
    'college', 'health', 'pharmacy', 'fund', 'trust', 'council', 'extramural',
    'intramural', 'investigator', 'officer',
})
# Period-ended tokens longer than an initial that still belong inside a name:
# "Mrs. Ann Lee", "Prof. Bo Li", "Drs. Lee & Park". "Dr.", "Mr.", "St." and an
# initial are two letters or fewer and pass on length.
_NAME_TITLE_ABBREVIATIONS = frozenset({'mrs', 'drs', 'prof', 'rev', 'hon'})


def _is_sentence_break(token: str) -> bool:
    """True when `token` ends a sentence: "Society." but not "M.", "Dr." or "Ph.D."."""
    bare = token[:-1]
    return (token.endswith('.') and '.' not in bare and len(bare) > 2
            and bare.casefold() not in _NAME_TITLE_ABBREVIATIONS)


def _is_person_name_capture(capture: str) -> bool:
    """False when a label capture is sponsor, award or role text, not people.

    That is when a token is in SPONSOR_OR_AWARD_WORDS, or a token before the
    last ends a sentence ("Foundation. Junior Faculty Award"). The whole
    capture is tested, so a joined one ("Leukemia and Lymphoma Society.
    Postdoctoral Fellowship") fails when either side does.
    """
    tokens = capture.split()
    if any(t.rstrip('.').casefold() in SPONSOR_OR_AWARD_WORDS for t in tokens):
        return False
    return not any(_is_sentence_break(t) for t in tokens[:-1])


def _pi_name_from_label(raw_text: str) -> str:
    """The PI a grant's own text names, or '' when it names none.

    A capture that is sponsor or award text (`_is_person_name_capture`) is
    skipped and the search goes on, so the caller falls through to its next
    source when nothing else matches (#1571).
    """
    for pattern in PI_LABEL_PATTERNS:
        for match in pattern.finditer(raw_text or ''):
            capture = match.group(1).strip()
            if _is_person_name_capture(capture):
                return capture
    return ''


def _in_own_title(name: str, fields: GrantFields) -> bool:
    """True when `name` is a run of whole words of the grant's own title.

    A source line "<sponsor>, "<title> – Mouse Models", PI, Total $<n>"
    matches the "Name, PI" shape with the title's last two words, so the
    owner's own role label put title words in the PI cell (#1403, EQADVR 396).
    A PI's name is not part of the project's title, so a label capture the
    title already holds is the title, not a PI. Case-folded, whole words.
    A title that carries its own PI label ("Support Grant (PI: Lee)") keeps
    that name as a PI: the labelled spans are cut out of the title first, so
    only an unlabelled run of title words vetoes the capture.
    """
    title = fields.get('title') or fields.get('study_title') or ''
    if not name or not isinstance(title, str):
        return False
    for pattern in PI_LABEL_PATTERNS:
        title = pattern.sub(' ', title)
    words = r'(?<!\w)' + re.escape(name.casefold()) + r'(?!\w)'
    return re.search(words, title.casefold()) is not None


# A role a grant heading gives the owner on every grant under it: "Principal
# Investigator on Grants", "Grant History (Principal Investigator)", "Clinical
# Trials ... (Role PI)", "Contracts (Site Principal Investigator)", "Grants and
# Contracts as Co-Investigator", "B. Co-Investigator". Stage 4 reads each
# grant's own line, so the heading's role rendered nowhere: 163 grant tables on
# 12 of 207 labelled runs had both the PI and role cells empty under such a
# heading (XNWSZN 25 of 43, #1403). Bare "Investigator" is not taken: it is a
# grant type in "Investigator Initiated".
_HEADING_ROLE = (r"(?:site[\s-]+)?(?:(?:co|sub)[\s-]*)?princip(?:al|le)[\s-]+investigator"
                 r"|(?:site[\s-]+)?co[\s-]*investigator"
                 r"|(?:site[\s-]+)?(?:(?:co|sub)[\s-]*)?p\.?i\.?"
                 r"|mentor")
_ROLE_BOUNDED = r"(?<![\w-])(?:{})(?![\w-])"
# Where a heading states the role: leading it ("A. Principal Investigator of
# Grants: Past"), after "as" at its end, or alone in parentheses.
_HEADING_ROLE_RE = re.compile(
    r"^(?:[a-z0-9]{1,4}[.)]\s*)?(" + _ROLE_BOUNDED.format(_HEADING_ROLE)
    + r")(?=\s+(?:on|of|for|in)\b|\s*[:(]|\s*$)"
    r"|\bas\s+(?:an?\s+|the\s+)?(" + _ROLE_BOUNDED.format(_HEADING_ROLE) + r")\s*(?=[:(),]|$)"
    r"|\(\s*(?:role:?\s*)?(" + _ROLE_BOUNDED.format(_HEADING_ROLE) + r")\s*\)",
    re.IGNORECASE)
# Every role word a heading can name. A heading naming two ("as PI, Site PI,
# Co-PI, or Director", "As sponsor or primary mentor", "in role other than PI
# or Co-I") gives no one role.
_ANY_ROLE_RE = re.compile(_ROLE_BOUNDED.format(
    _HEADING_ROLE + r"|co-?i|investigator|sponsor|director|advisor|collaborator|consultant"),
    re.IGNORECASE)


def heading_role(hierarchy: list[str]) -> str:
    """The role the nearest role-naming heading gives the owner, or ''.

    '' when that heading names more than one role or states none where
    `_HEADING_ROLE_RE` looks. Spelled one way: "PRINCIPLE INVESTIGATOR" and
    "Co-investigator" render "Principal Investigator" and "Co-Investigator".
    """
    for heading in reversed(hierarchy):
        roles = _ANY_ROLE_RE.findall(heading)
        if not roles:
            continue
        match = _HEADING_ROLE_RE.search(heading.strip())
        if len(roles) != 1 or not match:
            return ''
        phrase = next(group for group in match.groups() if group)
        text = re.sub(r'\bp\W*i\b', 'pi', phrase.lower().replace('principle', 'principal'))
        words = re.split(r'[\s.-]+', text.strip(' .'))
        return ''.join(('PI' if w == 'pi' else w.capitalize()) + ('-' if w in ('co', 'sub') else ' ')
                       for w in words).strip()
    return ''


def resolve_role_and_pi(fields: GrantFields, raw_text: str, role: str | None, owner_name: str,
                        entry: dict | None) -> tuple[str | None, str | None]:
    """The grant's role and PI. With no role, the heading's (`heading_role`),
    unless it makes the owner the PI of a grant that names someone else."""
    pi_name = resolve_pi_name(fields, raw_text, role, owner_name)
    stated = '' if role or not entry else heading_role(entry.get('hierarchy') or [])
    if stated and (not pi_name or _is_cv_owner(pi_name, owner_name)
                   or not _role_names_owner_as_pi(stated)):
        return stated, resolve_pi_name(fields, raw_text, stated, owner_name)
    return role, pi_name


def resolve_pi_name(
    fields: GrantFields, raw_text: str, role: str | None, owner_name: str
) -> str | None:
    """Resolve the principal investigator for one grant.

    Extracted field first, then a PI the source text names (`PI_LABEL_PATTERNS`),
    then the trailing cell of a pipe-delimited source row, then the CV owner when the
    role says they are the PI. Text in, text out: no docx, so the parser's
    heuristics are testable on their own (review thread 3932312407 item 5).

    `co_investigators` is deliberately not a source. It lists the people who
    worked on the grant alongside the PI, and on a CV that is usually the CV
    owner: reading it here rendered the owner as "Name of Principal
    Investigator" on a grant whose own text said "PI: <someone else>" (#982).
    The label parse is what fills that cell instead, and it runs before the
    owner auto-fill so a named PI is never overwritten by the owner.

    Returns None, not '', when the record carries `pi_name` or
    `principal_investigator` as a JSON null and nothing else resolves -- the
    `or` chain hands the null straight back. The caller renders a falsy PI as an
    empty cell either way.

    `role` is `str | None` for the same reason, on the way in. The caller reads
    it as `fields.get('pi_role') or fields.get('role', '')`
    (`_create_grant_table`), and `GrantFields` types both keys `str | None`, so
    the chain yields None -- not '' -- on a record that carries `role` present
    and JSON-null while `pi_role` is falsy. Annotating it `str` made the
    `role.lower()` below an AttributeError on exactly that record, reachable
    only when nothing else resolved a PI and an owner name was present. Hence
    the `role and` guard: a falsy role never matched the auto-fill anyway, so
    it changes no record that renders today. The 66-CV corpus never fires it --
    over its 335 M2A/M2B/M2C records `role` is absent 324 times and a str 11
    times, never null -- but `pi_role` is null on 81 of them, which is what
    puts the read on the `role` branch at all.
    """
    pi_name = fields.get('pi_name') or fields.get('principal_investigator', '')

    if not pi_name:
        pi_name = _pi_name_from_label(raw_text)
        if _in_own_title(pi_name, fields):
            pi_name = ''
        if pi_name and _is_cv_owner(pi_name, owner_name):
            pi_name = owner_name

    # Parse PI name from raw text if not in extracted fields
    # Common format: "Agency | Amount | Dates | PI Name"
    if not pi_name and raw_text and '|' in raw_text:
        parts = [p.strip() for p in raw_text.split('|')]
        # Skip if all parts are identical (repeated content from merged cells)
        unique_parts = set(p.lower() for p in parts if p)
        if len(parts) >= 4 and len(unique_parts) > 1:
            # The last part is often the PI name
            potential_name = parts[-1].strip()
            # Check if it looks like a name:
            # - Not just digits/dates
            # - Matches the whitespace-separated name pattern below
            # - Short enough to be a name (< 50 chars)
            # - Doesn't contain project/grant keywords
            project_keywords = ['project', 'study', 'grant', 'research', 'program', 'trial',
                                'investigation', 'promotion', 'implementation', 'development']
            if (potential_name and
                len(potential_name) < 50 and
                not re.match(r'^[\d\-/]+$', potential_name) and
                not any(kw in potential_name.lower() for kw in project_keywords)):
                # "First Last" or "First M. Last" -- whitespace-separated only.
                # "Last, First" is NOT supported: the comma form never matches
                # this pattern, so "Smith, Jane" in the trailing cell is left
                # alone rather than half-parsed (review thread 3932312407 item
                # 4). Teaching the pattern the comma form would change rendered
                # PI names across the corpus, so it is a measured change, not a
                # comment fix.
                # The trailing cell is often the owner's own role, not a name:
                # "<years> | <sponsor> | <title> | <amount> | Principal
                # Investigator" fits the two-capitalised-words shape, so the
                # role rendered as the PI's name (#1687). The label veto
                # (`_is_person_name_capture`, SPONSOR_OR_AWARD_WORDS) refuses
                # a role or sponsor cell, which falls through to the owner
                # auto-fill below.
                if (re.match(r'^[A-Z][a-z]+(?:\s+[A-Z]\.?)?\s+[A-Z][a-z]+$', potential_name)
                        and _is_person_name_capture(potential_name)):
                    pi_name = potential_name

    # Auto-fill PI name when role indicates Principal Investigator and no PI name specified
    if not pi_name and owner_name and role and _role_names_owner_as_pi(role):
        pi_name = owner_name
    return pi_name


def _role_names_owner_as_pi(role: str) -> bool:
    """True when the owner's role says they are the grant's PI.

    A role containing "principal" and "investigator", unless every
    "principal investigator" phrase in it is a co-/site-/sub-/multiple-PI form
    (`_QUALIFIED_PI_PHRASE_RE`, #1455): "Co-Principal Investigator" made the
    owner the grant's PI. One unqualified phrase is enough ("Co-Principal
    Investigator 2005-2010; Principal Investigator 2010-2011"). Or a bare PI
    label (`OWNER_IS_PI_ROLE_RE`), whole or paired by slash with directorship
    parts only ("PI/Program Director", "PD/PI"; QNERVB, #2157 item 29).
    """
    lowered = role.lower()
    if 'principal' in lowered and 'investigator' in lowered:
        if not _PI_PHRASE_RE.search(role):
            return True
        return _PI_PHRASE_RE.search(_QUALIFIED_PI_PHRASE_RE.sub(' ', role)) is not None
    parts = [part.strip() for part in role.split(_COMBINED_ROLE_SEPARATOR)]
    pi_parts = [part for part in parts if OWNER_IS_PI_ROLE_RE.fullmatch(part)]
    return bool(pi_parts) and all(
        part in pi_parts or _DIRECTORSHIP_ROLE_RE.fullmatch(part) for part in parts)


# The WCM template's own M2A placeholder table has row-0 cell-0 "Award
# Source: (funding agency ...)*"; a freshly built grant table
# (`_create_grant_table`, below) labels its own row 0 "Award Source:" with no
# trailing text. Both start with this prefix. N2's placeholder table (a
# different section entirely) reads "Award Source (funding agency, type of
# grant):" -- no colon immediately after "Source" -- and must NOT match
# (#836).
_FUNDING_PLACEHOLDER_LABEL_PREFIX = 'award source:'


def _looks_like_funding_placeholder(table: Table) -> bool:
    """True when `table`'s header row looks like M2's own placeholder or a
    grant table this section built (#836, same pattern as
    `leadership._looks_like_leadership_table`).

    Only `Current Research Funding` has a placeholder table of its own in the
    WCM template; `Past (Completed) Funding` and `Pending Funding` do not, so
    `_find_table_after_paragraph`'s unbounded forward scan used to hand those
    two steps whatever table came next in the document -- N2's placeholder,
    then a mentee placeholder -- and both got deleted on every render. This
    guard is what stops the removal from firing on a table that is not M2's.
    """
    if not table.rows:
        return False
    header_cells = table.rows[0].cells
    if not header_cells:
        return False
    return header_cells[0].text.strip().lower().startswith(_FUNDING_PLACEHOLDER_LABEL_PREFIX)


# The costs row of the WCM grant block. The template's own label is "Annual
# direct costs:"; a total award amount gets its own label instead, because a
# total under "Annual" states a false fact (#982).
ANNUAL_COSTS_LABEL = 'Annual direct costs:'
NON_FINANCIAL_SUPPORT_LABEL = 'Non-financial support:'
PERCENT_EFFORT_LABEL = 'Your percent (%) effort:'
# The rows WCM does not ask for under Past (Completed) Funding: the template
# asks only for "source-type, project title, dates, your role" there, and the
# reviewer of run XAXVYB highlighted exactly these two rows in a past grant's
# table (#1944). Current and pending tables keep them.
PAST_FUNDING_OMITTED_LABELS = frozenset({NON_FINANCIAL_SUPPORT_LABEL, PERCENT_EFFORT_LABEL})
# The rows the doctor's role_consistency lint reads back off a rendered grant
# table (#1403): the PI cell, the owner's role, and the title it names the
# grant by. grant_facts (#1588) reads the grant number off the Award Source
# row, the amounts off the costs rows and the years off the duration row.
AWARD_SOURCE_LABEL = 'Award Source:'
DURATION_LABEL = 'Duration of support:'
PROJECT_TITLE_LABEL = 'Project title:'
PI_NAME_LABEL = 'Name of Principal Investigator:'
YOUR_ROLE_LABEL = 'Your role:'
TOTAL_AWARD_LABEL = 'Total award:'
STATUS_LABEL = 'Status:'
NOTES_LABEL = 'Notes:'
CO_INVESTIGATORS_LABEL = 'Co-Investigators:'
# A pending grant's amount is a request, not an award, so it gets its own label
# rather than "Total award:" (#1299, the #982 rule).
TOTAL_REQUESTED_LABEL = 'Total requested:'
SUBMISSION_DATE_LABEL = 'Submitted:'
# The owner's part of the award (`share_total`), beside the total and never
# under "Annual direct costs:", which is a different quantity (#817).
SHARE_LABEL = 'Your share of award:'
# A study's protocol or IRB approval number, kept out of Award Source (#1694).
PROTOCOL_NUMBER_LABEL = 'Protocol/IRB number:'
# Goals text renders only past this many characters. A note no longer than
# this is never read as a copy of the goals: "Pending" inside "pending IRB
# approval" is a status remark, not the goal sentence (#1678).
_SUBSTANTIVE_TEXT_MIN_CHARS = 10
# The sidecar check name for a funding record that names only a protocol
# number. Its message carries `PROTOCOL_NUMBER_MESSAGE`, which the doctor's
# precision table (`doctor/precision.py` `_STAGE6_SHAPES`) matches on.
PROTOCOL_NUMBER_CHECK = 'grant_protocol_number_only'
PROTOCOL_NUMBER_MESSAGE = 'names a protocol or IRB number and no funder'
# The buckets the protocol-number backstop guards: current and completed
# funding, where the record is read as an award (#1694). A pending (M2C)
# record is an application, and the issue names no case there.
PROTOCOL_NUMBER_CODES = frozenset({'M2A', 'M2B'})
# A protocol or IRB approval number: an optional label -- "IRB", an
# institution's own board name ending in "IRB", or "Protocol", then an
# optional "study"/"no."/"number" and "#" or ":" -- before digits joined by
# - / or . and nothing else. No letter survives in the number itself, so a
# grant mechanism (R01, K23, U54), an agency's own letters or an NCT ID never
# match (#1694).
PROTOCOL_NUMBER_RE = re.compile(
    r'(?:(?:[a-z]*irb|protocol)\b(?:\s*(?:study|no\.?|number))?\s*[#:]?\s*)?'
    r'\d+(?:[-/.]\d+)*',
    re.IGNORECASE,
)
# A sponsor's lettered protocol ID: two or more all-letter segments, then
# all-digit ones, joined by hyphens ("ABC-DEF-06-02", the "GS-US-528-9023"
# shape). A funder's grant number mixes letters and digits in one segment
# (R01, K23, W81XWH) or opens with one letter segment (an NSF "DMS-1234567"),
# so it never matches (#2068, LPPQAJ 129).
LETTERED_PROTOCOL_ID_RE = re.compile(r'[a-z]{2,}(?:-[a-z]{2,})+(?:-\d+)+', re.IGNORECASE)


def is_unfunded_protocol_number(grant_number: str, agency: str, code: str) -> bool:
    """True when a current or completed funding record's only identifier is a
    protocol or IRB number and it names no funder (#1694).

    Stage 4 maps a study's protocol number to `grant_number` (the #291 trial
    mapping), and Award Source carries `grant_number`. With no agency or
    sponsor beside it, that put a local IRB approval number in the cell a
    reader takes for the funder. A record with a funder keeps its number in
    Award Source, as a sponsored trial's protocol number should.
    """
    return (code in PROTOCOL_NUMBER_CODES and not agency
            and any(pattern.fullmatch(grant_number) is not None
                    for pattern in (PROTOCOL_NUMBER_RE, LETTERED_PROTOCOL_ID_RE)))


def protocol_number_warning(code: str, entry: dict | None) -> dict[str, Any]:
    """The sidecar record for a funding record whose only identifier is a
    protocol number, so the doctor sees a study that may not be funding at
    all (#1694). The element index only, never the entry's text."""
    element_idx = entry.get('element_idx_start', '?') if entry else '?'
    return {
        'check': PROTOCOL_NUMBER_CHECK,
        'code': code,
        'section': 'research_support',
        'message': (f"{code}: entry at element {element_idx} {PROTOCOL_NUMBER_MESSAGE}; "
                    "the number renders under its own label, not as the Award Source"),
        'evidence': [f"element_idx_start={element_idx}"],
        'severity': 'WARN',
    }


def award_source_text(agency: str, title: str, grant_number: str) -> str:
    """The Award Source value: the agency, with the grant number appended.

    The WCM template has no grant-number row -- its block is exactly eight rows
    plus optional goals -- but the Award Source label itself reads "(funding
    agency ...; type of grant)", so the identifier belongs there. Without this,
    stage 4 extracts grant_number and no renderer ever consumes it: 528 of 537
    corpus values reached no render (#478/#479). A number the agency or title
    already holds is not repeated.
    """
    if grant_number and grant_number.casefold() not in f"{agency} {title}".casefold():
        return f"{agency} ({grant_number})" if agency else grant_number
    return agency


# #2062 (OXCCQM 79): the owner's award can be one part of a larger award -- a
# subcontract, a center's pilot grant, a program project's numbered project.
# Award Source then carries the larger award's number, and when no cell says
# which part, the table reads as the owner's own award of that number. The
# source line's own words for the part are added to Award Source
# (`with_award_part`).
#
# A word naming such a part: sub-award / subcontract / sub-project / sub-grant;
# "pilot" before an award noun ("Pilot study grant", "Pilot Award"; not "pilot
# study", "pilot trial", "pilot-test"); "Developmental Project (Award)"; a
# program project's "Project 4:" (capital P, one or two digits or a roman
# numeral, then a colon).
AWARD_PART_KEYWORD_RE = re.compile(
    r'(?<![\w-])(?:sub-?\s?(?:awards?|contracts?|projects?|grants?)'
    r'|pilot(?=(?:\s+(?:study|research|and\s+feasibility|&\s+feasibility))?\s+(?:grants?|awards?|projects?|programs?'
    r'|funds?|funding)\b)'
    r'|developmental\s+project(?:\s+awards?)?'
    r'|(?-i:Project)\s+(?:\d{1,2}|(?-i:[IVX]{1,4}))(?=\s*:))(?![\w-])', re.IGNORECASE)
# Any word of that family in a rendered cell: the table already names the part.
AWARD_PART_WORD_RE = re.compile(r'(?<![\w-])(pilot|sub-?\s?(?:award|contract|project|grant)s?|developmental\s+project'
                                r'|project\s+(?:\d{1,2}|[ivx]{1,4}))(?![\w-])', re.IGNORECASE)
# Clause boundaries on a grant line: a cell (tab, newline, " | "), a comma that
# is not a thousands separator, ; : ( ) [ ], a quote, or a sentence end (a
# period after two lowercase letters).
AWARD_PART_CLAUSE_BOUNDARY_RE = re.compile(
    r'\t|\n|\s\|\s|(?<!\d),|,(?!\d{3})|[;:()\[\]"“”]|(?<=[a-z]{2})\.(?=\s|$)')
# What a clause's two edges may lose: dates, date ranges, "present", bullets
# and dashes; and at the end, lowercase function words.
_AWARD_PART_EDGE = r'(?:\s|[-–—*•∙.]|\d{1,2}/(?:\d{1,2}/)?\d{2,4}|(?:19|20)\d{2}|present\b)+'
AWARD_PART_LEADING_EDGE_RE = re.compile('^' + _AWARD_PART_EDGE, re.IGNORECASE)
AWARD_PART_TRAILING_EDGE_RE = re.compile(_AWARD_PART_EDGE + '$', re.IGNORECASE)
AWARD_PART_TRAILING_WORDS_RE = re.compile(
    r'(?:\s+(?:for|the|of|from|by|to|and|a|an|in|at|with|funded|supported))+$')
# A clause holding an amount, a label word or a role word labels a figure, an
# identifier or the owner's role ("Total costs of subcontract", "Sub-Project
# ID", "Subcontract PI"), not the award's part.
AWARD_PART_AMOUNT_RE = re.compile(r'\$|\b\d{1,3}(?:,\d{3})+\b')
AWARD_PART_LABEL_WORD_RE = re.compile(
    r'(?<![\w-])(?:total|costs?|amount|direct|indirect|budget|salary|effort|period|id|number|no)(?![\w-])',
    re.IGNORECASE)
AWARD_PART_ROLE_WORD_RE = re.compile(
    r'(?<![\w-])(?:p\.?\s?i\.?s?|principal\s+investigators?|co-?\s?i|co-?investigators?|investigators?'
    r'|director|leader|role)(?![\w-])', re.IGNORECASE)
AWARD_PART_CLAUSE_DISQUALIFIERS = (AWARD_PART_AMOUNT_RE, AWARD_PART_LABEL_WORD_RE, AWARD_PART_ROLE_WORD_RE)
# A longer clause is prose about the award, not the name of its part.
AWARD_PART_MAX_WORDS = 14
# Joins the source's phrase to the Award Source value.
AWARD_PART_SEPARATOR = '; '
# Two spellings of one word compare equal: "Sub-Award" and "subaward".
_AWARD_PART_FOLD_RE = re.compile(r'[\s-]+')


def _folded(text: str) -> str:
    """`text` case-folded, with its spaces and hyphens removed."""
    return _AWARD_PART_FOLD_RE.sub('', text.casefold())


def _award_part_rendered(text: str, cells: list[str]) -> bool:
    """True when a rendered cell already holds an award-part word of the
    source (`AWARD_PART_WORD_RE`): "PI of Pilot Project" as the role, a
    "Subcontract" note."""
    rendered = _folded(' '.join(cells))
    return any(_folded(match.group(1)).rstrip('s') in rendered
               for match in AWARD_PART_WORD_RE.finditer(text))


def _clause_span(text: str, start: int, end: int) -> tuple[int, int]:
    """The bounds of the clause holding `text[start:end]`."""
    left = max((m.end() for m in AWARD_PART_CLAUSE_BOUNDARY_RE.finditer(text, 0, start)), default=0)
    boundary = AWARD_PART_CLAUSE_BOUNDARY_RE.search(text, end)
    return left, boundary.start() if boundary else len(text)


def _follows_bare_role_label(text: str, left: int) -> bool:
    """True when the clause right before `left` is a bare role label joined
    by "," or ":" ("Director, Pilot Program"). It never reaches into another
    cell: every cell boundary is a clause boundary too."""
    if not text[:left].endswith((',', ':')):
        return False
    previous_left = max((m.end() for m in AWARD_PART_CLAUSE_BOUNDARY_RE.finditer(text, 0, left - 1)), default=0)
    previous = text[previous_left:left - 1].strip(' •*-–')
    return AWARD_PART_ROLE_WORD_RE.fullmatch(previous) is not None


def _edge_cut(segment: str, grant_number: str) -> tuple[int, int]:
    """How much one trim step cuts off the start and the end of `segment`:
    the grant number, else a leading edge, else a trailing edge, else trailing
    function words. (0, 0) when nothing is left to cut."""
    if segment.startswith(grant_number):
        return len(grant_number), 0
    if segment.endswith(grant_number):
        return 0, len(grant_number)
    lead = AWARD_PART_LEADING_EDGE_RE.match(segment)
    if lead:
        return lead.end(), 0
    for trailing_re in (AWARD_PART_TRAILING_EDGE_RE, AWARD_PART_TRAILING_WORDS_RE):
        tail = trailing_re.search(segment)
        if tail:
            return 0, len(segment) - tail.start()
    return 0, 0


def _trim_clause(text: str, left: int, right: int, grant_number: str) -> tuple[int, int]:
    """`[left, right)` narrowed at its two edges only, so the phrase stays one
    contiguous run of the source."""
    while left < right:
        cut_left, cut_right = _edge_cut(text[left:right], grant_number)
        if not (cut_left or cut_right):
            break
        left, right = left + cut_left, right - cut_right
    return left, right


def _clause_phrase(text: str, keyword: re.Match[str], grant_number: str) -> str | None:
    """The trimmed clause around `keyword`, or None when that clause labels an
    amount or a role, follows a bare role label, runs past
    `AWARD_PART_MAX_WORDS` or still holds the grant number."""
    left, right = _clause_span(text, keyword.start(), keyword.end())
    clause = text[left:right]
    if any(rx.search(clause) for rx in AWARD_PART_CLAUSE_DISQUALIFIERS) or _follows_bare_role_label(text, left):
        return None
    left, right = _trim_clause(text, left, right, grant_number)
    phrase = text[left:right]
    if len(phrase.split()) > AWARD_PART_MAX_WORDS or grant_number in phrase:
        return None
    return phrase


def award_part_phrase(text: str | None, grant_number: str, cells: list[str]) -> str | None:
    """The source's own phrase naming the owner's award as a part of a larger
    one, or None: the first award-part clause (`AWARD_PART_KEYWORD_RE`) that
    `_clause_phrase` keeps, unless a rendered cell already names the part.
    `grant_number` is the number Award Source holds, never empty."""
    text = text or ''
    if _award_part_rendered(text, cells):
        return None
    phrases = (_clause_phrase(text, keyword, grant_number) for keyword in AWARD_PART_KEYWORD_RE.finditer(text))
    return next((phrase for phrase in phrases if phrase is not None), None)


def with_award_part(rows: list[tuple[str, object]], raw_text: str | None,
                    grant_number: str) -> list[tuple[str, object]]:
    """The rendered rows, with the source's award-part phrase added to Award
    Source (`award_part_phrase`, #2062) when Award Source holds the grant
    number. Every other row, "Your role" included, is returned unchanged.

    `rows` are the rows that render, after `PAST_FUNDING_OMITTED_LABELS` has
    dropped any, so a word only an omitted row holds is in no cell."""
    cells = [str(value) if value else '' for _, value in rows]
    award_source = next((cell for (label, _), cell in zip(rows, cells, strict=True)
                         if label == AWARD_SOURCE_LABEL), '')
    if not grant_number or grant_number.casefold() not in award_source.casefold():
        return rows
    phrase = award_part_phrase(raw_text, grant_number, cells)
    if phrase is None:
        return rows
    return [(label, f'{value}{AWARD_PART_SEPARATOR}{phrase}' if label == AWARD_SOURCE_LABEL else value)
            for label, value in rows]


def protocol_number_rows(grant_number: str, title: str) -> list[tuple[str, str]]:
    """The protocol number's own row, unless the title already holds it --
    the same-fact-via-two-paths guard Award Source applies (#829)."""
    if grant_number.casefold() in title.casefold():
        return []
    return [(PROTOCOL_NUMBER_LABEL, grant_number)]



# #1701 (EYTHNB 249): stage 3b coded a dated study line under a committee and
# service heading M2B, stage 4 moved the study's own label into `agency`, and a
# Past (Completed) Funding table showed it as the Award Source. Stage 3b had
# flagged the heading as expecting other codes, none of them research, and the
# record names nothing only a funding record names. Such a record is listed in
# the Appendix instead. A pending (M2C) record is an application, which names no
# award by nature, so it is not guarded here.
NO_FUNDING_SIGNAL_CODES = frozenset({'M2A', 'M2B'})
# The research family: a heading stage 3b expects any M code under may well
# hold funding, so a mismatch flag there says nothing about this record.
RESEARCH_FAMILY_PREFIX = 'M'
# The stage-4 fields that only a funding record fills: an identifier, an
# amount, the owner's role on the award, or effort on it. `agency` is not one:
# stage 4 fills it with whatever label the line has when the schema asks for a
# funder, which is how the study's label got there.
FUNDING_SIGNAL_FIELDS = (
    'grant_number', 'nct_number', 'total_funding', 'annual_direct_costs',
    'annual_funding', 'pi_role', 'role', 'percent_effort',
)
# A word naming funding, in the heading or the record's own text. A career
# development award or a foundation grant filed under an awards heading is
# funding, with a flag on it and no number or amount (EBYSBC, YUYVIG and
# NECRGC farms: 18 such records on 12 CVs), so either one keeps the table.
FUNDING_WORD_RE = re.compile(
    r'\b(?:grants?|fund(?:s|ed|ing)?|support(?:ed)?|research|awards?|awarded'
    r'|contracts?|fellowships?|sponsor(?:s|ed)?|foundation|scholars?)\b',
    re.IGNORECASE)
NO_FUNDING_SIGNAL_CHECK = 'grant_no_funding_signal'
NO_FUNDING_SIGNAL_MESSAGE = (
    'names no funding word, grant number, amount, role or effort under a heading flagged '
    'as not research')
# #1439: an application the source says was not funded is not pending. The
# vocabulary is `grant_says_not_funded`'s, shared with the status rebucket.
NOT_FUNDED_CODES = frozenset({PENDING_GRANT_CODE})
NOT_FUNDED_CHECK = 'grant_not_funded_application'
NOT_FUNDED_MESSAGE = 'is an application the source marks not funded'
UNFUNDED_GRANT_MESSAGES = {
    NO_FUNDING_SIGNAL_CHECK: NO_FUNDING_SIGNAL_MESSAGE,
    NOT_FUNDED_CHECK: NOT_FUNDED_MESSAGE,
}


# Set on a diverted record's Appendix copy to its check, which
# `appendix.build_appendix_diversion_warnings` reads back (#1805).
GRANT_DIVERSION_MARKER_KEY = 'grant_diversion_check'


class DivertedGrant(NamedTuple):
    """A grant record kept out of the funding tables, and why."""
    code: str
    check: str
    entry: dict


def _has_value(value: object) -> bool:
    return value is not None and bool(str(value).strip())


def lacks_funding_signal(entry: dict) -> bool:
    """True for a record under a heading stage 3b flagged as expecting only
    non-research codes, whose heading and text name no funding word
    (`FUNDING_WORD_RE`) and which fills none of `FUNDING_SIGNAL_FIELDS` (#1701)."""
    if not entry.get('hierarchy_mismatch_flag'):
        return False
    detail = entry.get('hierarchy_mismatch_detail') or {}
    expected = [str(code) for code in detail.get('expected_codes') or []]
    if not expected or any(code.startswith(RESEARCH_FAMILY_PREFIX) for code in expected):
        return False
    words = ' '.join([*(str(level) for level in entry.get('hierarchy') or []),
                      str(entry.get('text') or '')])
    if FUNDING_WORD_RE.search(words):
        return False
    fields = cast(GrantFields, entry.get('extracted_fields') or {})
    return not any(_has_value(fields.get(key)) for key in FUNDING_SIGNAL_FIELDS)


def says_not_funded(entry: dict) -> bool:
    """True when the record's status or notes, its heading, or its own text
    outside the title says the application was not funded (#1439). The title
    is left out: a project can be about a declined or rejected thing. A
    heading that also names pending work does not count."""
    fields = cast(GrantFields, entry.get('extracted_fields') or {})
    text = str(entry.get('text') or '')
    title = _grant_title(fields)
    if title:
        text = re.sub(re.escape(title), ' ', text, flags=re.IGNORECASE)
    # Level by level: a parent "Submitted grant proposals" over a "Submitted -
    # But Not Funded" leaf does not make the leaf mixed.
    return any(grant_heading_says_not_funded(str(level))
               for level in entry.get('hierarchy') or []) or any(
        grant_says_not_funded(value)
        for value in (str(fields.get('status') or ''), str(fields.get('notes') or ''), text))


def divert_unfunded_grants(
    m2a_entries: list[dict], m2b_entries: list[dict], m2c_entries: list[dict]
) -> tuple[list[dict], list[dict], list[dict], list[DivertedGrant]]:
    """Take out of the three buckets the records that are not funding to show:
    a current or completed one with no funding signal (`lacks_funding_signal`,
    #1701) and a pending one the source says was not funded
    (`says_not_funded`, #1439). Returns the buckets in M2A/M2B/M2C order and
    the records taken out, for the Appendix; the inputs are left as they were."""
    diverted: list[DivertedGrant] = []
    buckets: list[list[dict]] = []
    for code, entries in (('M2A', m2a_entries), ('M2B', m2b_entries), ('M2C', m2c_entries)):
        kept = []
        for entry in entries:
            if code in NO_FUNDING_SIGNAL_CODES and lacks_funding_signal(entry):
                diverted.append(DivertedGrant(code, NO_FUNDING_SIGNAL_CHECK, entry))
            elif code in NOT_FUNDED_CODES and says_not_funded(entry):
                diverted.append(DivertedGrant(code, NOT_FUNDED_CHECK, entry))
            else:
                kept.append(entry)
        buckets.append(kept)
    return buckets[0], buckets[1], buckets[2], diverted


def unfunded_grant_warning(diverted: DivertedGrant) -> dict[str, Any]:
    """The WARN sidecar record for a grant record listed in the Appendix
    rather than a funding table. The element index only, never entry text."""
    element_idx = diverted.entry.get('element_idx_start', '?')
    return {
        'check': diverted.check,
        'code': diverted.code,
        'section': 'research_support',
        'message': (f"{diverted.code}: entry at element {element_idx} "
                    f"{UNFUNDED_GRANT_MESSAGES[diverted.check]}; listed in the Appendix, "
                    "not as a funding table"),
        'evidence': [f"element_idx_start={element_idx}"],
        'severity': 'WARN',
    }


# #1577 (YUYVIG UVZNIC-02; NECRGC): an award under an honors heading that stage
# 3b coded as a grant, and stage 4 extracted as one, rendered as a funding
# table with a one-year "duration" and no project title, PI, role or amount.
# Stage 3b's H pin catches the unsure answers; a confident one, or a heading
# stage 3a did not pin to H, reaches stage 6. A record coded M2A/M2B/M2C opens
# no funding table when all of these hold:
# - its leaf heading names honors and no funding (`heading_names_honors`, the
#   doctor's honor_as_funding heading test);
# - its line carries no grant marker and no PI role at its head
#   (`GRANT_MARKER`, `PI_ROLE_LEAD`: the #1618 pin's and the doctor's tests),
#   so a K08 whose number only the line names stays funding;
# - stage 4 did not fail on it (a failed batch writes empty fields, which say
#   nothing about the record);
# - its fields fill nothing but a funder, dates, a status or notes
#   (`_HONOR_LISTING_KEYS`): no title, PI, number, amount, role or effort, and
#   no key this section does not read;
# - its dates name at most one year, and an end, if it has one, is a year.
# Stage 6 then groups it under H, where Honors prints its line, funder and
# year, and leaves one INFO render-warnings record. A record that fails any of
# these is the author's grant listed with the honors and stays funding (NECRGC
# UAURFU 71/72/75, RBPXCD 129/131, AOJEQD 59, SPIHVQ 762: a K-series or NRSA
# award with its title and years). This narrows #1701's reading above, that a
# career award filed under an awards heading with no number or amount is
# funding, to one that also names no title and no second year.
HONOR_LISTED_AS_FUNDING_CODES = frozenset(code for code, _header in RESEARCH_SUPPORT_SECTIONS)
HONOR_LISTED_AS_FUNDING_CHECK = 'honor_listed_as_funding_reroute'
# The stage-4 keys an award listed as a grant may fill: who gave it, when, and
# what else its line says.
_HONOR_LISTING_KEYS = frozenset({
    'agency', 'funding_source', 'sponsor', 'granting_body', 'start_date', 'end_date', 'date',
    'submission_date', 'status', 'notes', 'description', 'text'})
_DATE_KEYS = ('start_date', 'end_date', 'date', 'submission_date')
_SPAN_YEAR_RE = re.compile(r'(?<!\d)(?:19|20)\d{2}(?!\d)')
# One year or none: a span of two or more years is a period of support.
_MAX_HONOR_SPAN_YEARS = 1


def _names_one_year_at_most(fields: GrantFields) -> bool:
    """Whether the record's dates name at most one distinct year, and its end,
    if it has one, is a year ("present", "to date" and "now" are open ends)."""
    end = str(fields.get('end_date') or '').strip()
    if end and not _SPAN_YEAR_RE.search(end):
        return False
    years = {year for key in _DATE_KEYS for year in _SPAN_YEAR_RE.findall(str(fields.get(key) or ''))}
    return len(years) <= _MAX_HONOR_SPAN_YEARS


def is_honor_listed_as_funding(entry: dict, code: str) -> bool:
    """True for a record grouped under `code` that is an award listed under
    honors, not a grant to table (see the comment above, #1577)."""
    if code not in HONOR_LISTED_AS_FUNDING_CODES:
        return False
    hierarchy = entry.get('hierarchy') or []
    leaf = hierarchy if isinstance(hierarchy, str) else str(hierarchy[-1]) if hierarchy else ''
    if not heading_names_honors(leaf):
        return False
    text = str(entry.get('text') or '')
    if GRANT_MARKER.search(text) or PI_ROLE_LEAD.match(text):
        return False
    if entry.get('extraction_success') is False:
        return False
    fields = cast(GrantFields, entry.get('extracted_fields') or {})
    if any(_has_value(value) for key, value in fields.items() if key not in _HONOR_LISTING_KEYS):
        return False
    return _names_one_year_at_most(fields)


def honor_listed_as_funding_warnings(moved: list[object]) -> list[dict[str, Any]]:
    """One INFO render-warnings record naming every record grouped under H
    by the #1577 guard, by element_idx_start only (never CV text); none
    when nothing moved."""
    if not moved:
        return []
    return [{
        'check': HONOR_LISTED_AS_FUNDING_CHECK,
        'code': 'M2',
        'section': 'research_support',
        'message': (f"grant record under an honors heading with no title, PI, funding detail or "
                    f"multi-year span moved to Honors: {len(moved)} "
                    f"entr{'y' if len(moved) == 1 else 'ies'}"),
        'evidence': [f"element_idx_start {idx}" for idx in moved],
        'severity': 'INFO',
    }]


# A co_investigators value can name only the grant's other principal
# investigators (#2004): "Osterby & Quill (MPI)", "MPI Dr. Bram Osterby",
# "Ada Varnell (PI), Bram Osterby (MPI)". Those people are PIs, so the value
# belongs in the PI row, not under Co-Investigators.
_MPI_WORD = r"(?:M-?PIs?|multiple[\s-]+PIs?|multi-?PIs?|multiple[\s-]+principal[\s-]+investigators?)"
MPI_TAG_RE = re.compile(r"(?<![\w-])" + _MPI_WORD + r"(?![\w-])", re.IGNORECASE)
# One tag over the whole value: "A; B; C (MPIs)".
_MPI_GROUP_TAG_RE = re.compile(r"^[^()]+?\s*\(\s*" + _MPI_WORD + r"\s*\)\s*\.?$", re.IGNORECASE)
# One name after the tag: "MPI Dr. A", "MPI: A".
_MPI_PREFIXED_NAME_RE = re.compile(r"^" + _MPI_WORD + r"\s*:?\s+[^,;()&]+$", re.IGNORECASE)
# One part of a list tagged PI or MPI: "A (PI)", "B (MPI)".
_PI_TAGGED_PART_RE = re.compile(r"^[^()]+\(\s*(?:" + _MPI_WORD + r"|(?:contact\s+)?PI)\s*\)$", re.IGNORECASE)
_CO_INVESTIGATOR_PART_SEPARATOR_RE = re.compile(r"[;,]")
# A role besides (multiple) PI: a value naming one names someone who is not a PI.
_NON_PI_ROLE_RE = re.compile(
    r"(?<![\w-])(?:co-?i|co-?investigators?|investigator|collaborators?|consultants?|mentors?|"
    r"sub-?(?:pi|investigator)|site\s+pi|co-?pis?|key\s+personnel)(?![\w-])", re.IGNORECASE)


def names_only_multiple_pis(value: str) -> bool:
    """True when a co_investigators value names only people tagged as the
    grant's (multiple) PIs: one MPI tag over the whole value ("A & B (MPI)"),
    one name after the tag ("MPI Dr. A"), or a list whose every part is
    tagged PI or MPI ("A (PI), B (MPI)"). A value with any other role word,
    or any untagged name in a list, names a co-investigator (#2004)."""
    if not MPI_TAG_RE.search(value) or _NON_PI_ROLE_RE.search(MPI_TAG_RE.sub(' ', value)):
        return False
    if _MPI_GROUP_TAG_RE.match(value) or _MPI_PREFIXED_NAME_RE.match(value):
        return True
    parts = [p.strip() for p in _CO_INVESTIGATOR_PART_SEPARATOR_RE.split(value) if p.strip()]
    return len(parts) > 1 and all(_PI_TAGGED_PART_RE.match(p) for p in parts)


def principal_investigator_cell(pi_name: str | None, co_investigators: object) -> str | None:
    """The Name of Principal Investigator cell: the resolved PI, joined by a
    co_investigators value that names only the grant's other PIs
    (`names_only_multiple_pis`, #2004) -- the value alone when it already
    names the PI or no PI resolved, else "<PI>; <value>". `_optional_grant_rows`
    then writes no Co-Investigators row for it."""
    value = ' '.join(str(co_investigators or '').split())
    if not names_only_multiple_pis(value):
        return pi_name
    pi = (pi_name or '').strip()
    if not pi or pi.casefold() in value.casefold():
        return value
    return f"{pi}; {value}"


def _optional_grant_rows(
    fields: GrantFields, title: str, pi_name: str | None,
    cost_rows: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """The rows after the eight the WCM template defines, each only when it has text.

    Co-Investigators (#982) renders the people `co_investigators` lists. The
    template has only a PI row, and #1008 stopped feeding this field into it
    (it usually held the CV owner), which left the names in no cell. A row of
    its own keeps them without touching the PI cell; a value identical to the
    resolved PI is dropped, since it would repeat the row above it, and so is
    one naming only the grant's other PIs, which the PI cell carries instead
    (`principal_investigator_cell`, #2004).

    Total requested and Submitted (#1299) carry the two M2C schema fields
    nothing else reads: a pending grant's requested amount and its submission
    date. Your share of award (#817) carries the off-schema `share_total`.
    The requested row is skipped when `cost_rows` already carries that amount
    under the same label: a grant moved into Pending renders its
    `total_funding` as "Total requested:" (#1343).

    Status and Notes (#982) keep a grant's own status word and labelled remark
    ("Update: withdrawn"), which reached no cell before. Major project goals
    (major_goals, description or narrative) is the older optional row, moved here
    unchanged. A record with none of them renders exactly the eight-row block.
    A note or goals text that only repeats the title is dropped: the same-text
    guard as title/agency/funding -- same fact via two paths (#829, BYFQBG#82).
    So is a note the rendered goals text already contains: stage 4 often puts
    the goal sentence in `notes`, and `fill_major_goals_from_text` parses the
    same sentence into `major_goals` (UHBORP, #1678). A note too short to be
    goals text itself stays, even when the goals happen to contain it.
    """
    title_text = (title or '').strip().lower()
    rows = []
    co_investigators = str(fields.get('co_investigators') or '').strip()
    if (co_investigators and not names_only_multiple_pis(co_investigators)
            and co_investigators.lower() != (pi_name or '').strip().lower()):
        rows.append((CO_INVESTIGATORS_LABEL, co_investigators))
    requested = _format_currency(fields.get('total_funding_requested'))
    if requested and (TOTAL_REQUESTED_LABEL, requested) not in cost_rows:
        rows.append((TOTAL_REQUESTED_LABEL, requested))
    share = _format_currency(fields.get('share_total'))
    if share:
        rows.append((SHARE_LABEL, share))
    submitted = format_date_for_section(fields.get('submission_date') or '', 'M2C')
    if submitted:
        rows.append((SUBMISSION_DATE_LABEL, submitted))
    status = stated_status(fields)
    if status:
        rows.append((STATUS_LABEL, status))
    goals = fields.get('major_goals') or fields.get('description') or fields.get('narrative') or ''
    shows_goals = len(goals.strip()) > _SUBSTANTIVE_TEXT_MIN_CHARS and goals.strip().lower() != title_text
    notes = str(fields.get('notes') or '').strip()
    body = _note_without_goals_label(notes)
    repeats_goals = (shows_goals and len(body) > _SUBSTANTIVE_TEXT_MIN_CHARS
                     and _comparable(body) in _comparable(goals))
    if notes and notes.lower() != title_text and not repeats_goals:
        rows.append((NOTES_LABEL, notes))
    if shows_goals:
        rows.append(('Major project goals:', goals))
    return rows


def _comparable(text: str) -> str:
    """``text`` lower-cased, quotes folded and whitespace collapsed: the
    goals parse keeps a wrapped source line's tab ("oversaw<tab>funding")
    that stage 4's note does not (YDSVDB, #1879)."""
    return " ".join(fold_quotes(text).split()).lower()


def _note_without_goals_label(notes: str) -> str:
    """``notes`` without a leading goals label: stage 4 can keep the source's
    "The major goals of this project are: <goals>" whole as the note while
    the goals row holds <goals> alone (YDSVDB, #1879)."""
    m = MAJOR_GOALS_LABEL_RE.match(notes)
    return m.group('rest').strip() if m and m.group('sep') else notes


def _first_rendering_amount(fields: GrantFields) -> str | int | float:
    """The yearly amount, from `annual_direct_costs` then `annual_funding`.

    Decided on what each value *renders*, not on its truthiness, so a real $0
    in the first key wins over the second (round-2 review of #481, point 4) and
    a blank or non-amount value falls through to it.
    """
    annual_direct_costs = fields.get('annual_direct_costs')
    if _format_currency(annual_direct_costs):
        return cast(str | int | float, annual_direct_costs)
    annual_funding = fields.get('annual_funding')
    if _format_currency(annual_funding):
        return cast(str | int | float, annual_funding)
    return ''


# The source names the grant's amount a total ("Total Budget:" with the amount
# left blank, ZDKMKD 275): its empty costs row asks for that total, not for the
# template's yearly figure (#2068).
TOTAL_AMOUNT_WORDING_RE = re.compile(r'\btotal\s+(?:budget|award|funding|amount)\b', re.IGNORECASE)


def _names_total(raw_text: str, fields: GrantFields) -> bool:
    """Whether the source names the grant's amount a total
    (`TOTAL_AMOUNT_WORDING_RE`). Not for a pending grant with its own
    `total_funding_requested`: that renders as "Total requested:" in the
    optional rows, so the costs row does not name a blank one beside it."""
    return (TOTAL_AMOUNT_WORDING_RE.search(raw_text or '') is not None
            and not _format_currency(fields.get('total_funding_requested')))


def _format_grant_costs(
    annual_costs: str | int | float | None, total_funding: str | int | float | None,
    code: str, names_total: bool = False,
) -> list[tuple[str, str]]:
    """The costs rows as (label, currency text) pairs.

    `annual_costs` goes under "Annual direct costs:" whenever it renders. A
    `total_funding` that renders goes under "Total award:" (under Pending,
    `code` M2C, "Total requested:"), never under "Annual": alone it is the
    only costs row, and beside a different yearly amount it is a second row,
    so neither figure is dropped. With neither, an empty cell under the
    template's own label -- or under the total's label when `names_total`
    says the source names the amount a total (#2068). Both arguments are `_create_grant_table`'s locals rather
    than fresh `fields` reads, so a duplicate-of-title blanking made before
    the call is what renders here too.

    Only a grant moved into Pending from M2A/M2B carries `total_funding` under
    M2C (M2C's schema names it `total_funding_requested`), and what moved it
    -- its status or its heading -- says it awaits or lost a decision, so its
    amount is a request, not an award (#1343).
    """
    annual_formatted = _format_currency(annual_costs)
    total_formatted = _format_currency(total_funding)
    if not annual_formatted and not total_formatted:
        return [(_total_amount_label(code) if names_total else ANNUAL_COSTS_LABEL, '')]
    rows = []
    if annual_formatted:
        rows.append((ANNUAL_COSTS_LABEL, annual_formatted))
    if total_formatted and total_formatted != annual_formatted:
        rows.append((_total_amount_label(code), total_formatted))
    return rows


def stated_status(fields: GrantFields) -> str:
    """The status a grant's Status row prints, or '' when it states none or
    its status only labels an empty section ("None", "PENDING - none":
    `grant_status_is_empty_section_label`)."""
    status = str(fields.get('status') or '').strip()
    return '' if grant_status_is_empty_section_label(status) else status


def own_status(fields: GrantFields) -> str:
    """The status a grant states of itself ("LOI submitted", "under
    review"), or '' when it states none, or one that only names a bucket as
    its heading does ("Pending", "Active", "Completed":
    `grant_status_is_bucket_label`)."""
    status = stated_status(fields)
    return '' if grant_status_is_bucket_label(status) else status


def status_makes_a_record(fields: GrantFields, agency: str, grant_number: str) -> bool:
    """Whether a grant too sparse for `_create_grant_table`'s other tests is
    still a record: it states a status of its own (`own_status`) and names
    what the status is of, by funder, grant number or submission date.

    A pending application often has no title, role or dates yet. Declined as
    a header, it left its own heading for the Appendix while that heading
    printed "N/A", the document saying there is none of what the CV lists
    (VXTRLC 180, #2068). A funder alone stays declined ("Funding: <agency>"
    is a header), and so does one under a bucket's name ("Pending:
    <agency>"), and a status with nothing it is the status of."""
    return bool(own_status(fields) and (agency or grant_number or fields.get('submission_date')))


def _total_amount_label(code: str) -> str:
    """The label a grant's `total_funding` renders under in bucket `code`."""
    return TOTAL_REQUESTED_LABEL if code == PENDING_GRANT_CODE else TOTAL_AWARD_LABEL


class ResearchSupportSection:
    """Section M2 writers, mixed into `WCMTemplateGenerator`."""

    def _fill_research_support(
        self,
        entries_by_code: dict[str, list[dict]],
        cv_owner: dict | None = None,
        document_uid: str = '',
        as_of: date | None = None,
    ) -> list[dict]:
        """Fill research support section with individual tables per grant.

        Creates a table for each grant with the WCM data model:
        - Award Source (funding agency)
        - Project title
        - Annual direct costs
        - Non-financial support
        - Duration of support (mm/yyyy-mm/yyyy)
        - Name of Principal Investigator
        - Your role
        - Your percent (%) effort
        - Major goals (optional)

        Past (Completed) Funding (M2B) tables leave out Non-financial support
        and Your percent (%) effort (`PAST_FUNDING_OMITTED_LABELS`, #1944).

        Grants are organized under WCM template headers:
        - Current Research Funding (M2A)
        - Past (Completed) Funding (M2B)
        - Pending Funding (M2C)

        Reclassification: Grants classified as M2A (current) but with end dates
        before today, at the precision the date states, are moved to M2B
        (completed) with a comment.

        Every rule above lives in the module-level classifiers -- they take plain
        data and return plain data, so a bucket decision is testable without a
        DOCX (review thread 3932312407 item 5). This method is the rendering
        half: template lookup, table deletion, table creation, XML insertion and
        stats.

        Args:
            entries_by_code: stage-4 entries keyed by taxonomy code.
            cv_owner: the CV owner's record, for auto-filling the PI name.
            document_uid: run-scoped document id, used to resolve the owner.
            as_of: the date "current funding" is judged against. Defaults to
                the system clock's today; pass it to make a boundary reproducible.

        Returns:
            The T-coded goals-row entries (#958) whose goal now renders inside a
            grant table -- the caller's own dicts, by identity, for `generate()`
            to keep out of the Appendix.
        """
        # Get CV owner name for auto-filling PI when role is Principal Investigator
        owner_name = _get_cv_owner_name(cv_owner, document_uid)
        originals = {id(entry): entry for code, _header in RESEARCH_SUPPORT_SECTIONS
                     for entry in entries_by_code.get(code, [])}
        if as_of is None:
            as_of = date.today()

        # Classification, on this section's own copies of the records so nothing
        # below writes back into the caller's pipeline data.
        effort_lookup: dict[str, str] = {}  # project_name_normalized -> percent_effort
        buckets: list[list[dict]] = []
        for code, _header in RESEARCH_SUPPORT_SECTIONS:
            entries = copy_entries_for_render(entries_by_code.get(code, []))
            entries, messages = filter_role_effort_headers(entries, effort_lookup)
            _print_verbose(messages, self.verbose)
            buckets.append(entries)
        m2a_entries, m2b_entries, m2c_entries = buckets

        for entries in (m2a_entries, m2b_entries, m2c_entries):
            _print_verbose(apply_effort_to_grants(entries, effort_lookup), self.verbose)

        m2a_entries, m2b_entries, m2c_entries, messages = rebucket_grants_by_status(
            m2a_entries, m2b_entries, m2c_entries)
        _print_verbose(messages, self.verbose)

        m2a_entries, m2b_entries, messages = reclassify_past_m2a_grants(
            m2a_entries, m2b_entries, as_of)
        _print_verbose(messages, self.verbose)

        m2a_entries, m2b_entries, messages = promote_open_ended_m2b_grants(
            m2a_entries, m2b_entries, as_of)
        _print_verbose(messages, self.verbose)

        # Not funding, by the record's own words or its lack of any: listed in
        # the Appendix with a WARN, the same way a declined sparse grant is.
        m2a_entries, m2b_entries, m2c_entries, diverted = divert_unfunded_grants(
            m2a_entries, m2b_entries, m2c_entries)
        for grant in diverted:
            # Tells the Appendix summary why (#1805). The entry is already
            # this section's own copy, so marking it touches no input.
            grant.entry[GRANT_DIVERSION_MARKER_KEY] = grant.check
            self._declined_grant_entries.append(grant.entry)
            self._section_failures.append(unfunded_grant_warning(grant))

        grants = m2a_entries + m2b_entries + m2c_entries
        fill_major_goals_from_text(grants)
        resolve_grant_back_references(grants)
        claimed_goal_rows = claim_goal_rows(grants, entries_by_code.get('T', []))
        rendered_grant_ids: set[int] = set()

        # Map taxonomy codes to WCM template section headers
        # These must match the exact text in the official WCM template
        categories = [
            (code, header, entries)
            for (code, header), entries in zip(
                RESEARCH_SUPPORT_SECTIONS, (m2a_entries, m2b_entries, m2c_entries)
            )
        ]

        total_grants = sum(len(entries) for _, _, entries in categories)
        if self.verbose:
            logger.info("Filling Research Support (%s grants)...", total_grants)

        # Process each category - find the corresponding section in the template
        for code, section_header, entries in categories:
            # Find the section header in the template
            section_idx = self._find_header_paragraph(section_header)
            if section_idx is None:
                if self.verbose:
                    logger.warning("  Warning: Could not find section header '%s'", section_header)
                continue

            # A heading with no grants keeps the template's placeholder table,
            # which the empty-slot pass fills with N/A (#1942, reversing the
            # removal "even with no entries"). It makes way for the first grant
            # table that renders, so a heading whose entries all decline (a
            # bare "None", SLIMGK 84) keeps it and its N/A too (#2068).
            # `_find_table_after_paragraph` has no section boundary and
            # returns the first table anywhere below -- for Past/Pending,
            # which have no placeholder of their own, that was N2's table and
            # a mentee placeholder (#836); the shape guard is what keeps this
            # removal inside M2. It is looked up before any grant table is
            # inserted, so it cannot find one of them.
            if not entries:
                continue
            placeholder = self._find_table_after_paragraph(section_idx)
            if placeholder is not None and not _looks_like_funding_placeholder(placeholder):
                placeholder = None

            # Sort entries reverse chronologically (most recent first)
            sorted_entries = sort_entries_reverse_chronological(entries)

            if self.verbose:
                logger.info("  %s: %s grants -> '%s'", code, len(entries), section_header)

            # Create a table for each grant with spacing between them
            # Track the last inserted element (as actual XML element reference).
            # The first table goes where the template's placeholder is, below
            # the "Duplicate table below as needed" line that introduces it
            # (#2146): written under the heading, the tables sat above that
            # line and the placeholder's removal left two blanks after it.
            # Past and Pending have no placeholder, so theirs go under the heading.
            last_element = (placeholder._element if placeholder is not None
                            else self.doc.paragraphs[section_idx]._element)

            for i, entry in enumerate(sorted_entries):
                fields = cast(GrantFields, entry.get('extracted_fields') or {})

                # Create grant table - pass the element to insert after and owner name
                grant_table = self._create_grant_table(fields, code, entry, insert_after_element=last_element, owner_name=owner_name)
                if grant_table:
                    if placeholder is not None:
                        placeholder._element.getparent().remove(placeholder._element)
                        placeholder = None
                    rendered_grant_ids.add(id(entry))
                    origin = originals.get(entry.get(RENDER_ORIGIN_KEY), entry)
                    for row in grant_table.rows:  # its rows, for a dedup drop's tracked copy (#2174)
                        self._row_receipts.wrote(row._tr, origin)
                    self.stats['tables_populated'] += 1
                    self.stats['entries_inserted'] += 1

                    # Update last_element to the newly inserted table
                    last_element = grant_table._tbl

                    # Add blank paragraph after each grant table for spacing
                    # (except after the last one in each category)
                    if i < len(sorted_entries) - 1:
                        spacing_para = self._add_spacing_paragraph(after_element=grant_table._tbl)
                        if spacing_para is not None:
                            last_element = spacing_para

        # A goals row leaves the Appendix only with a grant that rendered: a
        # declined grant, or one under a header the template lacks, took nothing.
        return [row for row, grant in claimed_goal_rows if id(grant) in rendered_grant_ids]

    def _create_grant_table(
        self,
        fields: GrantFields,
        code: str,
        entry: dict | None = None,
        insert_after_element: BaseOxmlElement | None = None,
        owner_name: str = '',
    ) -> Table | None:
        """Create an individual grant table with the WCM data model.

        Args:
            fields: Extracted field data for the grant. Typed as `GrantFields`,
                which names the keys and their observed shapes but enforces
                nothing at runtime -- the `.get(...)` fallbacks below are still
                the only thing standing between a missing or null field and a
                blank cell.
            code: Taxonomy code (M2A, M2B, M2C)
            entry: Full entry dict for comments/metadata
            insert_after_element: XML element to insert after. If None, falls back to RESEARCH SUPPORT.
            owner_name: CV owner's name for auto-filling PI when role is Principal Investigator

        Returns:
            Table object, or None if entry is too sparse to create a useful table
        """
        # The rows below are a fixed enumeration, so a stage-4 field none of them
        # names is dropped with no warning (module docstring). Say which keys
        # those are, at debug level. KEYS ONLY -- a grant's values are CV content
        # and this logger is not a place to put PII.
        unconsumed_fields = sorted(set(fields) - CONSUMED_GRANT_FIELDS)
        if unconsumed_fields:
            logger.debug(
                "Extracted %s fields not consumed by the research-support renderer: %s",
                code, ', '.join(unconsumed_fields),
            )

        # Validate minimum required fields - skip header-like entries
        # A valid grant should have at least a title OR (agency + role/dates)
        # Check multiple title field names since clinical trials use trial_title/study_title/text
        title = fields.get('title', '') or fields.get('trial_title', '') or fields.get('study_title', '') or fields.get('text', '')

        # Clean up title - remove repeated content from merged table cells
        # e.g., "Title .08FTE | Title .08FTE | Title .08FTE" -> "Title .08FTE"
        title = _deduplicate_repeated_content(title)

        agency = fields.get('agency') or fields.get('funding_source', '') or fields.get('sponsor', '')
        # The two funding keys are read twice, in opposite precedence: the
        # duplicate-content check below wants total_funding first, the rendered
        # costs row wants the yearly amount first (`annual_direct_costs`, else
        # `annual_funding`, the key stage 4 emits). Both reads
        # go through these locals, so clearing a duplicate below no longer has to
        # write '' back into the caller's `fields` to make the second read agree
        # (review thread 3932312407 item 1).
        annual_direct_costs = _first_rendering_amount(fields)
        total_funding = fields.get('total_funding', '') or annual_direct_costs

        # Detect and fix cross-field duplication where the same content appears in multiple fields
        # This happens when Stage 4 incorrectly puts the same text in agency, title, AND funding
        #
        # The `.strip()` on `total_funding` below assumes a string. `GrantFields`
        # types the two money keys `str | int | float | None` because that is
        # what stage 4 can hand over -- `coerce_field_value_types` leaves a JSON
        # number numeric -- so mypy reads this line as a possible
        # AttributeError, the same class of abort that #442 and #450 were.
        # Nothing here is changed to absorb it: no M2 record in the 66-CV corpus
        # carries a numeric money field, and making the comparison total is a
        # behaviour change in an unobserved case, not a typing change. Left
        # visible on purpose rather than hidden behind a `str` annotation.
        if title and agency and title.strip().lower() == agency.strip().lower():
            # Agency and title are identical - keep as title only, clear agency
            agency = ''
        if title and total_funding and title.strip().lower() == str(total_funding).strip().lower():
            # Funding is same as title - clear funding
            total_funding = ''
            annual_direct_costs = ''
        role = fields.get('pi_role') or fields.get('role', '') or fields.get('description', '')
        start_date = fields.get('start_date', '') or fields.get('date', '')
        end_date = fields.get('end_date', '')
        grant_number = (fields.get('grant_number') or fields.get('nct_number') or '').strip()

        has_title = bool(title and len(title.strip()) > 10)
        # For clinical trials: if we have a title and a date, that's substantive enough
        has_substantive_info = bool((agency and (role or start_date or end_date)) or (title and start_date) or status_makes_a_record(fields, agency, grant_number))
        # A grant identified only by its number is still identifiable now that #478/#479
        # render grant_number in Award Source (see below) -- but require a second
        # corroborating field (agency, dates, role, or effort) so a bare fragment with
        # no number at all, or a number with nothing else, still gets rejected (#486).
        has_grant_number_info = bool(
            grant_number and (agency or role or start_date or end_date or fields.get('percent_effort'))
        )

        if not has_title and not has_substantive_info and not has_grant_number_info:
            # This is likely a header like "Funding: National Cancer Institute" - skip it
            if self.verbose:
                text = entry.get('text', '')[:50] if entry else ''
                logger.warning("  Skipping sparse grant entry: '%s...'", text)
            if isinstance(entry, dict):
                self._declined_grant_entries.append(entry)
            return None

        # Get role and determine PI name
        role = fields.get('pi_role') or fields.get('role', '')
        percent_effort = fields.get('percent_effort', '')

        # Fix: If role looks like a percent value (just a number, possibly with %), it was misextracted
        # The LLM sometimes puts percent effort in the pi_role field
        if role and not percent_effort:
            role_stripped = role.strip().rstrip('%').strip()
            if role_stripped.isdigit() or (role_stripped.replace('.', '', 1).isdigit()):
                # This looks like a percent value, not a role description
                percent_effort = role
                role = ''

        raw_text = entry.get('text', '') if entry else ''
        role, pi_name = resolve_role_and_pi(fields, raw_text, role, owner_name, entry)

        cost_rows = _format_grant_costs(annual_direct_costs, total_funding, code,
                                        _names_total(raw_text, fields))

        # The grant number rides in Award Source -- unless it is a protocol or
        # IRB number with no funder, which is not an award source (#1694).
        protocol_rows: list[tuple[str, str]] = []
        if is_unfunded_protocol_number(grant_number, agency, code):
            self._section_failures.append(protocol_number_warning(code, entry))
            protocol_rows = protocol_number_rows(grant_number, title)
        else:
            agency = award_source_text(agency, title, grant_number)

        # Define the grant data model rows
        # Use the extracted title/agency variables (which check multiple field names) instead of just fields.get()
        rows = [
            (AWARD_SOURCE_LABEL, agency),
            (PROJECT_TITLE_LABEL, title),
            *cost_rows,
            (NON_FINANCIAL_SUPPORT_LABEL, fields.get('non_financial_support', '')),
            (DURATION_LABEL, self._format_grant_duration(fields, code, raw_text)),
            (PI_NAME_LABEL, principal_investigator_cell(pi_name, fields.get('co_investigators'))),
            (YOUR_ROLE_LABEL, role),
            (PERCENT_EFFORT_LABEL, percent_effort),
            *_optional_grant_rows(fields, title, pi_name, cost_rows),
            *protocol_rows,
        ]
        if code == PAST_GRANT_CODE:
            rows = [row for row in rows if row[0] not in PAST_FUNDING_OMITTED_LABELS]
        rows = with_award_part(rows, raw_text, grant_number)

        # Create a new table with 2 columns
        table = self.doc.add_table(rows=len(rows), cols=2)

        # Set table borders and formatting
        _set_table_border(table, color='808080', size=4)

        # Fill in the table
        first_cell_para = None
        for i, (label, value) in enumerate(rows):
            row = table.rows[i]
            # Label cell (bold)
            label_cell = row.cells[0]
            label_cell.text = label
            _set_cell_vertical_alignment(label_cell, 'center')
            for para in label_cell.paragraphs:
                if i == 0 and first_cell_para is None:
                    first_cell_para = para
                for run in para.runs:
                    _set_font(run, bold=True)

            # Value cell
            value_cell = row.cells[1]
            value_cell.text = str(value) if value else ''
            _set_cell_vertical_alignment(value_cell, 'center')
            for para in value_cell.paragraphs:
                for run in para.runs:
                    _set_font(run)

        # Add comments from entry
        if entry and first_cell_para:
            self._add_entry_comments(first_cell_para, entry)

        # Move table to correct position
        body = self.doc.element.body
        body_elements = list(body)

        # Determine insertion point
        if insert_after_element is not None:
            insert_element = insert_after_element
        else:
            # Fallback: find RESEARCH SUPPORT
            support_idx = self._find_header_paragraph("RESEARCH SUPPORT")
            if support_idx is None:
                return table
            insert_element = self.doc.paragraphs[support_idx]._element

        # Find where to insert and place table after the element
        try:
            elem_idx = body_elements.index(insert_element)
            body.insert(elem_idx + 1, table._tbl)
        except (ValueError, IndexError):
            pass

        return table

    def _format_grant_duration(
        self, fields: GrantFields, taxonomy_code: str = 'M2A', source_text: str = ''
    ) -> str:
        """Format grant duration according to WCM requirements.

        Grants use mm/yy format per the template.
        Clinical trials may use 'date' instead of 'start_date'.
        `source_text` is the entry's text: a start-only grant renders its
        start alone unless the source leaves it open (class 13), and a grant
        with no dates renders the length its text states (#2094).
        """
        start = fields.get('start_date', '') or fields.get('date', '')
        end = fields.get('end_date', '')

        return with_duration_span(format_date_range(start, end, taxonomy_code, source_text),
                                  fields, source_text)
