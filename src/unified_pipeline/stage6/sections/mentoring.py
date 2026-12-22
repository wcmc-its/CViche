"""Section N: mentoring -- current mentees, past mentees, outcomes (#398).

The WCM template gives each mentee an individual table rather than one row in a
shared table, so this section builds document structure instead of filling it,
and the insert order is inverted throughout: every table goes in immediately
after its heading and pushes the previous one down, so the writers iterate
`reversed(...)` to end up in the intended order.

The section is two layers (#739 review):

- `_partition_mentoring_entries` decides WHAT renders where and touches no
  document. It re-partitions the stage-4 codes three times, and each pass
  exists because rendering the codes literally lost content (#261): an N3B
  (past) mentee whose end date says "present", or whose source text leaves its
  start year open ("2019-", "2019 - present"), is really current
  (`_is_ongoing_mentorship`), and an N3A (current) mentee whose dates
  ended before this year is really past (`_n3a_entry_has_ended`); an N3A/N3B
  entry that names no mentee is an aggregate count, not a mentee, and renders
  as a plain line; N4 outcome narrative arrives disguised as a current mentee
  and is reclaimed for the section header. `_normalize_mentee` then resolves
  one entry's field aliases into a `MenteeRecord`, so the table renderer reads
  no `extracted_fields` at all.
- The `MentoringSection` methods render. Every insert goes through
  `_insert_after` against an anchor ELEMENT resolved once per heading -- never
  a paragraph index, which the inserts themselves shift. A detached anchor
  raises `DetachedAnchorError` out of the section rather than leaving the
  content at the end of the document unreported.

`_create_mentee_table_with_spacing` is the one the writer actually calls;
`_create_mentee_table` is the table itself, kept separate because the spacing
paragraph has to be inserted between the heading and the table.
"""
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

try:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.oxml.xmlchemy import BaseOxmlElement
    from docx.table import Table
    from docx.text.paragraph import Paragraph
except ImportError as exc:
    raise ImportError(
        "python-docx is required for stage 6. Install with: pip install python-docx lxml"
    ) from exc

from ...core.source_placement import source_placement
from ..fan_out import (
    FOLDED_MENTEE_LINES_KEY,
    LAST_STAGE4_RECORD,
    OWN_TEXT_KEY,
    fallback_text,
)
from ..formatting import (
    _format_currency,
    _format_mentee_duration,
    _insert_after,
    _mentee_period,
    _set_cell_vertical_alignment,
    _set_font,
    _set_table_border,
    _source_leaves_year_open,
    format_date_range,
    with_duration_span,
)
from ..normalization import _clean_inline_tabs
from ..parsing import _is_mentee_record, _is_mentoring_outcome
from ..parsing.dates import _parse_date_components
from ..resolution import _get_cv_owner_name, _is_cv_owner

logger = logging.getLogger(__name__)

# Template paragraphs the section anchors on, exact text (case-insensitive,
# stripped). "MENTORING" doubles as the N4 outcome fallback anchor and, with
# the "Mentees" substring, as the fallback when neither mentee heading exists.
CURRENT_MENTEES_HEADING = "Current Mentees:"
PAST_MENTEES_HEADING = "Past Mentees:"
MENTORING_HEADING = "MENTORING"
# The template's own note on what mentoring produced, the section's last line
# ("**Optional: List publications, awards, grants ... arising directly from the
# mentoring activity"). N4 outcome lines go under it (#2145): under the
# section heading they sat above the template's opening text, where the
# template has no slot (EHMQSQ 7 lines, OQIDBN 16).
OUTCOMES_NOTE_TEXT = "**Optional: List publications"
MENTEES_FALLBACK_TEXT = "Mentees"

# N1/N2 template slots, immediately above the mentee headings (#529). Both
# strings are unique substrings of the template's own boilerplate (scout
# C2-mentoring.md §8), so _find_paragraph_exact carries no collision risk
# the way a bare "mentoring"/"leadership" search would.
N1_HEADING = "Leadership and mentoring in programs (Describe activity; include dates)"
N2_HEADING = "Institutional Training Grants and Mentored Trainee Grants"

# The instruction paragraph directly under N2_HEADING (template para 141),
# and N2's real insertion anchor (#529 round 2, F1): the template ships
# heading -> instruction -> placeholder table, and the tables this section
# builds belong after the instruction, not between it and the heading.
# Falls back to N2_HEADING when this paragraph is missing.
N2_INSTRUCTION = ("Duplicate table below as needed. Examples include serving "
                   "as PI or Mentor on T32, K01, K08, K23 or other mentored grants.")

# A mentee table's label column, in template order (`_mentee_table_rows`).
# The doctor's mentee_field_incomplete (#1941) reads a rendered table by these
# labels, and asks for the two named here only where the template does: the
# Project/Accomplishments row is optional ("**Optional: List publications
# ..."), and Current Position is a Past Mentees row (a current mentee's table
# asks for "Goals/expected Outcomes" there instead).
MENTEE_NAME_LABEL = 'Name:'
MENTEE_PROJECT_LABEL = 'Project/Accomplishments:'

#: A mentee row that cites the CV's own papers by number ("CV # 12",
#: "publication #9", "publications No. 2, 3"). A bare "#9" is not one.
_CITED_PAPER_NUMBER_RE = re.compile(
    r'\b(?:CV|publications?|papers?|articles?)\s*(?:#|nos?\.)\s*\d', re.I)

#: The Word comment on such a row, and its author. Stage 6 re-sorts and
#: renumbers the bibliography, so the number no longer finds the paper.
CITED_PAPER_NUMBER_COMMENT = (
    'The publication numbers here refer to the list in your original CV. CViche sorts and '
    'renumbers publications, so please check each number against the Bibliography below.')
CITED_PAPER_NUMBER_AUTHOR = 'CViche'
MENTEE_CURRENT_POSITION_LABEL = 'Current Position:'
# The row whose cell the #1205 planner reads as its period (`_plan_period_as`).
MENTEE_PERIOD_LABEL = 'Mentoring Period:'
MENTEE_TABLE_LABELS = (
    MENTEE_NAME_LABEL,
    'Site/Position:',
    MENTEE_PERIOD_LABEL,
    MENTEE_PROJECT_LABEL,
    MENTEE_CURRENT_POSITION_LABEL,
    'Type of Supervision:',
)

# Spacing paragraph between mentee tables: 6pt before and after, in
# twentieths of a point (w:spacing units).
MENTEE_TABLE_SPACING_TWIPS = '120'

#: A "Role: <owner's role>" line on a mentee entry (web202: "Role: MPH
#: Advisor"). Stage 2 folds it into the mentee's entry (#986, PR #1017), but
#: the N3A/N3B schema has no role field and the table no role row, so it was
#: dropped; it now joins Type of Supervision.
_ROLE_LINE_RE = re.compile(r'(?:^|[\t\n])\s*Role:\s*([^\t\n]+)')

#: The WCM mentee table's own "Type of Supervision (Research, clinical,
#: teaching, leadership) | <value>" row, flattened into the entry text by
#: stage 2. The N3A/N3B schema has no supervision field, so stage 4 never
#: extracts it, and stage 6 guessed from the level instead: FINSIS rendered
#: "Clinical" for residents whose row read "Research + Teaching".
_SUPERVISION_ROW_RE = re.compile(r'Type of Supervision[^|\t\n]*\| *([^|\t\n]+)', re.I)

#: The same label with its value on the same line and no pipe (#1973):
#: "Type of Supervision Clinical" (YTPMZK, A5IZ6Q, YDSVDB) or the template
#: label, a tab, then the value (9TUVGW). A value starting with "(" or
#: repeating the label is a garbled label, not a value (EH4XXA), and a label
#: with nothing after it ("Type of Supervision:", B2RRRA) matches nothing.
_SUPERVISION_INLINE_RE = re.compile(
    r'Type of Supervision(?:[ \t]*\([^()\t\n]*\))?(?:[ \t]*:[ \t]*|[ \t]+)'
    r'(?!\(|Type of Supervision)([^\s|][^|\t\n]*)', re.I)

#: The template label split by its value (IZABPD, #1973): the docx cell read
#: "Type of Supervision (Research, <value>\tclinical, teaching, leadership)".
_SUPERVISION_SPLIT_LABEL_RE = re.compile(
    r'Type of Supervision \(Research, ([^\t\n]+?)\tclinical, teaching, leadership\)', re.I)

#: A captured value that is not one: the next template label ("Current
#: Position:"), N/A, or punctuation with no letters ("-"). Found by the #1973
#: verifier's probes; none is in the corpus, so this is preventive.
_NOT_A_SUPERVISION_VALUE_RE = re.compile(r':\s*$|^\s*n/?a\s*$|^[^A-Za-z]*$', re.I)

#: Tried in this order: the pipe row first, as before #1973.
_SUPERVISION_SOURCE_RES = (_SUPERVISION_ROW_RE, _SUPERVISION_SPLIT_LABEL_RE, _SUPERVISION_INLINE_RE)

#: The row labels of the WCM mentee table, at the start of a line or cell of
#: an entry's text (`_mentee_row`). "Expected Mentoring Period" and "Expected
#: Period" are the Current Mentees table's; "Name" needs the separator a label
#: has, since it also opens ordinary prose.
_MENTEE_ROW_LABEL_RE = re.compile(
    r'(?:^|(?<=[|\t\n]))[ ]*(?:'
    r'(?P<project>Project ?/ ?Accomplishments?)'
    r'|(?P<goals>Goals? ?/ ?Expected Outcomes?)'
    r'|Name(?=\s*[:|\t])|Site ?/ ?Position|(?:Expected )?(?:Mentoring )?Period\b'
    r'|Current Position|Type of Supervision)', re.I)
#: What stands between a row's label and its value: the template's footnote
#: asterisks ("Project/Accomplishments**,"), a colon, the cell separator.
_ROW_LABEL_TAIL = ' *,:|\t\n'

#: The template's "Current Position | <value>" row. Only the N3B schema has a
#: `current_position` field, so a Current Mentees (N3A) table filled from the
#: template rendered its Current Position row blank (MOZYFL: all 12 N3A rows).
_CURRENT_POSITION_ROW_RE = re.compile(r'Current Position[^|\t\n]*\| *([^|\t\n]+)', re.I)

#: An end_date value, whole, that means the mentorship is still running.
#: Any end_date containing "present" ("2019-present") counts as well.
_ONGOING_END_WORDS = frozenset({'ongoing', 'current', 'now'})

#: A year followed by a range-end word that says the range is still open:
#: "2019-present", "2019 - Current", "2019 to date". Anchored on the year
#: because a mentee row routinely says "now Assistant Professor at ..." or
#: "Current position: ..." about the MENTEE, which says nothing about whether
#: the mentoring is still going on.
_ONGOING_RANGE_END_RE = re.compile(
    r'(?<!\d)\d{4}\s*(?:[-\u2013\u2014]|\bto\b)\s*(?:present|current|now|ongoing|date)\b',
    re.IGNORECASE)

#: Any open-range marker anywhere in an entry's text: a dash or "to" before
#: present/pres/current/ongoing/date, whatever precedes it ("04-present",
#: "2019-pres", "MM/YYYY <U+2500> current" with a box-drawing dash), or a
#: dash after a digit that closes the line or meets stage 2's "|" cell
#: separator ("2005 - | <next cell>"). Looser than `_ONGOING_RANGE_END_RE`
#: on purpose, and used only to keep an N3A entry where stage 3b put it
#: (`_n3a_entry_has_ended`): a false match leaves the entry under Current
#: Mentees, as it rendered before, while the strict regex decides the other
#: direction, where a false match would move a past mentee. Each shape is an
#: N3A row whose source says it is ongoing and that would otherwise have
#: moved to Past -- four CVs in the s7ab batch and the census corpus.
_N3A_OPEN_MARKER_RE = re.compile(
    r'(?:[-\u2013\u2014\u2500]|\bto\b)\s*(?:pres(?:ent)?|current|ongoing|date)\b'
    r'|\d\s*[-\u2013\u2014\u2500]\s*(?:\||$)',
    re.IGNORECASE | re.MULTILINE)


@dataclass(frozen=True)
class MenteeRecord:
    """One per-mentee table, fully resolved.

    Built only by `_normalize_mentee`, so 'name' vs 'mentee_name', how
    mentee_level and site_position combine, and where the mentee's awards
    go are each decided in one place. `source_entry` is the stage-4 dict,
    carried through only so `_add_entry_comments` can attach the upstream
    pipeline comments to the table.
    """

    name: str = ''
    site_position: str = ''
    mentoring_period: str = ''
    project: str = ''
    current_position: str = ''
    supervision_type: str = ''
    source_entry: Mapping[str, Any] | None = None
    # The period `mentoring_period` prints the line's class-of phrase in
    # place of (`_class_year_phrase`, #2004), which the #1205 planner reads
    # the cell as; '' when the cell prints the period itself.
    planner_period: str = ''


@dataclass(frozen=True)
class MentoringPartition:
    """Where each section-N entry renders, decided without a document.

    `current`/`past` are mentee entries (one table each); the two summary
    tuples are the aggregate lines under the same two headings; `outcomes`
    are the N4 lines under the section header. `moved_to_current` is how
    many N3B entries the ongoing-mentorship rule reclassified, and
    `moved_to_past` how many N3A entries `_n3a_entry_has_ended` did.
    `refused` are N3A/N3B entries whose mentee name is an award's
    (`_mentee_name_is_award_title`, #1702): rendered nowhere in this section,
    they go to the Appendix.
    """

    current: tuple[Mapping[str, Any], ...] = ()
    past: tuple[Mapping[str, Any], ...] = ()
    current_summaries: tuple[Mapping[str, Any], ...] = ()
    past_summaries: tuple[Mapping[str, Any], ...] = ()
    outcomes: tuple[Mapping[str, Any], ...] = ()
    moved_to_current: int = 0
    moved_to_past: int = 0
    refused: tuple[Mapping[str, Any], ...] = ()

    @property
    def mentee_count(self) -> int:
        return len(self.current) + len(self.past)

    @property
    def line_count(self) -> int:
        return (len(self.current_summaries) + len(self.past_summaries)
                + len(self.outcomes))

    @property
    def is_empty(self) -> bool:
        return self.mentee_count + self.line_count == 0


def _text(value: object) -> str:
    """A field value as the string that will appear in a cell: '' for any
    falsy value (None, '', 0), `str()` of anything else."""
    return str(value) if value else ''


def _source_says_ongoing(source_text: str, start_date: str) -> bool:
    """True when the entry's own text writes its range as still open: a
    year followed by present/current/now/ongoing/"to date", or `start_date`'s
    year followed by an open dash ("2019-", "(2019- )")."""
    if _ONGOING_RANGE_END_RE.search(source_text):
        return True
    start_year = _parse_date_components(start_date)[0]
    return _source_leaves_year_open(source_text, start_year)


def _is_ongoing_mentorship(fields: Mapping[str, Any], source_text: str) -> bool:
    """The "N3B + present = current" rule: an end date that says the
    relationship is still running, or a start date with no end date whose
    source text leaves the range open.

    A start date alone is NOT enough. Stage 4 stores a mentee's lone year --
    a completion, visit or class year -- as start_date with no end, and
    reading that as "still running" moved 121 past mentees on 4 CVs under
    Current Mentees as "YYYY-present" (class 1, 2026-10-02 s7ab autopsy;
    residue of #556 and #1220).
    """
    end_date = str(fields.get('end_date', '') or '').strip()
    start_date = str(fields.get('start_date', '') or '').strip()
    end_lower = end_date.lower()
    if 'present' in end_lower or end_lower in _ONGOING_END_WORDS:
        return True
    if not start_date or end_date:
        return False
    return _source_says_ongoing(source_text, start_date)


def _entry_is_ongoing(entry: Mapping[str, Any]) -> bool:
    """`_is_ongoing_mentorship` for one raw stage-4 entry."""
    return _is_ongoing_mentorship(entry.get('extracted_fields') or {},
                                  _text(entry.get('text')))


def _n3a_entry_has_ended(entry: Mapping[str, Any], current_year: int) -> bool:
    """True when an N3A (current) entry's own dates say the mentorship is
    over: it is not ongoing (`_is_ongoing_mentorship`), and the last year it
    states -- the end date's, else the start date's -- is before
    `current_year`.

    The mirror of the N3B rule. Stage 3b codes N3A for a lone past year
    ("2015 <mentee>, dissertation") and for a closed period ("2023-2024"),
    and every N3A row rendered under Current Mentees, a lone year as
    "<year>-present" (EBYSBC autopsy, class E9). A year that is not before
    `current_year` stays current: a lone year can be an expected completion
    ("defense 2027"), and a period ending this year may not be over yet.
    A date with no readable year says nothing, and neither does a text with
    any open-range marker in it (`_N3A_OPEN_MARKER_RE`), so either entry
    stays where 3b put it.
    """
    if _entry_is_ongoing(entry) or _N3A_OPEN_MARKER_RE.search(_text(entry.get('text'))):
        return False
    fields = entry.get('extracted_fields') or {}
    last_date = _text(fields.get('end_date')).strip() or _text(fields.get('start_date')).strip()
    last_year = _parse_date_components(last_date)[0] if last_date else None
    return last_year is not None and last_year < current_year


#: A person an N2 grant's own line names under a label the CV writes, the
#: value running to the end of its cell (#1710 residual 1): "PI:", "PI
#: Name:", "Principal Investigator:", and the trainee labels, singular or
#: plural, "(Pre|Post)doctoral" allowed in front. "PI" is matched in capitals
#: only, so the word "pi" in prose is not a label. "Mentor:" is not one of
#: them: on these rows it names the CV's owner, whom the role already gives.
#: In a two-column table the name is the next cell of the same row ("Name of
#: Principal Investigator: | <name>", #2292); a next cell that holds a colon
#: is another label, so the name's own cell was empty.
_N2_PERSON_LABEL_RE = re.compile(
    r'(?<![\w-])(?P<label>'
    r'(?:(?:pre|post)-?doctoral\s+)?(?:trainees?|mentees?|fellows?|scholars?|awardees?)'
    r'|(?-i:PI)(?:\s*name)?|principal\s+investigator)'
    r'\s*:\s*(?:\|[^\S\n]*(?![^\n|]*:))?(?P<name>[^\t\n;|]{2,160})', re.I)

#: Where a labelled name ends: a tab, semicolon, pipe or quote, a date
#: ("7/01", "(10/2004", ", 2019"), or a run of spaces (the next column).
_N2_NAME_STOP_RE = re.compile(
    r'[\t\n;|“”"]|,?\s*\(?\d{1,2}/\d{1,4}|,?\s*\b(?:19|20)\d{2}\b|\s{2,}')

#: Trailing punctuation stripped from a labelled name.
_N2_NAME_TRIM = ' .,:;-'

#: A word of a name: two or more letters. A labelled value needs one that
#: starts with a capital to be a name ("N/A" and "n/a" are not).
_N2_NAME_WORD_RE = re.compile(r'[^\W\d_]{2,}')

#: A degree after a trainee's name, which belongs to the name ("Jo Doe, MD, PhD").
#: It ends at a word's end, so "MSCI" is not cut to "MS".
_N2_DEGREE = (r'(?:M\.?D|Ph\.?D|D\.?O|M\.?P\.?H|M\.?H\.?S|M\.?S\.?C\.?[IE]|M\.?S(?:c)?'
              r'|Pharm\.?D|D\.?V\.?M|R\.?N|R\.?D|B\.?S\.?N|M\.?S\.?N|MBBS|M\.?B\.?A|M\.?A)'
              r'\.?(?![A-Za-z])')

#: Space within one cell: whitespace other than a tab or a line break.
_N2_CELL_SPACE = r'[^\S\t\n]'

#: The owner's role written with the trainee it serves: "(Primary |Co-)Mentor
#: to/for <Name>" or "(Co-)Sponsor to/for <Name>". The name is capitalised
#: words, at most four, then any degrees, all in one cell; a lower-case word
#: after "to" or "for" ("Mentor for the program") names nobody.
_N2_MENTOR_TO_RE = re.compile(
    r'\b(?P<label>(?i:(?:primary\s+|co-?)?mentor|(?:co-?)?sponsor))'
    r'\s+(?P<to>(?i:to|for))\s+'
    rf"(?P<name>(?:Dr\.?{_N2_CELL_SPACE}+)?[A-Z][\w.'’-]+"
    rf"(?:{_N2_CELL_SPACE}+[A-Z][\w.'’-]*){{0,3}}"
    rf"(?:,{_N2_CELL_SPACE}*{_N2_DEGREE})*)")

#: A word that makes an N2 row a grant (#1710 residual 4): grant, award,
#: fellowship, scholar(ship), NRSA, funded/funding, an NIH mechanism code
#: ("T32", "K08"), NIH or an NIH institute ("NIAID"; capitals only, so
#: "Ninth" is not one), or a dollar amount.
_N2_GRANT_WORD_RE = re.compile(
    r'\bgrants?\b|\bawards?\b|\bfellowships?\b|\bscholar(?:s|ship)?\b|\bNRSA\b'
    r'|\bfunded\b|\bfunding\b|\b[TKFRUPD]\d{2}\b|(?-i:\bNI[A-Z]{1,4}\b)|\$\s?\d', re.I)

#: The fields, besides the row's own line, a grant word is looked for in.
_N2_GRANT_WORD_FIELDS = ('grant_title', 'title', 'agency')

#: N2's taxonomy code: its entries' key in `entries_by_code`, and its key in
#: `DATE_FORMATS` (mm/yyyy, the template's own label, #1710).
_N2_CODE = 'N2'

#: The fields an N2 grant's Award Source reads beyond N2's schema (#1710,
#: owner ruling 2026-11-06): the PI, the total award and a remark, under the
#: names M2's grant table reads them by (and the widened N2 schema the paid
#: round tried). The 3-row table has no row for any of them, so they join
#: the role parenthetical (`_n2_award_phrases`). `fan_out._RENDERED_FIELDS`
#: lists them for N2.
N2_PI_NAME_FIELD = 'pi_name'
N2_TOTAL_FUNDING_FIELD = 'total_funding'
N2_NOTES_FIELD = 'notes'
N2_AWARD_PHRASE_FIELDS = frozenset({N2_PI_NAME_FIELD, N2_TOTAL_FUNDING_FIELD, N2_NOTES_FIELD})

#: The label a `pi_name` is written under: "PI: <name>".
N2_PI_LABEL = 'PI'

#: The label of a total the grant's line gives no colon label of its own:
#: M2's "Total award:" row label, without its colon.
N2_TOTAL_AWARD_LABEL = 'Total award'

#: A colon label right before an amount, in one cell of a grant's line:
#: "Total Grant Amount: $60,000". The label is 2 to 41 letters, spaces and
#: "./&()%-", starting with a letter; the amount a digit, then two or more
#: digits and commas, then any cents.
_N2_AMOUNT_LABEL_RE = re.compile(
    r'(?P<label>[A-Za-z][A-Za-z ./&()%-]{1,40}?)\s*:\s*\$?\s?(?P<amount>\d[\d,]{2,})(?:\.\d+)?')

#: An "Amount" row of a grant's two-column table ("Amount | 25,000", #2292):
#: the label, with or without "Total" or "Award" and a colon, then an amount
#: alone in the next cell, any "K" or "M" after it kept.
_N2_AMOUNT_ROW_RE = re.compile(
    r'^[^\S\n]*(?P<label>(?:total\s+)?(?:award\s+)?amount)[^\S\n]*:?[^\S\n]*\|'
    r'[^\S\n]*(?P<amount>\$?\d[\d,]*(?:\.\d+)?[KM]?)[^\S\n]*$', re.I | re.M)

#: Where a cell of a grant's line ends: a tab, a pipe, a semicolon or a line break.
_N2_CELL_BREAK_RE = re.compile(r'[\t|;\n]')

#: A run of digits; anything that is not a digit.
_DIGIT_RUN_RE = re.compile(r'\d+')
_NOT_A_DIGIT_RE = re.compile(r'\D')


def _own_record_line(entry: Mapping[str, Any]) -> str:
    """The CV's own line for the one record `entry` stands for: its text,
    or for the last of stage 4's records its own line (`fallback_text`).
    '' when that record has no line of its own (`OWN_TEXT_KEY` None): its
    text is then every sibling's line too, and a line built from its
    fields is not the CV's words."""
    marker = entry.get(LAST_STAGE4_RECORD)
    if isinstance(marker, Mapping) and marker.get(OWN_TEXT_KEY) is None:
        return ''
    return fallback_text(entry)


def _labelled_name(raw: str) -> str:
    """A labelled name cut where it ends (`_N2_NAME_STOP_RE`), trailing
    punctuation and an unopened ")" stripped; '' when no capitalised word
    (`_N2_NAME_WORD_RE`) is left."""
    name = _N2_NAME_STOP_RE.split(raw, maxsplit=1)[0].strip(_N2_NAME_TRIM)
    if name.endswith(')') and '(' not in name:
        name = name[:-1].strip(_N2_NAME_TRIM)
    return name if any(word[0].isupper() for word in _N2_NAME_WORD_RE.findall(name)) else ''


def _n2_labelled_people(text: str) -> list[tuple[str, str]]:
    """(phrase, name) for each person `text` names under a label the CV
    writes, the phrase in the CV's own words: "PI: <name>",
    "Primary Mentor to <name>". Label-colon names come first."""
    people = []
    for match in _N2_PERSON_LABEL_RE.finditer(text):
        name = _labelled_name(match.group('name'))
        if name:
            label = ' '.join(match.group('label').split())
            people.append((f"{label}: {name}", name))
    for match in _N2_MENTOR_TO_RE.finditer(text):
        name = match.group('name').strip(' .,')
        label = ' '.join(match.group('label').split())
        people.append((f"{label} {match.group('to')} {name}", name))
    return people


def _role_with_labelled_people(role: str, text: str, shown: str) -> str:
    """The Award Source role parenthetical (#1710 residual 1): `role`, plus
    each person `text` names under a label the CV writes
    (`_n2_labelled_people`) whom `shown`, the table's other cells, does not
    already name, once each. The phrases replace `role` when they hold its
    every word ("PI: <name>, Postdoctoral Fellow" for "Postdoctoral Fellow")
    and follow it after "; " otherwise, so no word of the role is lost.

    N2's 3-row table has no trainee row, and before this a grant held for a
    trainee rendered with no trainee at all (UAURFU's 29 "Primary Mentor to
    <name>" grants, CTWLTR's "PI Name:" rows)."""
    shown_words = set(_outcome_words(shown))
    phrases: list[str] = []
    for phrase, name in _n2_labelled_people(text):
        name_words = set(_outcome_words(name))
        if name_words <= shown_words or any(name_words <= set(_outcome_words(p)) for p in phrases):
            continue
        phrases.append(phrase)
    people = _LIST_VALUE_SEPARATOR.join(phrases)
    if not people:
        return role
    if set(_outcome_words(role)) <= set(_outcome_words(people)):  # always so with no role
        return people
    return f"{role}{_LIST_VALUE_SEPARATOR}{people}"


def _amount_digits(amount: str) -> str:
    """The digits of `amount` before any cents: "60000" for "$60,000.50"."""
    return _NOT_A_DIGIT_RE.sub('', amount.split('.')[0])


def _n2_amount_label(line: str, digits: str) -> str:
    """The colon label `line` writes right before the amount whose digits
    are `digits`, in one cell (`_N2_AMOUNT_LABEL_RE`): "Total Grant Amount"
    for "Total Grant Amount: $60,000"; '' when it writes none."""
    for cell in _N2_CELL_BREAK_RE.split(line):
        for match in _N2_AMOUNT_LABEL_RE.finditer(cell):
            if _NOT_A_DIGIT_RE.sub('', match.group('amount')) == digits:
                return ' '.join(match.group('label').split())
    return ''


def _n2_award_phrases(fields: Mapping[str, Any], shown: str, line: str,
                      owner_name: str) -> list[str]:
    """What an N2 grant's Award Source adds for M2's `pi_name`,
    `total_funding` and `notes` (#1710), in that order, each only when it is
    not held already, so no value appears twice:

    - "PI: <pi_name>", unless it names the CV owner, `owner_name`
      (`_is_cv_owner`), whom the role already gives;
    - "<label>: <total>", the total as `_format_currency` writes it, under
      the label `line` (the grant's own line) writes right before it
      (`_n2_amount_label`), else `N2_TOTAL_AWARD_LABEL`;
    - with no `total_funding`, the amount `line` gives in a table row of its
      own (`_N2_AMOUNT_ROW_RE`), label and amount as written: "Amount: 25,000";
    - `notes` verbatim, however long.

    A name or a note is held when `shown` (the table's cells and the role
    parenthetical so far) or an earlier phrase holds every word of it; a
    total when its digits are a number `shown` writes."""
    phrases: list[str] = []

    def holds(value: str) -> bool:
        return set(_outcome_words(value)) <= set(_outcome_words(' '.join([shown, *phrases])))

    pi_name = _plain_text(fields.get(N2_PI_NAME_FIELD))
    if pi_name and not _is_cv_owner(pi_name, owner_name) and not holds(pi_name):
        phrases.append(f"{N2_PI_LABEL}: {pi_name}")
    total = _format_currency(fields.get(N2_TOTAL_FUNDING_FIELD))
    digits = _amount_digits(total)
    shown_numbers = _DIGIT_RUN_RE.findall(shown.replace(',', ''))
    if total and digits not in shown_numbers:
        phrases.append(f"{_n2_amount_label(line, digits) or N2_TOTAL_AWARD_LABEL}: {total}")
    amount_row = None if total else _N2_AMOUNT_ROW_RE.search(line)
    if amount_row and _amount_digits(amount_row.group('amount')) not in shown_numbers:
        phrases.append(f"{' '.join(amount_row.group('label').split())}: {amount_row.group('amount')}")
    notes = _plain_text(fields.get(N2_NOTES_FIELD))
    if notes and not holds(notes):
        phrases.append(notes)
    return phrases


def _training_grant_rows(fields: Mapping[str, Any],
                         source_text: str = '',
                         record_line: str | None = None,
                         owner_name: str = '') -> list[tuple[str, str]]:
    """The three (label, value) rows of an N2 training-grant table, same
    labels as the template's own placeholder table (#529).

    N2's live extraction schema (config-merged, `field_schemas_v1.1.json`)
    has no `title`/`pi_role` keys the way M2A/B/C do -- the real keys are
    `grant_title` and `role` -- so this does not share `research_support.py`'s
    `_create_grant_table` field reads; it is a smaller, N2-specific set.
    The role has no row of its own in the template's 3-row table, so it is
    folded into Award Source as a parenthetical -- the instruction line asks
    for PI-vs-Mentor, and this is the only cell that can carry it (judgement
    call, see the PR description).

    Duration calls `format_date_range` directly (not the `self`-bound
    `_format_grant_duration` research_support.py's grant table uses) so this
    stays a pure, document-free function, with the same `source_text`, the
    entry's text (#1710): a start with no end is that year alone unless the
    text leaves it open (class 13), and a grant with no dates gets the length
    its text states (`with_duration_span`, #2094). Only `_format_grant_duration`'s
    `date` fallback is missing: N2's schema has no `date` key.

    The role parenthetical also names the person the grant's own line
    labels (`_role_with_labelled_people`, #1710), read from `record_line`,
    the line of the one record the entry stands for (`_own_record_line`),
    else from `source_text`, and then M2's PI, total and notes when stage 4
    gives them (`_n2_award_phrases`), never the CV owner, `owner_name`, as PI.
    """
    agency = str(fields.get('agency') or '').strip()
    grant_number = str(fields.get('grant_number') or '').strip()
    role = str(fields.get('role') or '').strip()

    award_source = agency
    if grant_number and grant_number.casefold() not in award_source.casefold():
        award_source = f"{award_source} ({grant_number})" if award_source else grant_number

    title = (str(fields.get('grant_title') or '').strip()
             or str(fields.get('title') or '').strip()
             or str(fields.get('text') or '').strip())

    start = str(fields.get('start_date') or '').strip()
    end = str(fields.get('end_date') or '').strip()
    duration = with_duration_span(format_date_range(start, end, _N2_CODE, source_text),
                                  fields, source_text)

    people_line = source_text if record_line is None else record_line
    role = _role_with_labelled_people(role, people_line, f"{award_source} {role} {title}")
    extra = _n2_award_phrases(fields, f"{award_source} {role} {title} {duration}",
                              people_line, owner_name)
    role = _LIST_VALUE_SEPARATOR.join(part for part in (role, *extra) if part)
    if role:
        award_source = f"{award_source} ({role})" if award_source else f"({role})"

    return [
        ('Award Source (funding agency, type of grant):', award_source),
        ('Project title:', title),
        ('Duration of support (mm/yyyy-mm/yyyy):', duration),
    ]


def _looks_like_training_grant_table(table: Table) -> bool:
    """True when `table`'s header row looks like N2's own placeholder --
    row 0, cell 0 reading "Award Source (funding agency, type of grant):".

    `_first_table_after`'s forward scan (used by `_remove_template_table_after`
    for N3A/N3B) has no awareness of what table it lands on, and a
    pre-existing, out-of-scope cascade in `research_support.py` (issue #836:
    `_fill_research_support`'s "Past (Completed) Funding"/"Pending
    Funding" buckets, whose own unbounded `_find_table_after_paragraph`
    scan finds no table in their own template section and instead walks
    into MENTORING's) already removes this exact table on every real
    render, before `_fill_mentoring` ever runs. So the table N2's own scan
    finds is, in practice, always some LATER, unrelated section's
    placeholder -- removing it unconditionally would extend that cascade
    one link further. Same defensive shape check `_looks_like_leadership_table`
    (leadership.py) uses for the same reason (#664 item 2).
    """
    if not table.rows:
        return False
    header_cells = table.rows[0].cells
    if not header_cells:
        return False
    return 'award source' in header_cells[0].text.strip().lower()


def _training_grant_is_sparse(fields: Mapping[str, Any]) -> bool:
    """True when an N2 entry has nothing a table would show: no title (by
    any of the three precedence keys), no agency, no grant number. Renders
    as a plain line instead -- the table path is N2's only route out of the
    Appendix, so a sparse entry must not be dropped (#529)."""
    return not (
        fields.get('grant_title') or fields.get('title') or fields.get('text')
        or fields.get('agency') or fields.get('grant_number')
    )


def _names_a_funder(fields: Mapping[str, Any], line_words: set[str]) -> bool:
    """True when an N2 entry's agency is a funder: any agency, except one
    that is the entry's whole line and comes with no title -- an institution
    sub-heading the CV lists its programs under, not who paid."""
    agency = _text(fields.get('agency')).strip()
    if not agency:
        return False
    has_title = fields.get('grant_title') or fields.get('title')
    return bool(has_title) or set(_outcome_words(agency)) != line_words


def _training_grant_is_not_grant_shaped(fields: Mapping[str, Any], line: str) -> bool:
    """True when an N2 entry is not a grant (#1710 residual 4): no grant
    number, no grant word (`_N2_GRANT_WORD_RE`) in its title, agency or own
    `line`, and no funder (`_names_a_funder`). WZSMUO's graduate programs
    and research centres, eight of them, each rendered as a
    3-row grant table with one cell filled; they take the plain-line route
    sparse entries take, a sibling of `_training_grant_is_sparse`, whose
    contract is unchanged. Only when the line holds every word the table's
    fields would have shown, so the line route drops nothing; never with no
    line (`_own_record_line` ''). A dated entry keeps its table: it fills the
    title and the duration, and a training program the CV wrote into the
    template's own labels ("Project title: ... Duration of support: ...")
    reads as those labels on a line. The cells are read without M2's PI,
    total and notes (`N2_AWARD_PHRASE_FIELDS`), whose labels ("PI:", "Total
    award:") are not the line's words, so this route is the one it was
    before the table showed them (#1710)."""
    line_words = set(_outcome_words(line))
    if not line_words or _text(fields.get('grant_number')).strip():
        return False
    probe = ' '.join([*(_text(fields.get(key)) for key in _N2_GRANT_WORD_FIELDS), line])
    if _N2_GRANT_WORD_RE.search(probe) or _names_a_funder(fields, line_words):
        return False
    table_fields = {key: value for key, value in fields.items() if key not in N2_AWARD_PHRASE_FIELDS}
    (_, award_source), (_, title), (_, duration) = _training_grant_rows(table_fields)
    if duration:
        return False
    return set(_outcome_words(f"{award_source} {title}")) <= line_words


def _program_leadership_line(fields: Mapping[str, Any], text: str) -> str:
    """One N1 line: the entry's own `text`, stripped, rendered verbatim.

    Rounds 1-2 assembled the line from role/program_name/institution/dates,
    which silently shortened any entry where stage 4 extracted only SOME of
    those fields -- a role-only entry rendered as one word even though its
    source line said more. N1's template slot is a free-text line ("Describe
    activity; include dates"), not a table, exactly like the N4 outcome
    lines one heading down already render `text` verbatim, so this does the
    same (#529 round 3): no field assembly when there is text to use as-is.

    Falls back to the non-empty role/program_name/institution/date-range
    fields joined with ', ' ONLY when `text` itself is empty or missing --
    the sole remaining use of `extracted_fields` here, kept so a stage-4
    record with fields but no narrative `text` still renders a line instead
    of being silently dropped.
    """
    stripped = (text or '').strip()
    if stripped:
        return stripped

    role = str(fields.get('role') or '').strip()
    program_name = str(fields.get('program_name') or '').strip()
    institution = str(fields.get('institution') or '').strip()
    start = str(fields.get('start_date') or '').strip()
    end = str(fields.get('end_date') or '').strip()
    date_range = format_date_range(start, end, 'N1') if (start or end) else ''

    return ', '.join(
        part for part in (role, program_name, institution, date_range) if part)


# An N4 outcome line rebuilt from its stage-4 fields, in the source table's
# column order (date, outcome, project, mentee) and joined the way
# `_clean_inline_tabs` joins a table row's cells (#1434).
_OUTCOME_PART_SEPARATOR = ' — '
_OUTCOME_REQUIRED_FIELDS = ('output_type', 'mentee_name')
_OUTCOME_TITLE_FIELD = 'title'
_OUTCOME_DATE_FIELD = 'date'
_OUTCOME_CODE = 'N4'

# A content word for comparing an outcome line with its fields: a run of
# letters or digits, case-folded, so punctuation and the separators the
# reader or this module adds never count as a difference.
_OUTCOME_WORD_RE = re.compile(r'[^\W_]+', re.UNICODE)


def _outcome_words(text: str) -> list[str]:
    """`text` reduced to its case-folded content words, in order."""
    return _OUTCOME_WORD_RE.findall(str(text or '').casefold())


def _is_contiguous_in(words: Sequence[str], source: Sequence[str]) -> bool:
    """True when `words` occurs in `source` as one unbroken run."""
    span = len(words)
    return any(source[i:i + span] == words for i in range(len(source) - span + 1))


def _outcome_date(fields: Mapping[str, Any]) -> str:
    """The outcome's date as stage 4 wrote it, or its start/end range."""
    date = _plain_text(fields.get(_OUTCOME_DATE_FIELD))
    if date:
        return date
    start = _plain_text(fields.get('start_date'))
    end = _plain_text(fields.get('end_date'))
    return format_date_range(start, end, _OUTCOME_CODE) if (start or end) else ''


def _outcome_line_from_fields(entry: Mapping[str, Any]) -> str | None:
    """The N4 line rebuilt from stage-4 fields, or None to render the text.

    A source table whose cells wrap over several lines reaches stage 2 with
    the cells' lines interleaved ("2021 Travel Award Spray drying of Jane Roe
    <TAB>Grant protein<TAB>formulations"), and the verbatim text reads as
    word salad, while stage 4 untangled the columns correctly (#1434). The
    fields replace the text only when they say EXACTLY what the text says --
    the same content words, the same number of times -- and at least one
    field's words are scattered in the text rather than in one run. So a
    partial extraction (a word the fields lost), a placeholder ("Not
    specified") or a normalised value (a date rewritten) keeps the text, and
    a line that already reads in order is left as written.
    """
    if not _is_mentoring_outcome(entry):
        return None
    fields = entry.get('extracted_fields') or {}
    output_type, mentee = (_plain_text(fields.get(key)) for key in _OUTCOME_REQUIRED_FIELDS)
    if not (output_type and mentee):
        return None
    parts = [part for part in (_outcome_date(fields), output_type,
                               _plain_text(fields.get(_OUTCOME_TITLE_FIELD)), mentee)
             if part]
    source = _outcome_words(entry.get('text') or '')
    if sorted(_outcome_words(' '.join(parts))) != sorted(source):
        return None
    if all(_is_contiguous_in(_outcome_words(part), source) for part in parts):
        return None
    return _OUTCOME_PART_SEPARATOR.join(parts)


# #1251: under a students or mentees heading a CV often names the mentee once,
# on an N3A/N3B line ("<Name> (<role>):"), then lists that
# mentee's awards on the lines below it, none of which names anyone. Stage 3b
# codes those lines N4 (stage3b/header_pin.py); rendered as written they say
# nothing about whose award each one is. An N4 line that names no mentee takes
# the name of the N3A/N3B entry it follows under the same heading path, with
# only other such N4 lines in between. Anything else in between -- another
# heading, another code, an N4 that names its own mentee -- leaves the line as
# written, and so does an N3A/N3B entry that is one item of a list of mentees
# (the entry before it under the heading is N3A/N3B too): a footnote or a
# summary after a list belongs to no single line of it.
#
# The name is written as a tracked insertion: it is not in the source line, so
# a reviewer sees CViche added it and can reject it, and the passes that ask
# whether some other entry's text already renders (`_rendered_output_lines`,
# which reads no w:ins by default) do not count it -- otherwise a grant whose
# own prose says "award to <mentee>" stops being offered as a sub-point
# (EHGXAL, 3 grant rows, in the corpus A/B of this change).
OUTCOME_MENTEE_KEY = 'outcome_mentee_name'
OUTCOME_MENTEE_AUTHOR = 'CViche: mentee named on the line above'
OUTCOME_MENTEE_CHECK = 'outcome_mentee_inherited'
_MENTEE_CODES = frozenset({'N3A', 'N3B'})


def _heading_path(entry: Mapping[str, Any]) -> tuple[str, ...]:
    """The entry's stage-2 heading path, the key its siblings share."""
    return tuple(str(heading) for heading in entry.get('hierarchy') or ())


def _mentee_name(entry: Mapping[str, Any]) -> str:
    """The mentee stage 4 named on this entry, or ''."""
    fields = entry.get('extracted_fields') or {}
    return _plain_text(fields.get('name')) or _plain_text(fields.get('mentee_name'))


# #1702 (YIXQFB 2590, NECRGC): an award named after a person ("<program>
# <person> Scholar Award") on a mentee row's continuation became a Past Mentees
# table for that person -- stage 4 took the honoree as `mentee_name`. A mentee
# name whose every occurrence in the entry text is directly followed by one of
# these nouns is the award's name, not the mentee's. "Fellow" is left out on
# purpose: "<name>, Fellow" is a mentee's level.
_AWARD_TITLE_NOUN_RE = re.compile(
    r'\s+(?:Scholars?(?:hip)?|Awards?|Fellowships?|Prizes?|Lectures?(?:hip)?|Medals?)\b',
    re.IGNORECASE)
AWARD_TITLE_MENTEE_CHECK = 'mentee_name_from_award_title'


def _mentee_name_is_award_title(entry: Mapping[str, Any]) -> bool:
    """True when the entry's mentee name occurs in its text, and every
    occurrence is directly followed by an award noun (`_AWARD_TITLE_NOUN_RE`).
    A name the text never spells out is left alone: stage 4 may have
    reordered it, and the text has nothing to say against it."""
    name = _mentee_name(entry)
    if not name:
        return False
    name_re = re.compile(r'(?<!\w)' + r'\s+'.join(map(re.escape, name.split())) + r'(?!\w)',
                         re.IGNORECASE)
    text = _text(entry.get('text'))
    ends = [match.end() for match in name_re.finditer(text)]
    return bool(ends) and all(_AWARD_TITLE_NOUN_RE.match(text, end) for end in ends)


def award_title_mentee_warning(entry: Mapping[str, Any]) -> dict[str, Any]:
    """The WARN render-warnings record for a mentee row refused by
    `_mentee_name_is_award_title` and listed in the Appendix. The element
    index only, never entry text."""
    element_idx = entry.get('element_idx_start', '?')
    code = entry.get('taxonomy_code', '?')
    return {
        'check': AWARD_TITLE_MENTEE_CHECK,
        'code': code,
        'section': 'mentoring',
        'message': (f"{code}: entry at element {element_idx} names its mentee only "
                    "inside an award title; listed in the Appendix, not as a mentee table"),
        'evidence': [f"element_idx_start={element_idx}"],
        'severity': 'WARN',
    }


def _without_mentee_name(entry: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of `entry` whose extracted fields name no mentee; the input is
    left as it was."""
    fields = {key: value for key, value in (entry.get('extracted_fields') or {}).items()
              if key not in ('name', 'mentee_name')}
    return {**entry, 'extracted_fields': fields}


def _outcome_mentee_anchor(coded: Sequence[tuple[Mapping[str, Any], str]],
                           index: int) -> int | None:
    """Where in `coded` (document order, each entry with the code it is
    grouped under) the N3A/N3B entry naming the mentee of the N4 entry at
    `index` is, or None when the line names its own mentee or has no
    unambiguous one (see the comment above)."""
    entry, code = coded[index]
    if code != _OUTCOME_CODE or _mentee_name(entry):
        return None
    heading = _heading_path(entry)

    def under_heading(position: int) -> bool:
        return _heading_path(coded[position][0]) == heading

    position = index - 1
    while (position >= 0 and under_heading(position) and coded[position][1] == _OUTCOME_CODE
           and not _mentee_name(coded[position][0])):
        position -= 1
    if (position < 0 or not under_heading(position)
            or coded[position][1] not in _MENTEE_CODES or not _mentee_name(coded[position][0])):
        return None
    if position > 0 and under_heading(position - 1) and coded[position - 1][1] in _MENTEE_CODES:
        return None
    return position


def annotate_outcome_mentees(
        coded: Sequence[tuple[dict[str, Any], str]]) -> list[tuple[object, object]]:
    """Write the inherited mentee onto each N4 entry `_outcome_mentee_anchor`
    finds one for, under `OUTCOME_MENTEE_KEY`; return (N4 element_idx_start,
    mentee element_idx_start) per entry written, for the render warnings."""
    inherited: list[tuple[object, object]] = []
    for index, (entry, _code) in enumerate(coded):
        anchor = _outcome_mentee_anchor(coded, index)
        if anchor is not None:
            mentee = coded[anchor][0]
            entry[OUTCOME_MENTEE_KEY] = _mentee_name(mentee)
            inherited.append((entry.get('element_idx_start'), mentee.get('element_idx_start')))
    return inherited


def outcome_mentee_warnings(inherited: Sequence[tuple[object, object]]) -> list[dict[str, Any]]:
    """One INFO render-warnings record naming each N4 entry that took its
    mentee from the line above, by element_idx_start only (never CV text);
    none when no entry did."""
    if not inherited:
        return []
    return [{
        'check': OUTCOME_MENTEE_CHECK,
        'code': _OUTCOME_CODE,
        'section': None,
        'message': (f"{_OUTCOME_CODE} line with no mentee took the N3A/N3B mentee above it: "
                    f"{len(inherited)} entr{'y' if len(inherited) == 1 else 'ies'}"),
        'evidence': [f"element_idx_start {outcome} <- {mentee}" for outcome, mentee in inherited],
        'severity': 'INFO',
    }]


def _outcome_mentee_suffix(text: str, entry: Mapping[str, Any]) -> str:
    """What to append to the outcome line `text` for the mentee
    `annotate_outcome_mentees` gave the entry, in the line's last (mentee)
    slot: '' when there is none or the text already names that mentee."""
    mentee = _plain_text(entry.get(OUTCOME_MENTEE_KEY))
    if not (text and mentee) or _contains_words(text, mentee):
        return ''
    return f"{_OUTCOME_PART_SEPARATOR}{mentee}"


def _partition_mentoring_entries(
    entries_by_code: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    current_year: int,
) -> MentoringPartition:
    """Decide the whole of section N without touching a document.

    Order matters: the ongoing-mentorship reshuffle runs first because it keys
    off dates a summary never has, so the mentee/summary split cannot change
    its outcome; the N4 reclaim runs last because `_is_mentoring_outcome`
    matches entries the mismatch-corrector rewrote to N3A, which only the
    summary split has isolated by then. The reshuffle runs both ways, each
    on the entries stage 3b coded: an N3B entry the source leaves open moves
    to Current, an N3A entry that ended before `current_year` moves to Past.
    """
    n3a_coded = list(entries_by_code.get('N3A', []))
    n3b_coded = list(entries_by_code.get('N3B', []))
    n4_entries = list(entries_by_code.get('N4', []))

    moved = [entry for entry in n3b_coded if _entry_is_ongoing(entry)]
    ended = [entry for entry in n3a_coded if _n3a_entry_has_ended(entry, current_year)]
    n3a_entries = [entry for entry in n3a_coded
                   if not _n3a_entry_has_ended(entry, current_year)] + moved
    n3b_entries = [entry for entry in n3b_coded if not _entry_is_ongoing(entry)] + ended

    # A mentee named only inside an award title is no mentee (#1702).
    refused = tuple(e for e in n3a_entries + n3b_entries if _mentee_name_is_award_title(e))
    n3a_entries = [e for e in n3a_entries if not any(e is r for r in refused)]
    n3b_entries = [e for e in n3b_entries if not any(e is r for r in refused)]

    # Aggregate summaries (no mentee named) get a line, not a table.
    n3a_summaries = [e for e in n3a_entries if not _is_mentee_record(e)]
    n3b_summaries = [e for e in n3b_entries if not _is_mentee_record(e)]
    n3a_entries = [e for e in n3a_entries if _is_mentee_record(e)]
    n3b_entries = [e for e in n3b_entries if _is_mentee_record(e)]

    # Outcome narrative arrives disguised as a current mentee (see
    # _is_mentoring_outcome). Reclaim it for the section header rather than
    # "Current Mentees:", where it does not belong.
    n4_entries += [e for e in n3a_summaries + n3b_summaries
                   if _is_mentoring_outcome(e)]
    n3a_summaries = [e for e in n3a_summaries if not _is_mentoring_outcome(e)]
    n3b_summaries = [e for e in n3b_summaries if not _is_mentoring_outcome(e)]

    return MentoringPartition(
        current=tuple(n3a_entries),
        past=tuple(n3b_entries),
        current_summaries=tuple(n3a_summaries),
        past_summaries=tuple(n3b_summaries),
        outcomes=tuple(n4_entries),
        moved_to_current=len(moved),
        moved_to_past=len(ended),
        refused=refused,
    )


def _contains_words(text: str, words: str) -> bool:
    """True when `words` appears in `text` as whole words, ignoring case:
    "Fellow" is in "Transplant Fellow", "Postdoc" is not in "Postdoctoral
    advisor" -- there the level is a different word, so it is no part of
    what `text` already says."""
    return re.search(rf'(?<!\w){re.escape(words)}(?!\w)', text, re.IGNORECASE) is not None


# Off-schema keys stage 4 puts a mentee's institution and advisor under
# (EBYSBC E14: HFAJCC-09 `advisor`/`advisors`, ZCTARO-07 `institution`).
# No other row reads them, so each joins Site/Position, in this order, with
# the label the advisor keys get; the same block's other rows carry
# "Advisor: <name>" inside `site_position` itself.
_SITE_EXTRA_KEYS: tuple[tuple[str, str], ...] = (
    ('institution', ''),
    ('advisor', 'Advisor: '),
    ('advisors', 'Advisors: '),
)
_SITE_PART_SEPARATOR = ', '
_LIST_VALUE_SEPARATOR = '; '


def _plain_text(value: object) -> str:
    """A string field, or a list of strings joined, stripped; '' for
    anything else (a dict is no cell value)."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        return _LIST_VALUE_SEPARATOR.join(
            v.strip() for v in value if isinstance(v, str) and v.strip())
    return ''


# Off-schema key stage 4 puts a past mentee's accomplishment under ("First
# authored an abstract"). No row read it, so the Project/Accomplishments cell
# of 8 of the pilot JNATFN CV's 12 N3B entries was blank (#1245). It joins that
# cell after the project, as its own line.
_MENTEE_OUTCOME_KEY = 'outcome'


def _with_folded_lines(project: str, lines: Sequence[str]) -> str:
    """`project` with each line of a record folded into this mentee's table
    (`fan_out.FOLDED_MENTEE_LINES_KEY`, #2067) after it, as the CV writes
    the line, one per line, in order; a line the cell already holds is not
    repeated."""
    for line in lines:
        if line.casefold() not in project.casefold():
            project = f"{project}\n{line}" if project else line
    return project


# A US visa category ("J-1 Research Scholar", "H-1B"), which stage 4 sometimes
# files as a mentee's `funding_source` (WFOZBS, 3 mentees). It is the mentee's
# status, not an award, so it joins Site/Position instead of printing as
# "Awards:" (#1715 WFOZBS-09). M-1 is left out on purpose: "M-1 summer
# externships" (web181) is a first-year medical student, not a visa.
_VISA_CATEGORY_RE = re.compile(r'(?<!\w)(?:[JFO]-?1|H-?1B)(?!\w)', re.IGNORECASE)


def _visa_status(fields: Mapping[str, Any]) -> str:
    """The mentee's `funding_source` when it names a visa category, else ''."""
    funding = _plain_text(fields.get('funding_source'))
    return funding if _VISA_CATEGORY_RE.search(funding) else ''


def _mentee_awards(fields: Mapping[str, Any]) -> str:
    """What the mentee won: `awards`, else a `funding_source` that is not a
    visa category (`_visa_status`)."""
    if fields.get('awards'):
        return _text(fields.get('awards')).strip()
    return '' if _visa_status(fields) else _text(fields.get('funding_source')).strip()


def _with_site_extras(site_position: str, fields: Mapping[str, Any]) -> str:
    """`site_position` with the mentee's institution and advisor appended
    when stage 4 kept them under off-schema keys (`_SITE_EXTRA_KEYS`), then
    a visa category stage 4 filed as funding (`_visa_status`). A value
    Site/Position already holds as whole words is not repeated."""
    parts = [site_position] if site_position else []
    extras = [(_plain_text(fields.get(key)), label) for key, label in _SITE_EXTRA_KEYS]
    for value, label in [*extras, (_visa_status(fields), '')]:
        if value and not _contains_words(site_position, value):
            parts.append(f"{label}{value}")
    return _SITE_PART_SEPARATOR.join(parts)


def _source_row_value(pattern: re.Pattern[str], text: str) -> str:
    """The value of a template "<label> | <value>" row in the entry's source
    text, or '' when the row is absent or holds a non-value (N/A, a label)."""
    match = pattern.search(text)
    if match and not _NOT_A_SUPERVISION_VALUE_RE.search(match.group(1)):
        return match.group(1).strip()
    return ''


def _mentee_row(row: str, text: str) -> str:
    """What the CV wrote in its own "Project/Accomplishments" (`project`) or
    "Goals/expected Outcomes" (`goals`) row, whole, up to the next row label.

    '' when the text has no such row, the row is blank, N/A or only a label
    again, or the text holds the label twice: two mentees fused into one
    entry, and nothing says which row is this one's. A tab inside the value
    is a PDF's line wrap, so it becomes a space.
    """
    labels = list(_MENTEE_ROW_LABEL_RE.finditer(text))
    found = [n for n, label in enumerate(labels) if label.group(row)]
    if len(found) != 1:
        return ''
    end = labels[found[0] + 1].start() if found[0] + 1 < len(labels) else len(text)
    value = text[labels[found[0]].end():end].lstrip(_ROW_LABEL_TAIL).rstrip(' |\t\n')
    if _NOT_A_SUPERVISION_VALUE_RE.search(value) or _MENTEE_ROW_LABEL_RE.match(value):
        return ''
    return re.sub(r' *\t\s*', ' ', value)


def _extracted_project(fields: Mapping[str, Any]) -> str:
    """Project/Accomplishments from what stage 4 extracted, for a CV without
    the template's own row: the project, a past mentee's `outcome`, the
    awards, then an N3 entry's `narrative`. A value the cell already holds is
    not repeated."""
    project = _text(fields.get('research_focus') or fields.get('dissertation_title')
                    or fields.get('thesis_title'))
    outcome = _plain_text(fields.get(_MENTEE_OUTCOME_KEY))
    if outcome and outcome.casefold() not in project.casefold():
        project = f"{project}\n{outcome}" if project else outcome
    mentee_awards = _mentee_awards(fields)
    if mentee_awards and mentee_awards.casefold() not in project.casefold():
        project = f"{project}\nAwards: {mentee_awards}" if project else f"Awards: {mentee_awards}"
    narrative = _text(fields.get('narrative')).strip()
    if narrative and narrative.casefold() not in project.casefold():
        project = f"{project}\n{narrative}" if project else narrative
    return project


def _source_supervision_type(text: str) -> str:
    """The Type of Supervision value the entry's own source text states, or ''."""
    for pattern in _SUPERVISION_SOURCE_RES:
        match = pattern.search(text)
        if match and not _NOT_A_SUPERVISION_VALUE_RE.search(match.group(1)):
            return match.group(1).strip()
    return ''


#: The dotted degrees ("Ph.D.", "Ph D", "M.S.", "M.A.", "M.Sc.", "M.S.P.H."),
#: one of the ways a source line states a level (`_LINE_STATES_A_LEVEL_RE`).
_DOTTED_DEGREE_RE = re.compile(
    r'(?<![a-z])(?:ph\. ?d|ph d|m\.[sa]\.?(?:[a-z]{1,2}\.?)*)(?![a-z])', re.I)


#: What the CV itself says about a mentee outside any labelled field (#2155,
#: #985): a mentor-role phrase written as a cell or line of its own, and the
#: sub-headings the mentee is listed under. Stage 4 extracts neither -- the
#: N3A/N3B schema has no supervision field and its prompt sees only the
#: entry's own text -- so Type of Supervision printed a guess from the level
#: (a resident whose line ends "Research mentor" printed "Clinical") or
#: nothing, and a level stated only by a sub-heading printed nowhere.
_SUPERVISION_CATEGORY_RE = re.compile(r'(?<![a-z])(?:research|clinical)(?![a-z])', re.I)

#: The cells of a source line: stage 2 joins a table row's cells with tabs,
#: pipes or newlines, and a tab-stop layout arrives as runs of spaces.
_SOURCE_CELL_SPLIT_RE = re.compile(r'[\t\n|]| {2,}')
_ROLE_CELL_EDGE_CHARS = ' .;,()'
_ROLE_NOUN = r'(?:mentor|advis[oe]r|supervisor|preceptor)'
_ROLE_QUALIFIER = (r"(?:research|clinical|thesis|dissertation|doctoral|master[’']?s"
                   r"|primary|major)")
_ROLE_TERM = (
    rf'(?:{_ROLE_QUALIFIER}\s+)*(?:co\s?[-–]?\s?)?{_ROLE_NOUN}'
    rf'(?:\s+for\s+(?:the\s+)?(?:{_ROLE_QUALIFIER}\s+)*(?:thesis|dissertation|research))?')
#: A cell that is ONLY a mentor-role phrase ("Research mentor", "Clinical
#: supervisor and thesis advisor", "Co-advisor for thesis"), from a closed
#: vocabulary so a name, a program or a sentence that mentions a mentor is
#: never taken for one.
_UNLABELLED_ROLE_RE = re.compile(rf'{_ROLE_TERM}(?:\s*(?:,|/|&|and)\s*{_ROLE_TERM})*', re.I)
#: ...and that says what was supervised. A bare "Mentor" or "Advisor" cell
#: states no type of supervision and is left alone.
_ROLE_SUBJECT_RE = re.compile(r'research|clinical|thesis|dissertation', re.I)

#: "Exam", "exams" or any "examin..." word, at a word start: "Example" is not one.
_EXAMINATION = r'(?<![a-z])exam(?:in|s?(?![a-z]))'
#: A heading that lists committee or examination service, not mentees
#: ("Thesis Committees", "Comprehensive Exams of Doctoral Students"). Whether
#: its rows are mentees at all is an open owner question (#2155), so nothing
#: is read from it or from the headings above it.
_COMMITTEE_HEADING_RE = re.compile(rf'committee|{_EXAMINATION}', re.I)

_HEADING_ENUMERATOR = r'(?:(?:[A-Z]|\d{1,2}|[IVX]{1,4})[.)]\s+)?'
_HEADING_WORD = r"[^\W\d_][\w.'’-]*\s+"
_LEVEL_HEAD = r'(?:students?|fellows?|residents?|interns?|faculty|post-?\s?docs?)'
_LEVEL_NOUN = (rf'(?:{_LEVEL_HEAD}|undergraduates?|undergrads?'
               r'|post-?\s?doctoral|pre-?\s?doctoral|ph\.?\s?d\.?)')

#: A heading states a trainee level or a supervision category only when
#: EVERY word of it is in this closed vocabulary and the words come in one
#: of the orders `_LEVEL_HEADING_RE` and `_CATEGORY_HEADING_RE` allow
#: (#2155). Two rounds of naming the shapes that must not be read each left
#: a gap ("Non-research Advisees", then "Teaching and Research Supervision",
#: "Mentees excluding research trainees", "Faculty Advisor"), so the rule
#: names what may be read instead: any other word makes the heading state
#: nothing. That includes the plural role nouns: a "Research Mentors"
#: heading usually lists the owner's own mentors. Each class has a
#: one-letter code; a heading is matched as the string of its words' codes.
#: Words are compared casefolded, without dots, apostrophes or hyphens
#: ("Ph.D." is "phd", "Master's" is "masters").
_HEADING_VOCABULARY: Mapping[str, frozenset[str]] = {
    # status of the list
    's': frozenset({'current', 'past', 'previous', 'former', 'present', 'completed', 'ongoing'}),
    # the two supervision categories the template knows
    'c': frozenset({'research', 'clinical'}),
    # a trainee: the head of a level phrase
    'l': frozenset({'student', 'students', 'fellow', 'fellows', 'resident', 'residents',
                    'intern', 'interns', 'postdoc', 'postdocs'}),
    # ...faculty apart: "Faculty Advisor" is the owner's role, not a level
    'f': frozenset({'faculty'}),
    # a level by itself, or a qualifier of a head ("Postdoctoral Fellows")
    'a': frozenset({'undergraduate', 'undergraduates', 'undergrad', 'undergrads',
                    'postdoctoral', 'predoctoral', 'phd'}),
    # a degree that qualifies a head alone or as "Master of <discipline>"
    'd': frozenset({'master', 'masters', 'doctor', 'doctors', 'bachelor', 'bachelors'}),
    # a qualifier of a head: a stage of training, or a discipline
    'q': frozenset({
        'graduate', 'postgraduate', 'doctoral', 'postresidency', 'medical', 'dental',
        'nursing', 'pharmacy', 'md', 'ms', 'msc', 'ma', 'mph', 'high', 'school', 'college',
        'junior', 'senior', 'summer', 'visiting', 'international', 'exchange', 'thesis',
        'honors', 'honours',
        'adult', 'pediatric', 'pediatrics', 'paediatric', 'neonatal', 'geriatric',
        'medicine', 'internal', 'family', 'emergency', 'surgery', 'surgical',
        'neurosurgery', 'neurology', 'cardiology', 'cardiothoracic', 'urology',
        'nephrology', 'oncology', 'hematology', 'gastroenterology', 'endocrinology',
        'pulmonology', 'rheumatology', 'dermatology', 'ophthalmology', 'otolaryngology',
        'orthopedic', 'orthopaedic', 'anesthesiology', 'radiology', 'pathology',
        'psychiatry', 'psychology', 'obstetrics', 'gynecology', 'immunology',
        'epidemiology', 'biostatistics', 'genetics', 'neuroscience', 'pharmacology',
        'toxicology', 'physiology', 'biology', 'chemistry', 'engineering', 'science',
        'sciences', 'public', 'health', 'occupational', 'physical', 'therapy',
        'rehabilitation', 'nutrition', 'critical', 'care', 'infectious', 'disease',
        'diseases', 'movement', 'disorder', 'disorders', 'sleep', 'pain', 'vascular',
        'transplant', 'trauma', 'imaging', 'ultrasound', 'endoscopy', 'endoscopic',
        'retina', 'retinal', 'vitreoretinal'}),
    # mentoring as an activity or its mentees: the only supervision words
    # that leave "faculty" before them a level ("Faculty Mentoring")
    'm': frozenset({'mentoring', 'mentorship', 'mentee', 'mentees'}),
    # ...and the others: "Faculty Advising" is advising BY the faculty member
    'n': frozenset({'supervision', 'advising', 'advisee', 'advisees', 'precepting'}),
    # ...as a participle, before or after the level ("Mentored faculty")
    'v': frozenset({'mentored', 'supervised', 'advised', 'trained', 'precepted'}),
    # ...as the owner's role
    'r': frozenset({'mentor', 'advisor', 'adviser', 'supervisor', 'preceptor'}),
    # the mentees of a category only ("Research Trainees", "Clinical Rotations")
    't': frozenset({'trainee', 'trainees', 'rotation', 'rotations'}),
    'j': frozenset({'and', '&'}),
    'k': frozenset({'/'}),
    'o': frozenset({'of'}),
    'p': frozenset({'for', 'to'}),
    'z': frozenset({':'}),
}
_HEADING_WORD_CODES = {word: code for code, words in _HEADING_VOCABULARY.items() for word in words}
#: The code of a word, digit or mark outside the vocabulary; no pattern has it.
_UNLISTED_WORD_CODE = 'x'
_HEADING_ENUMERATOR_RE = re.compile(_HEADING_ENUMERATOR, re.I)
#: One word of a heading: a dotted abbreviation with its dots ("Ph.D.",
#: "M.S."), a word with the apostrophes and hyphens inside it, or any other
#: single mark. A closing apostrophe is a mark: "Fellows' Publications" is
#: about something the fellows have, and no word of the vocabulary.
_HEADING_TOKEN_RE = re.compile(
    r"(?:[^\W\d_]\.){2,}|[^\W\d_]+(?:\.[^\W\d_]+)+\.?"
    r"|[^\W\d_](?:[\w'’\u2010-\u2015-]*\w)?|\S")
_WORD_MARKS = str.maketrans('', '', ".'’-\u2010\u2011\u2012\u2013\u2014\u2015")
_HEADING_CLOSING_MARKS = frozenset({'.', ':'})

_DEGREE_ABBREVIATION = (
    r'(?:Ph\.?D|M\.?D|M\.?S|M\.?Sc|M\.?A|M\.?P\.?H|Dr\.?P\.?H|O\.?T\.?D|MSOT|D\.?N\.?P'
    r'|D\.?D\.?S|D\.?M\.?D|D\.?P\.?T|Ed\.?D|Sc\.?D|M\.?B\.?A|M\.?H\.?A'
    r'|B\.?S|B\.?A|B\.?S\.?N|M\.?S\.?N)\.?')
_NAME_WORD = r"(?:[A-Z][\w.'’-]*,?|of|the|at|and|for|in|&)"
_INSTITUTION_NOUN = r'(?i:university|college|hospital|institute|school|center|centre|clinic|academy)'
#: What a closing parenthetical after an allowed heading may hold, and still
#: leave the heading stating what it states: an institution's name
#: (capitalised words around an institution noun), degree abbreviations, a
#: mentor-role phrase, a status, or a category word.
_HEADING_PARENTHETICAL_RE = re.compile(
    rf'(?:{_NAME_WORD}\s+)*{_INSTITUTION_NOUN},?(?:\s+{_NAME_WORD})*'
    rf'|{_DEGREE_ABBREVIATION}(?:\s*(?:,|/|and|&)\s*{_DEGREE_ABBREVIATION})*'
    rf'|(?i:(?:role\s*:\s*)?{_UNLABELLED_ROLE_RE.pattern})'
    r'|(?i:(?:degree|training)\s+(?:awarded|completed)|completed|current|past|former|ongoing)'
    r'|(?i:research|clinical)')
#: ...and what it may never hold: a word that takes something out of the
#: heading ("Fellows (Not Advised At This Institute)" would otherwise
#: pass as an institution's name).
_PARENTHETICAL_EXCLUSION_RE = re.compile(
    r'(?<![a-z])(?:not|no|non|except|excluding|without|other)(?![a-z])', re.I)
_CLOSING_PARENTHETICAL_RE = re.compile(r'\s*\(([^()]*)\)\s*[.:]?\s*$')

_STATUS_CODES = r's(?:[jk]?s)*'
_FACULTY_CODE = 'f'
#: A qualifier before a level head: one word, or "Master of <discipline>".
_QUALIFIER_CODES = r'(?:do[qa]+|[qacd])'
#: One trainee level: qualifiers, joined by nothing or "and", then one head
#: ("Postdoctoral Fellows", "Adult and Pediatric Cardiology Fellows",
#: "Master of Science Students"), or a level word alone ("Undergraduate").
_LEVEL_CODES = rf'(?:{_QUALIFIER_CODES}(?:j?{_QUALIFIER_CODES})*)?[lfa]'
#: A heading that names one trainee level and nothing else: an optional
#: "Mentor to" / "Advisor for", status words, the level, then at most a
#: supervision word with or without its category ("C. Post-doctoral
#: Fellows.", "Dental Student Research Mentor", "Master's Students
#: Advised"). After "faculty" only a participle or a mentoring word, with or
#: without its category, may follow: "Faculty Advisor", "Faculty Research
#: Mentor", "Faculty Advising" and "Faculty Clinical Supervision" are the
#: owner's role or activity, and state no level. Nor does a category word
#: joined by "and" to another kind of qualifier: "Research and Graduate
#: Student Supervision" names an activity beside a level, not one level.
_LEVEL_HEADING_RE = re.compile(
    rf'(?!.*(?:cj[^c]|[^c]jc))(?:r[poz])?(?:{_STATUS_CODES})?v?(?P<level>{_LEVEL_CODES})'
    rf'(?:c?m|v|(?<!{_FACULTY_CODE})c?[nvr])?')
#: A word of a level list before the category: "Doctoral/Postdoctoral
#: Research Mentorship", "Residents and Fellows Clinical Supervision".
_LEVEL_WORD_CODES = r'(?:do[qa]+|[qadlf])'
#: A heading that names the kind of supervision and nothing else: status
#: words, level words joined by nothing, "and" or a slash, then "research" or
#: "clinical" directly before one supervision word ("Past Research
#: Supervision", "RESEARCH TRAINEES", "Dental Student Research Mentor").
#: "Clinical Fellows" names a level, "Research Associates" a job and
#: "Teaching and Research Supervision" two activities, so none matches.
_CATEGORY_HEADING_RE = re.compile(
    rf'(?:{_STATUS_CODES})?(?P<levels>(?:{_LEVEL_WORD_CODES}(?:[jk]?{_LEVEL_WORD_CODES})*)?)'
    r'c(?:[mnt]|(?P<role>r))')
_STATUS_HEADING_RE = re.compile(_STATUS_CODES)
#: A line that speaks for itself about the mentee's level, or is committee
#: service: a level noun, a dotted degree, a dissertation, a committee or an
#: examination. The heading's level is then not added -- it is not needed,
#: or the heading is not this row's (a dissertation-committee line that
#: stage 1b left under an undergraduate heading).
_LINE_STATES_A_LEVEL_RE = re.compile(
    rf'(?<![a-z])(?:{_LEVEL_NOUN}(?![a-z])|dissertation)|committee|{_EXAMINATION}'
    rf'|{_DOTTED_DEGREE_RE.pattern}', re.I)
#: "Students" with no modifier ("STUDENT SUPERVISION", "Other Students") is
#: the section's name, not a level worth printing on every row.
_GENERIC_LEVELS = frozenset({'student', 'students'})
_ROLE_HEADING_MAX_MODIFIERS = 5
#: A heading that is the owner's role toward the mentees under it ("Faculty
#: Career Mentor", "Honors Thesis Advisor"): two to six words, none an award,
#: ending in the role noun. It prints only where Type of Supervision would
#: otherwise be blank.
_ROLE_HEADING_RE = re.compile(
    rf'{_HEADING_ENUMERATOR}(?P<role>(?:(?!awards?(?![a-z])){_HEADING_WORD})'
    rf'{{1,{_ROLE_HEADING_MAX_MODIFIERS}}}(?:co-?)?{_ROLE_NOUN})\s*[.:]?', re.I)
#: The entry key stage 4 stamps a T-coded sub-heading under (#1047,
#: `stage4/context_headings.py`); it sits below the hierarchy's leaf.
_CONTEXT_HEADING_KEY = 'context_heading'
#: Set on a mentee entry whose headings may not be its own
#: (`mark_interrupted_mentee_headings`); nothing is then read from them.
HEADINGS_INTERRUPTED_KEY = 'mentee_headings_interrupted'
#: The codes a mentee list is made of: its mentees and their outcome lines.
#: Any other code under the same headings is a line of another kind.
_MENTEE_LIST_CODES = frozenset({*_MENTEE_CODES, _OUTCOME_CODE})


def mark_interrupted_mentee_headings(coded: Sequence[tuple[dict[str, Any], str]]) -> None:
    """Mark each N3A/N3B entry that comes, in the source, after an entry of
    another kind filed under the same heading path, unless stage 4 stamped
    it with a context heading of its own.

    A sub-heading stage 1b did not make a hierarchy level is an entry of its
    own, coded as whatever it reads like, and the mentees after it keep the
    heading above: in the corpus an "Undergraduate ... Program" line coded
    as teaching sat inside a master's-students list, and an attendings row
    inside a fellows table. Those mentees are listed under the line that
    interrupts, not under the heading, so the heading says nothing reliable
    about them. `coded` is every entry with the code it is grouped under;
    order is read from the element indices, since recovered rows are
    appended out of place. An entry with no comparable index is treated as
    interrupting, or as interrupted."""
    first_other: dict[tuple[str, ...], tuple[float, ...]] = {}
    for entry, code in coded:
        if code not in _MENTEE_LIST_CODES:
            path, span = _heading_path(entry), source_placement(entry).span
            start = span[0] if span else ()
            if path not in first_other or start < first_other[path]:
                first_other[path] = start
    for entry, code in coded:
        earliest = first_other.get(_heading_path(entry))
        if code not in _MENTEE_CODES or earliest is None or entry.get(_CONTEXT_HEADING_KEY):
            continue
        span = source_placement(entry).span
        if span is None or span[0] > earliest:
            entry[HEADINGS_INTERRUPTED_KEY] = True


class _HeadingWords(NamedTuple):
    """A heading as its words' class codes (`_HEADING_VOCABULARY`), with each
    word's place in `text`."""
    text: str
    codes: str
    spans: tuple[tuple[int, int], ...]


def _heading_words(heading: str) -> _HeadingWords | None:
    """`heading` without its enumerator, closing parentheticals and closing
    full stop or colon, word by word. None when a closing parenthetical
    holds anything `_HEADING_PARENTHETICAL_RE` does not allow, or a word of
    `_PARENTHETICAL_EXCLUSION_RE`."""
    text = heading[_HEADING_ENUMERATOR_RE.match(heading).end():]
    while (closing := _CLOSING_PARENTHETICAL_RE.search(text)) is not None:
        held = closing.group(1).strip()
        if _PARENTHETICAL_EXCLUSION_RE.search(held) or not _HEADING_PARENTHETICAL_RE.fullmatch(held):
            return None
        text = text[:closing.start()]
    tokens = list(_HEADING_TOKEN_RE.finditer(text))
    if tokens and tokens[-1].group() in _HEADING_CLOSING_MARKS:
        tokens.pop()
    codes = ''.join(
        _HEADING_WORD_CODES.get(token.group().casefold().translate(_WORD_MARKS) or token.group(),
                                _UNLISTED_WORD_CODE)
        for token in tokens)
    return _HeadingWords(text, codes, tuple(token.span() for token in tokens))


def _single_category(phrase: str) -> str:
    """The one supervision category word `phrase` uses, capitalised as the
    template writes it; '' when it uses neither or both."""
    named = {word.casefold() for word in _SUPERVISION_CATEGORY_RE.findall(phrase)}
    return named.pop().capitalize() if len(named) == 1 else ''


def _role_category(role: str) -> str:
    """The category a mentor-role phrase names ("Research mentor" ->
    "Research"); '' unless the whole phrase is a role from the closed
    vocabulary of `_UNLABELLED_ROLE_RE` that uses one category word."""
    if not _UNLABELLED_ROLE_RE.fullmatch(role.strip(_ROLE_CELL_EDGE_CHARS)):
        return ''
    return _single_category(role)


def _heading_category(heading: str) -> str:
    """The category `heading` states as the kind of supervision
    (`_CATEGORY_HEADING_RE`); '' when any word of it is outside that
    pattern, when it uses both category words anywhere, or when a role noun
    follows "faculty" ("Faculty Research Mentor")."""
    words = _heading_words(heading)
    match = _CATEGORY_HEADING_RE.fullmatch(words.codes) if words else None
    if match is None or (match.group('role') and _FACULTY_CODE in match.group('levels')):
        return ''
    return _single_category(heading)


def _unlabelled_role(text: str) -> str:
    """The mentor-role phrase the entry's source text holds as a cell of its
    own with no "Role:" label (`_UNLABELLED_ROLE_RE`), as written; else ''."""
    for cell in _SOURCE_CELL_SPLIT_RE.split(text):
        phrase = cell.strip(_ROLE_CELL_EDGE_CHARS)
        if _UNLABELLED_ROLE_RE.fullmatch(phrase) and _ROLE_SUBJECT_RE.search(phrase):
            return phrase
    return ''


def _site_role(site_pos_raw: str) -> tuple[str, str]:
    """The mentor-role phrase stage 4 put in Site/Position as one of its
    comma-separated parts (`_unlabelled_role`), and the Site/Position without
    it; else ('', site_pos_raw). The source line runs the role into the
    mentee's level or institution with no cell break ("<name>, MD 3rd Year
    Resident Research Mentor 2002-2003", "Research Mentor for <name>, M.D.,
    Research Fellow, ..."), so the cell reader never saw it, and with the
    guess gone (#2255) 79 Type of Supervision cells on 15 farm runs were
    blank while "Resident - Research Mentor" printed in Site/Position."""
    parts = [part.strip() for part in site_pos_raw.split(',')]
    for index, part in enumerate(parts):
        role = _unlabelled_role(part)
        if role:
            return role, ', '.join(parts[:index] + parts[index + 1:])
    return '', site_pos_raw


def _mentee_headings(entry: Mapping[str, Any]) -> tuple[str, ...]:
    """The headings the CV lists this mentee under, innermost first: the
    stamped context heading, then the hierarchy from its leaf up. It stops
    at a committee or examination heading (`_COMMITTEE_HEADING_RE`), and is
    empty for an entry `mark_interrupted_mentee_headings` marked."""
    if entry.get(HEADINGS_INTERRUPTED_KEY):
        return ()
    headings: list[str] = []
    for heading in (_text(entry.get(_CONTEXT_HEADING_KEY)), *reversed(_heading_path(entry))):
        if _COMMITTEE_HEADING_RE.search(heading):
            break
        if heading.strip():
            headings.append(heading.strip())
    return tuple(headings)


def _heading_supervision_type(headings: Sequence[str]) -> str:
    """The supervision category the nearest heading that states one states
    ("Past Research Supervision" -> "Research"). A heading below it is
    passed over only when it is itself a level heading or status words
    ("Ph.D. Students", "Completed"); under any other heading the answer is
    ''."""
    for heading in headings:
        category = _heading_category(heading)
        words = _heading_words(heading)
        if category or words is None or not (_LEVEL_HEADING_RE.fullmatch(words.codes)
                                             or _STATUS_HEADING_RE.fullmatch(words.codes)):
            return category
    return ''


def _heading_role(headings: Sequence[str]) -> str:
    """The innermost heading when it is a role phrase (`_ROLE_HEADING_RE`),
    without its enumerator or closing punctuation; else ''."""
    match = _ROLE_HEADING_RE.fullmatch(headings[0]) if headings else None
    return match.group('role') if match else ''


def _heading_mentee_level(headings: Sequence[str], line: str) -> str:
    """The trainee level the innermost heading states (`_LEVEL_HEADING_RE`),
    as the CV writes it apart from a leading capital; '' when that heading
    names none, when it is only "Students", or when `line` -- the entry's
    source text and what the row already prints -- speaks for itself
    (`_LINE_STATES_A_LEVEL_RE`). Only the innermost heading is read: a level
    two headings up may be a parent group's ("Fellows" over "Laboratory
    Staff"), not this mentee's."""
    words = _heading_words(headings[0]) if headings else None
    match = _LEVEL_HEADING_RE.fullmatch(words.codes) if words else None
    if match is None or _LINE_STATES_A_LEVEL_RE.search(line):
        return ''
    level = words.text[words.spans[match.start('level')][0]:words.spans[match.end('level') - 1][1]]
    return '' if level.casefold() in _GENERIC_LEVELS else level[0].upper() + level[1:]


def _level_and_site(name: str, mentee_level: str, site_pos_raw: str,
                    headings: Sequence[str], text: str) -> str:
    """Site/Position before its extras: "<level> - <site>", or whichever of
    the two there is. The level is stage 4's. When stage 4 gave none, or
    only a degree the Name already shows, it is the one the innermost
    heading states (`_heading_mentee_level`), else what it was. A level the
    site already holds as whole words, or a stage-4 level the Name shows
    (#2088), is not prefixed."""
    # Case-sensitive: "Ms." or a surname "Do" in the Name is no degree.
    level_in_name = bool(mentee_level and re.search(
        rf'(?<!\w){re.escape(mentee_level)}(?!\w)', name))
    heading_level = ('' if mentee_level and not level_in_name
                     else _heading_mentee_level(headings, f"{text}\n{name}\n{site_pos_raw}"))
    level = heading_level or mentee_level
    if (level and site_pos_raw and not _contains_words(site_pos_raw, level)
            and (heading_level or not level_in_name)):
        return f"{level} - {site_pos_raw}"
    return site_pos_raw or level


def _normalize_mentee(entry: Mapping[str, Any], *, ongoing: bool) -> MenteeRecord:
    """Resolve one raw stage-4 mentee dict into a `MenteeRecord`.

    `ongoing` is whether the entry renders under Current Mentees, which is
    the only place a start date with no end date reads as "-present".

    `extracted_fields` is sometimes explicitly `None` rather than absent
    (#659), which a bare `.get('extracted_fields', {})` does not cover.

    Site/Position prefers mentee_level (degree type) combined with
    site_position when they differ. When site_position already contains
    mentee_level as whole words (`_contains_words`) it is the longer, more
    specific value and renders alone: "Transplant Fellow" with level
    "Fellow" is "Transplant Fellow", not "Fellow" (EBYSBC autopsy, class
    E14: 12 rows on one CV lost the fellowship type). A level the Name
    already holds as whole words (a degree: "<mentee>, DO") is not prefixed
    either, since the Name row shows it (#2088: "DO - <site>"). Awards and
    fellowships the mentee won
    belong in Project/Accomplishments: the WCM template's footnote for that
    row reads "Optional: List publications, awards, grants ... arising
    directly from the mentoring activity", and stage 4 writes them to
    awards/funding_source, which nothing read before -- 133 corpus values
    were extracted and then dropped. A `funding_source` that is a visa
    category is not one of them (`_mentee_awards`); it joins Site/Position.
    A CV that fills in the template's own Project/Accomplishments row gets
    that row as written (`_mentee_row`, #2292): the N3A/N3B schema has only
    `research_focus` for it, so stage 4 kept the topic and dropped the
    papers, talks and awards beside it. Stage 4's own values are then left
    out: they paraphrase the row. A bare N3 entry rendered as a mentee
    (#1574) carries the N3 schema's `thesis_title` and `narrative` instead:
    the thesis is the project, and the narrative (a program or scholarship
    note) follows it, as the Appendix line it came from printed both. A past
    mentee's off-schema `outcome` (`_MENTEE_OUTCOME_KEY`) follows the project.
    The lines of the mentee's other records fan-out folded into this table
    come last (`_with_folded_lines`, #2067).

    What the CV states outside a labelled field is read before anything is
    guessed (#2155, #985). Type of Supervision is, in order: stage 4's
    value; the source's labelled row; the category an unlabelled role cell
    names (`_unlabelled_role`), or a role stage 4 put in Site/Position
    (`_site_role`, which moves it out of that cell); the category a heading names
    (`_heading_supervision_type`); and, only when all of those are blank, a
    heading that is itself a role (`_heading_role`). When the CV states none
    of them the cell is left blank (owner ruling, #2194 item 4): it is not
    guessed from the mentee's level or site, which filled "Research" or
    "Clinical" on 33 KYRYIJ mentees whose CV states no type.
    """
    fields = entry.get('extracted_fields') or {}

    name = _text(fields.get('name') or fields.get('mentee_name'))
    mentee_level = _text(fields.get('mentee_level'))       # e.g. "PhD, MBSB"
    site_pos_raw = _text(fields.get('site_position'))      # e.g. "Thesis"
    role_match = _ROLE_LINE_RE.search(_text(entry.get('text')))
    role = role_match.group(1).strip() if role_match else _unlabelled_role(_text(entry.get('text')))
    if not role:
        role, site_pos_raw = _site_role(site_pos_raw)
    headings = _mentee_headings(entry)
    site_position = _with_site_extras(
        _level_and_site(name, mentee_level, site_pos_raw, headings, _text(entry.get('text'))),
        fields)

    project = _mentee_row('project', _text(entry.get('text'))) or _extracted_project(fields)
    goals = _mentee_row('goals', _text(entry.get('text')))
    if goals and goals.casefold() not in project.casefold():
        project = f"{project}\nGoals: {goals}" if project else f"Goals: {goals}"
    project = _with_folded_lines(project, entry.get(FOLDED_MENTEE_LINES_KEY) or ())

    supervision_type = _text(fields.get('supervision_type'))
    if not supervision_type:
        supervision_type = _source_supervision_type(_text(entry.get('text')))
    if not supervision_type:
        supervision_type = _role_category(role) or _heading_supervision_type(headings)
    if role and role.casefold() not in supervision_type.casefold():
        supervision_type = f"{supervision_type} ({role})" if supervision_type else role
    supervision_type = supervision_type or _heading_role(headings)

    mentoring_period = _format_mentee_duration(
        fields, ongoing=ongoing, source_text=_text(entry.get('text')))
    period = _mentee_period(fields, ongoing=ongoing, source_text=_text(entry.get('text')))
    return MenteeRecord(
        name=name,
        site_position=site_position,
        mentoring_period=mentoring_period,
        project=project,
        current_position=_text(fields.get('current_position'))
        or _source_row_value(_CURRENT_POSITION_ROW_RE, _text(entry.get('text'))),
        supervision_type=supervision_type,
        source_entry=entry,
        planner_period='' if period == mentoring_period else period,
    )


def _mentee_table_rows(record: MenteeRecord) -> tuple[tuple[str, str], ...]:
    """The six (label, value) rows of a mentee table, in template order.
    Blank values are kept so every table has the same shape."""
    return tuple(zip(MENTEE_TABLE_LABELS, (
        record.name,
        record.site_position,
        record.mentoring_period,
        record.project,
        record.current_position,
        record.supervision_type,
    ), strict=True))


def _first_table_after(anchor: BaseOxmlElement) -> BaseOxmlElement | None:
    """The first `w:tbl` among the anchor's following siblings, or None."""
    for sibling in anchor.itersiblings():
        if sibling.tag == qn('w:tbl'):
            return sibling
    return None


def _first_cell_text(table_element: BaseOxmlElement) -> str:
    """The raw text of `table_element`'s first `w:tc`, or '' if it has none.

    Reads the XML directly rather than wrapping in `docx.table.Table` --
    `_first_table_after` hands us the bare element and this only needs one
    cell's text, not the table object. Joins every `w:t` descendant's own
    `.text` rather than using `itertext()`: python-docx's `CT_P`/`CT_R`
    element classes override `.text` as a Python property that already
    aggregates their own descendants' text, so `itertext()` walks those
    overridden values too and repeats each run's text once per ancestor --
    a lone "Name" run inside one paragraph inside one cell comes back
    "NameNameName", not "Name".
    """
    first_tc = table_element.find(f'.//{qn("w:tc")}')
    if first_tc is None:
        return ''
    return ''.join(t.text or '' for t in first_tc.findall(f'.//{qn("w:t")}'))


def _looks_like_mentee_placeholder(table_element: BaseOxmlElement) -> bool:
    """True when `table_element`'s first cell is exactly "Name" (#836, same
    pattern as `leadership._looks_like_leadership_table`).

    Exact match, not substring: other template tables' row-0 cell-0 CONTAINS
    "name" without being a mentee placeholder -- "Name of Committee" (section
    P) and "Name of award" (section elsewhere) -- so a substring test would
    keep the very bug this guard exists to stop.
    """
    return _first_cell_text(table_element).strip().lower() == 'name'


def _mentee_spacing_paragraph() -> BaseOxmlElement:
    """A blank paragraph with 6pt spacing before and after, for the gap
    between consecutive mentee tables."""
    spacing_para = OxmlElement('w:p')
    pPr = OxmlElement('w:pPr')
    spacing = OxmlElement('w:spacing')
    spacing.set(qn('w:before'), MENTEE_TABLE_SPACING_TWIPS)
    spacing.set(qn('w:after'), MENTEE_TABLE_SPACING_TWIPS)
    pPr.append(spacing)
    spacing_para.append(pPr)
    return spacing_para


class MentoringSection:
    """Section N writers, mixed into `WCMTemplateGenerator`."""

    def _fill_mentoring(
        self,
        entries_by_code: Mapping[str, Sequence[Mapping[str, Any]]],
        current_year: int | None = None,
        cv_owner: dict | None = None,
        document_uid: str = '',
    ) -> None:
        """Render section N: a table per mentee under "Current Mentees:" and
        "Past Mentees:", aggregate lines under the same headings, N4 outcome
        lines under the template's outcomes note, N1 lines under "Leadership and
        mentoring in programs..." and N2 tables under "Institutional
        Training Grants..." (#529).

        Rendering only -- `_partition_mentoring_entries` has already decided
        which entry goes where. A heading the template lacks is logged with
        the count it drops; nothing returns silently.

        A heading's mentee placeholder is removed only when that heading
        has mentees or summary lines to render in its place. A heading with
        none keeps the template's table, which the empty-slot pass fills
        with N/A (#1942, reversing #845's unconditional removal: the WCM
        reviewer reads a missing table as one CViche deleted).

        `current_year` is the year an N3A period must end before to render
        under Past Mentees (`_n3a_entry_has_ended`). It defaults to the
        system clock, as `_fill_research_support`'s does; pass it to make
        the boundary reproducible. `cv_owner` and `document_uid` name the CV
        owner as they do for `_fill_research_support`: an N2 grant never
        prints the owner as its PI (`_n2_award_phrases`).
        """
        if current_year is None:
            current_year = datetime.now().year
        # N1/N2 have their own template anchors and no interaction with the
        # mentee partition below -- called first so a CV with ONLY N1/N2
        # entries (no N3A/N3B/N4) still renders instead of hitting the
        # partition's early return just below.
        self._fill_program_leadership(entries_by_code.get('N1', []))
        self._fill_training_grants(entries_by_code.get(_N2_CODE, []),
                                   _get_cv_owner_name(cv_owner, document_uid))

        partition = _partition_mentoring_entries(entries_by_code, current_year=current_year)
        self._decline_award_title_mentees(partition.refused)
        current_anchor, past_anchor = self._mentoring_anchors()

        # Placeholder removal happens before anything renders:
        # `_first_table_after` scans to the next table anywhere below its
        # heading, so once one group has rendered, the other heading's scan
        # would find those new tables instead of the template's. Only under
        # a heading with something to render (#1942); once per distinct
        # anchor, so a shared fallback anchor (both headings missing) is not
        # cleared twice.
        cleared: list[BaseOxmlElement] = []
        for anchor, has_content in (
                (current_anchor, bool(partition.current or partition.current_summaries)),
                (past_anchor, bool(partition.past or partition.past_summaries))):
            if anchor is not None and has_content and not any(anchor is seen for seen in cleared):
                self._remove_template_table_after(anchor)
                cleared.append(anchor)

        if partition.is_empty:
            return

        logger.info("Filling Mentoring (%d mentees, %d summary/outcome lines)...",
                    partition.mentee_count, partition.line_count)
        if partition.moved_to_current:
            logger.info("  Moved %d mentees from Past to Current (end_date=present)",
                        partition.moved_to_current)
        if partition.moved_to_past:
            logger.info("  Moved %d mentees from Current to Past (ended before %d)",
                        partition.moved_to_past, current_year)

        if current_anchor is None and past_anchor is None:
            logger.warning(
                "Mentoring: none of '%s', '%s' or %s found in template; "
                "%d entries not rendered", CURRENT_MENTEES_HEADING,
                PAST_MENTEES_HEADING, MENTORING_HEADING,
                partition.mentee_count + partition.line_count)
            return

        # Past before current: in the single-heading fallback both groups
        # share one anchor and every insert lands directly under it, so the
        # group rendered last is the one that ends up on top.
        groups = [
            (mentees, summaries, anchor, heading, ongoing)
            for mentees, summaries, anchor, heading, ongoing in (
                (partition.past, partition.past_summaries, past_anchor,
                 PAST_MENTEES_HEADING, False),
                (partition.current, partition.current_summaries, current_anchor,
                 CURRENT_MENTEES_HEADING, True),
            )
            if mentees or summaries
        ]

        # Only warn about a missing heading when there was something to
        # render under it.
        for mentees, summaries, anchor, heading, _ongoing in groups:
            if anchor is None:
                logger.warning(
                    "Mentoring: '%s' heading not found in template; "
                    "%d entries not rendered", heading, len(mentees) + len(summaries))

        for mentees, summaries, anchor, _heading, ongoing in groups:
            if anchor is not None:
                self._render_mentee_group(mentees, summaries, anchor, ongoing=ongoing)

        # Mentoring outcomes (N4) have no table in the WCM template; they go
        # under its note on outcomes at the end of the section.
        if partition.outcomes:
            outcomes_anchor = self._outcomes_anchor()
            if outcomes_anchor is None:
                logger.warning(
                    "Mentoring: %s heading not found in template; "
                    "%d outcome lines not rendered", MENTORING_HEADING,
                    len(partition.outcomes))
            else:
                self._insert_mentoring_summaries(partition.outcomes, outcomes_anchor)

    def _outcomes_anchor(self) -> BaseOxmlElement | None:
        """Where N4 outcome lines go: after the template's outcomes note
        (`OUTCOMES_NOTE_TEXT`), or after the MENTORING heading in a template
        that ships no such note."""
        index = self._find_template_label(OUTCOMES_NOTE_TEXT)
        if index is None:
            index = self._find_paragraph_exact(MENTORING_HEADING)
        return self._paragraph_element(index)

    def _decline_award_title_mentees(self, refused: Sequence[Mapping[str, Any]]) -> None:
        """Hand each refused mentee entry, its name cleared, to `generate()`'s
        Appendix fill with a WARN -- the route `_fill_research_support` takes
        for a grant it declines (#1702)."""
        for entry in refused:
            self._declined_grant_entries.append(_without_mentee_name(entry))
            self._section_failures.append(award_title_mentee_warning(entry))

    def _paragraph_element(self, index: int | None) -> BaseOxmlElement | None:
        """The body element behind a `_find_paragraph_*` result, or None.
        Resolved once and carried as the anchor: the element stays valid
        across inserts, the index does not."""
        if index is None:
            return None
        return self.doc.paragraphs[index]._element

    def _mentoring_anchors(self) -> tuple[BaseOxmlElement | None, BaseOxmlElement | None]:
        """(current anchor, past anchor). The exact mentee headings are
        preferred -- "MENTORING" as a substring matches other content. When
        neither exists both groups anchor on the section header, or on the
        first paragraph mentioning "Mentees"."""
        current = self._paragraph_element(self._find_paragraph_exact(CURRENT_MENTEES_HEADING))
        past = self._paragraph_element(self._find_paragraph_exact(PAST_MENTEES_HEADING))
        if current is not None or past is not None:
            return current, past
        fallback_idx = self._find_paragraph_exact(MENTORING_HEADING)
        if fallback_idx is None:
            fallback_idx = self._find_header_paragraph(MENTEES_FALLBACK_TEXT)
        fallback = self._paragraph_element(fallback_idx)
        return fallback, fallback

    def _remove_template_table_after(self, anchor: BaseOxmlElement) -> None:
        """Drop the template's placeholder mentee table under a heading, if
        one is there, before the real tables go in.

        `_first_table_after` has no section boundary -- it returns the first
        table anywhere below the anchor, which on a research-support cascade
        upstream (#836) could be some other section's table entirely. The
        shape guard keeps this removal to a table that is actually a mentee
        placeholder.
        """
        table_element = _first_table_after(anchor)
        if table_element is not None and _looks_like_mentee_placeholder(table_element):
            table_element.getparent().remove(table_element)

    def _fill_program_leadership(self, entries: Sequence[Mapping[str, Any]]) -> None:
        """N1 ("Leadership and Mentoring in Programs"): one plain line per
        entry under its own template slot, directly above N2's (#529). A
        missing anchor falls back to the MENTORING header itself, same as
        every other content this section renders when its specific heading
        is gone -- entries are never silently dropped.
        """
        if not entries:
            return
        anchor = self._paragraph_element(self._find_paragraph_exact(N1_HEADING))
        if anchor is None:
            logger.warning(
                "Mentoring: '%s' heading not found; %d entries rendered "
                "under MENTORING instead", N1_HEADING, len(entries))
            anchor = self._paragraph_element(self._find_paragraph_exact(MENTORING_HEADING))
            if anchor is None:
                return
        for entry in reversed(entries):
            fields = entry.get('extracted_fields') or {}
            line = _clean_inline_tabs(_program_leadership_line(fields, entry.get('text') or ''))
            if line:
                self._insert_mentoring_line(line, anchor, entry)

    def _fill_training_grants(self, entries: Sequence[Mapping[str, Any]],
                              owner_name: str = '') -> None:
        """N2 ("Institutional Training Grants and Mentored Trainee Grants"):
        one 3-row table per entry, same shape as the template's own
        placeholder, inserted after the instruction paragraph ("Duplicate
        table below as needed...") rather than the heading itself, so
        document order stays heading -> instruction -> tables, the order
        the template ships with (#529 round 2, F1). Falls back to the
        heading when the instruction paragraph is missing.

        The placeholder is removed only when there are N2 entries to render
        in its place, and only when it actually looks like N2's own (#529
        round 2, F3). With no N2 entries it stays, and the empty-slot pass
        fills it with N/A (#1942).

        A sparse entry (no title, agency or grant number -- nothing a table
        would show) renders as a plain line instead; N2 has no other route
        out of the Appendix, so it is never dropped. So does an entry that
        is not a grant (`_training_grant_is_not_grant_shaped`, #1710), as
        its own record's line. Missing-anchor
        fallback (only reached when there are entries to place) matches
        `_fill_program_leadership`. `owner_name` is the CV owner's, whom no
        table names as PI (`_n2_award_phrases`).
        """
        if not entries:
            return
        anchor_idx = self._find_paragraph_exact(N2_INSTRUCTION)
        if anchor_idx is None:
            anchor_idx = self._find_paragraph_exact(N2_HEADING)
        anchor = self._paragraph_element(anchor_idx)
        if anchor is not None:
            self._remove_training_grant_placeholder(anchor)

        if anchor is None:
            logger.warning(
                "Mentoring: '%s' heading not found; %d entries rendered "
                "under MENTORING instead", N2_HEADING, len(entries))
            anchor = self._paragraph_element(self._find_paragraph_exact(MENTORING_HEADING))
            if anchor is None:
                return

        for entry in reversed(entries):
            fields = entry.get('extracted_fields') or {}
            own_line = _own_record_line(entry)
            if _training_grant_is_sparse(fields):
                text = _clean_inline_tabs((entry.get('text') or '').strip())
            elif _training_grant_is_not_grant_shaped(fields, own_line):
                text = _clean_inline_tabs(own_line.strip())
            else:
                self._create_training_grant_table(fields, entry, anchor, owner_name)
                continue
            if text:
                self._insert_mentoring_line(text, anchor, entry)

    def _remove_training_grant_placeholder(self, anchor: BaseOxmlElement) -> None:
        """Remove the table after ``anchor`` only when its header row reads
        N2's own placeholder label (#529 round 2, F3). Called only when N2
        has entries to render (#1942), and guarded: never deletes
        a table it does not recognize as its own -- the #836 cascade this
        guards against found and emptied an unrelated section's table on
        `web199` when the removal was unconditional AND unguarded."""
        table_element = _first_table_after(anchor)
        if table_element is not None and _looks_like_training_grant_table(
                Table(table_element, self.doc)):
            table_element.getparent().remove(table_element)

    def _create_training_grant_table(
        self,
        fields: Mapping[str, Any],
        entry: Mapping[str, Any],
        anchor: BaseOxmlElement,
        owner_name: str = '',
    ) -> Table:
        """One N2 grant's 3-row label/value table, built fresh (Pattern B --
        no template table survives to clone) and placed directly after
        ``anchor`` with a spacer, exactly as `_create_mentee_table_with_spacing`
        does one heading over (#529)."""
        rows = _training_grant_rows(fields, _text(entry.get('text')), _own_record_line(entry),
                                    owner_name)
        table = self.doc.add_table(rows=len(rows), cols=2)
        _set_table_border(table, color='808080', size=4)

        first_cell_para = None
        for i, (label, value) in enumerate(rows):
            row = table.rows[i]
            label_cell = row.cells[0]
            label_cell.text = label
            _set_cell_vertical_alignment(label_cell, 'center')
            for para in label_cell.paragraphs:
                if i == 0 and first_cell_para is None:
                    first_cell_para = para
                for run in para.runs:
                    _set_font(run, bold=True)

            value_cell = row.cells[1]
            value_cell.text = value
            _set_cell_vertical_alignment(value_cell, 'center')
            for para in value_cell.paragraphs:
                for run in para.runs:
                    _set_font(run)

        if first_cell_para:
            self._add_entry_comments(first_cell_para, entry)

        _insert_after(anchor, table._tbl)
        _insert_after(table._tbl, _mentee_spacing_paragraph())
        self.stats['tables_populated'] += 1
        self.stats['entries_inserted'] += 1
        return table

    def _render_mentee_group(
        self,
        mentees: Sequence[Mapping[str, Any]],
        summaries: Sequence[Mapping[str, Any]],
        anchor: BaseOxmlElement,
        *,
        ongoing: bool,
    ) -> None:
        """One heading's worth of content: the mentee tables in reverse so the
        document order matches `mentees`, then the summary lines, which go in
        last so they land directly under the heading, above the tables.
        `ongoing` is True under Current Mentees (see `_normalize_mentee`)."""
        for entry in reversed(mentees):
            self._create_mentee_table_with_spacing(
                _normalize_mentee(entry, ongoing=ongoing), anchor)
        self._insert_mentoring_summaries(summaries, anchor)

    def _insert_mentoring_summaries(
        self,
        entries: Sequence[Mapping[str, Any]],
        anchor: BaseOxmlElement,
    ) -> None:
        """Render summary/outcome entries as plain lines after ``anchor``.

        Reversed so that, with each insert landing immediately after the anchor
        and pushing the previous one down, the final document order matches
        ``entries``. An N4 line whose text is a scrambled table row renders
        from its fields instead (`_outcome_line_from_fields`, #1434); one
        that names no mentee is followed, as a tracked insertion, by the
        mentee `annotate_outcome_mentees` found for it (#1251).
        """
        for entry in reversed(entries):
            source = _outcome_line_from_fields(entry) or (entry.get('text') or '').strip()
            text = _clean_inline_tabs(source)
            if text:
                self._insert_mentoring_line(text, anchor, entry,
                                            inserted=_outcome_mentee_suffix(text, entry))

    def _insert_mentoring_line(
        self,
        text: str,
        anchor: BaseOxmlElement,
        entry: Mapping[str, Any] | None = None,
        *,
        inserted: str = '',
    ) -> Paragraph:
        """Insert a plain mentoring paragraph directly after ``anchor``.

        Used for content that belongs in MENTORING but has no per-mentee table to
        live in: aggregate counts (N3A/N3B with no name) and outcome narrative (N4).
        ``inserted`` follows ``text`` as a tracked insertion: words CViche
        added that the source line does not say (#1251).
        """
        para = self.doc.add_paragraph()
        run = para.add_run(text)
        _set_font(run)
        if inserted:
            self._add_track_change_insertion(para, inserted, author=OUTCOME_MENTEE_AUTHOR)
        if entry:
            self._add_entry_comments(para, entry)
        _insert_after(anchor, para._element)
        self.stats['entries_inserted'] += 1
        return para

    def _create_mentee_table(
        self,
        record: MenteeRecord,
        anchor: BaseOxmlElement,
    ) -> Table | None:
        """Build one mentee's 2-column table and place it directly after
        ``anchor``. None when the record names no mentee -- there is nothing
        to head the table with. Counts nothing; the caller that owns the
        spacing paragraph owns the stats too.

        WCM Template rows: Name; Site/Position; Mentoring Period;
        Project/Accomplishments; Current Position; Type of Supervision.
        """
        if not record.name:
            return None

        rows = _mentee_table_rows(record)
        table = self.doc.add_table(rows=len(rows), cols=2)
        _set_table_border(table, color='808080', size=4)

        first_cell_para = None
        for i, (label, value) in enumerate(rows):
            row = table.rows[i]
            label_cell = row.cells[0]
            label_cell.text = label
            _set_cell_vertical_alignment(label_cell, 'center')
            for para in label_cell.paragraphs:
                if i == 0 and first_cell_para is None:
                    first_cell_para = para
                for run in para.runs:
                    _set_font(run, bold=True)

            value_cell = row.cells[1]
            value_cell.text = _text(value)
            _set_cell_vertical_alignment(value_cell, 'center')
            for para in value_cell.paragraphs:
                for run in para.runs:
                    _set_font(run)
            if _CITED_PAPER_NUMBER_RE.search(value_cell.text):
                # For the faculty member, so it ignores `emit_comments`.
                self._add_word_comment(value_cell.paragraphs[0], CITED_PAPER_NUMBER_COMMENT,
                                       author=CITED_PAPER_NUMBER_AUTHOR, always=True)

        if record.source_entry and first_cell_para:
            self._add_entry_comments(first_cell_para, record.source_entry)
        self._plan_period_as(table, record)

        _insert_after(anchor, table._tbl)
        return table

    def _plan_period_as(self, table: Table, record: MenteeRecord) -> None:
        """Have the #1205 planner read `table`'s Mentoring Period cell, which
        prints the line's class-of phrase, as `record.planner_period`, the
        period it printed before (#2004, `_planner_lines`): the phrase's
        words then vouch for no prose, as another mentee's note sharing them
        (MEHOQM's shape). Nothing when the cell prints the period itself."""
        if not record.planner_period:
            return
        para = table.rows[MENTEE_TABLE_LABELS.index(MENTEE_PERIOD_LABEL)].cells[1].paragraphs[0]
        self._planner_lines[para._p] = (para.text, (record.planner_period,))

    def _create_mentee_table_with_spacing(
        self,
        record: MenteeRecord,
        anchor: BaseOxmlElement,
    ) -> Table | None:
        """Create an individual mentee table with a spacing paragraph after it,
        and count it.

        Inserts: [anchor] -> [table] -> [spacing para]. Since tables are
        inserted in reverse order, the final document shows
        [heading] -> [table] -> [spacing] -> [table] -> [spacing] ...

        The stats move only on a table that was actually built: a record with
        no name renders nothing and counts nothing.
        """
        table = self._create_mentee_table(record, anchor)
        if table is None:
            return None
        _insert_after(table._tbl, _mentee_spacing_paragraph())
        self.stats['tables_populated'] += 1
        self.stats['entries_inserted'] += 1
        return table
