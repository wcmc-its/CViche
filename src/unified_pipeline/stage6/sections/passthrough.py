"""Sections E, G and J: the passthrough sections (#398).

    E. EMPLOYMENT STATUS
    G. INSTITUTIONAL/HOSPITAL AFFILIATION
    J. PERCENT EFFORT AND INSTITUTIONAL RESPONSIBILITIES

Every other section in the template is rebuilt from stage-4 fields. These
three are short and structured in the source CV much as the WCM template wants
them -- which is what "passthrough" means here and why the three share one
module and one entry point. `_fill_passthrough_sections` is dispatched once
from `generate` and is nothing but the three calls. A WCM-format source's E
and G blocks are copied across verbatim (#1463); J's never is (#2028): the
template's J is a fixed-row table, and a source's J block can hold whole
course, clinical, committee and research lists that already render in their
own sections, so J is always filled by its writer from the parsed rows.

The writers select their input by HIERARCHY first: none of the three sections
has a code of its own on the live path, so the main signal that an entry
belongs here is the source heading it was found under. E (#807), G (#891) and
J each ALSO accept a code match, described below; J's is the oldest: it accepts a bare `taxonomy_code == 'J'`
match regardless of hierarchy, because stage 3b's own per-code dedup can drop
every correctly-hierarchied copy of an over-segmented source table and leave
only a copy filed under an unrelated heading (a real S3 run over-segmented one
J table into two copies -- one under the expected PERCENT EFFORT hierarchy,
one mis-hierarchied under 'TRAINING' -- and dedup kept the TRAINING copies).
The existing parse/activity-map/percent guards make this safe: a J-coded
entry that isn't a parseable, recognized activity row still stays
Appendix-bound exactly as before.

E writes into paragraphs, not a table. It matches on the "Label: Value" shape,
routes each entry to the template row whose label means the same thing as the
entry's own label (#571), keeps the template's own label, and appends the value
after a tab -- the template line reads "Name of Current Employer(s):" and must
keep reading that way. An E-coded entry under a FOREIGN heading (an
over-segmented copy that dedup kept, #807) is admitted under the same shape and
known-label guards, after the heading-matched entries and never over a row
they already wrote; a heading owned by G or J is not E's to claim. An entry whose label matches no row is logged and NOT
written: filing a value under a label that is not its own is a wrong factual
claim in a delivered CV, worse than an omission. It prefers the employer
paragraph to the section header as the scan anchor, because the header is a
heading with nothing to fill.

G writes into a table, but only after checking that it is the right one.
`_find_table_after_paragraph` returns whatever table comes next in the document,
so the first cell is tested for "hospital", "affiliation" or "primary" before
anything is written; a template whose affiliation section has no table falls
back to bullets under the header instead of writing into a stranger's table.
The table's own label rows (Primary Hospital, Other Hospital, Other
Institutional) are kept: an entry fills the row its own label names, and
anything else goes under Other Institutional -- never under Primary Hospital,
where a free-form line would read as the faculty member's primary hospital.
G also accepts a G-coded entry under a heading no other section claims (#891).

J writes into a table too, and the table is fixed-row (Teaching, Clinical,
Administrative, Research, Total) -- it is never cleared and never grown, only
matched by row label and filled (#260). The source's own table survives into
stage 3b as ordinary T-coded rows sharing the same hierarchy, column-header
row included, so `_fill_percent_effort` parses every candidate row itself
rather than trusting its taxonomy code; see the function's own docstring for
the parse/match rules and the header-row and `Total | 100% |` traps a coarser
filter fell into. A table whose text has no pipe at all is read from its
stage-4 records instead (#2192); one whose piped rows stage 2 joined into
one tab-separated line is split back into those rows (#2218), both in
`_percent_effort_rows`.

None of the three has a taxonomy code of its own that `generate()`'s
RENDER_ROUTED_CODES dispatch can key on, so each writer here reports back
exactly which entry dicts it actually wrote (never merely matched -- a
refused E label or an unmapped J activity is not in that list). `generate()`
uses that to keep a written entry out of the Appendix a second time (#294,
#260) without keying anything off taxonomy code at all.
"""
import logging
import re
from typing import NamedTuple

from docx.oxml.ns import qn
from docx.table import Table, _Cell
from lxml.etree import _Element

from ..formatting import _set_font
from ..normalization import _squash
from ..normalization.pii import SCOPE_PERSONAL_AND_APPENDIX, _pii_matches
from ..source_blocks import (
    block_lines,
    capture_source_blocks,
    clean_copy,
    element_text,
    is_unfilled,
    section_blocks,
)

logger = logging.getLogger(__name__)

# The Employment Status template rows, recognized by keyword because source CVs
# word the labels loosely ("Name of Employer(s)", "Current Employer", ...) and
# template revisions reword them too. Keywords are tested against a _squash()ed
# label, so wording, spacing and case differences all collapse. A row's
# keywords must ALL appear in the label (not just one) -- a lone generic word
# like "status" or "date" also shows up in unrelated labels ("Application
# Status", "Date of Birth") that have nothing to do with employment, so each
# row pairs its generic word with "employ" to stay specific to this section.
# Rows are checked in this dict order and the first full match wins; the
# keyword sets don't overlap so order shouldn't matter in practice, but if a
# future keyword addition makes two rows match the same label, dict order is
# the tiebreak. The same classifier runs on the entry's label and on the
# template paragraph's label; an entry is written only into the row that
# classifies the SAME way, never into whichever row happens to be found
# first (#571).
_EMPLOYMENT_ROW_KEYWORDS: dict[str, tuple[str, ...]] = {
    'employer': ('employer',),
    'employment status': ('status', 'employ'),
    'position/title': ('position',),
    'dates of employment': ('date', 'employ'),
}

# The row that states the status, whose options go once it does (#2052).
_STATUS_ROW_KEY = 'employment status'

# How many paragraphs past the section anchor may hold its label rows. The
# October-2022 template's block is the employer row, the status row, then a
# dozen colon-free status options; the bound keeps a "Title:" or "Date:"
# paragraph belonging to a LATER section out of reach.
_EMPLOYMENT_ROW_SCAN_WINDOW = 12

# The taxonomy code stage 3b gives an Employment Status entry; E also accepts
# an entry carrying it under a foreign heading (#807).
_EMPLOYMENT_TAXONOMY_CODE = 'E'


def _employment_row_key(label: str) -> str | None:
    """Which Employment Status template row a "Label:" belongs to, or None."""
    squashed = _squash(label)
    for row_key, keywords in _EMPLOYMENT_ROW_KEYWORDS.items():
        if all(keyword in squashed for keyword in keywords):
            return row_key
    return None


def _is_employment_status_heading(hierarchy_str: str) -> bool:
    """Whether `hierarchy_str` (upper-cased, space-joined source hierarchy)
    names the Employment Status section -- `_fill_employment_status`'s own
    candidate test, factored out so `_fill_hospital_affiliation`'s
    heading-conflict check (#891) can recognize the same section without a
    second, driftable copy of what "Employment Status" means
    (CODING_STANDARDS 1.5).
    """
    return 'EMPLOYMENT STATUS' in hierarchy_str or (
        'EMPLOYMENT' in hierarchy_str and 'H.' in hierarchy_str
    )


# --- G. Institutional/Hospital Affiliation (#891) -----------------------


def _is_affiliation_heading(hierarchy_str: str) -> bool:
    """Whether `hierarchy_str` (upper-cased, space-joined source hierarchy)
    names the Institutional/Hospital Affiliation section -- G's own heading
    test, shared with `_employment_candidates` so E's code-based match can
    recognize G's heading without a second copy of what "affiliation" means
    (CODING_STANDARDS 1.5).
    """
    return (
        ('AFFILIATION' in hierarchy_str and 'HOSPITAL' in hierarchy_str) or
        ('INSTITUTIONAL' in hierarchy_str and 'AFFILIATION' in hierarchy_str)
    )

# The G template table's label rows, recognized like E's (`_employment_row_key`):
# every keyword must appear in the _squash()ed label, and the first match in
# dict order wins, so "Primary Hospital Affiliation" is taken by the primary
# row before the bare 'hospital' test of the row after it. The same classifier
# runs on the template's row labels and on an entry's own "Label:", which must
# itself be affiliation-shaped (end in "Affiliation(s)"): "Chair, Hospital
# Ethics Committee: 2012-present" names no row and is written whole.
_AFFILIATION_ROW_KEYWORDS: dict[str, tuple[str, ...]] = {
    'primary hospital': ('primary', 'hospital'),
    'other hospital': ('hospital',),
    'other institutional': ('institution',),
}

# Where an entry goes when its own label names no template row (free-form
# text, or an unknown label): never the Primary Hospital row.
_AFFILIATION_CATCH_ALL_ROW = 'other institutional'

# Where such an unlabelled entry goes instead when the CV files it under a
# heading that names hospitals and not institutions ("Appointments/Affiliated
# Hospitals", "HOSPITAL STAFF MEMBERSHIP"): the CV has said it is a hospital,
# not which one is primary (#1715 TJDPJE-04). The two words are tested on the
# nearest heading only, `_squash`ed, so "Hospitals" and "Institutional" match.
_HOSPITAL_HEADING_ROW = 'other hospital'
_HOSPITAL_HEADING_WORD = 'hospital'
_INSTITUTION_HEADING_WORD = 'institution'


def _unlabelled_affiliation_row(hierarchy: list[str]) -> str:
    """The G template row an entry whose own label names no row goes to:
    Other Hospital under a hospitals-only nearest heading, else the
    catch-all Other Institutional row."""
    nearest = _squash(hierarchy[-1]) if hierarchy else ''
    if _HOSPITAL_HEADING_WORD in nearest and _INSTITUTION_HEADING_WORD not in nearest:
        return _HOSPITAL_HEADING_ROW
    return _AFFILIATION_CATCH_ALL_ROW


def _affiliation_row_key(label: str) -> str | None:
    """Which G template row a label belongs to, or None."""
    squashed = _squash(label).rstrip(':s')
    if not squashed.endswith('affiliation'):
        return None
    for row_key, keywords in _AFFILIATION_ROW_KEYWORDS.items():
        if all(keyword in squashed for keyword in keywords):
            return row_key
    return None


def _append_cell_paragraph(cell: _Cell, text: str) -> None:
    """Write `text` into `cell` as its own paragraph: into the cell's empty
    template paragraph when the cell holds nothing yet, else a new paragraph
    after the value already there. Empty `text` writes nothing."""
    if not text:
        return
    first = cell.paragraphs[0]
    para = first if not cell.text.strip() else cell.add_paragraph(style=first.style)
    _set_font(para.add_run(text))


# --- J. Percent Effort (#260) ------------------------------------------

# Synonyms for the template's five fixed row labels, keyed by the activity
# text after `_normalize_percent_effort_activity` -- lower-cased, punctuation
# stripped to a single space. An activity that maps to none of these is left
# unwritten and un-consumed (still Appendix-bound); it is never guessed at.
_PERCENT_EFFORT_ACTIVITY_SYNONYMS: dict[str, str] = {
    'teaching': 'Teaching',
    'clinical': 'Clinical',
    'clinical care': 'Clinical',
    'patient care': 'Clinical',
    'clinical practice': 'Clinical',
    'administrative': 'Administrative',
    'administration': 'Administrative',
    'admin': 'Administrative',
    'research': 'Research',
    'total': 'Total',
}

# A percent cell's number: a whole number, optionally with one or two
# decimals ("10", "22.5", "33.25", #2208). No sign, so never below 0.
_PERCENT_NUMBER = r'(\d{1,3}(?:\.\d{1,2})?)'
# The largest percent a cell may hold; a larger number is refused.
_PERCENT_EFFORT_MAX = 100
# A percent cell as stage 2 emits it: the number then '%', an optional space
# between ("10%" or "10 %"). Matched cell-by-cell against the row's non-
# activity cells; the FIRST such cell wins, so a stray '%' anywhere else in
# the row (e.g. a Yes/No cell can't have one, but a header cell can) doesn't
# get picked over a genuine percent cell.
_PERCENT_CELL_RE = re.compile(rf'^{_PERCENT_NUMBER}\s*%$')
# A bare number cell, used ONLY when no cell in the row contains a literal
# '%' at all -- so a malformed percent cell (e.g. "10 pct") never silently
# falls back to reading some unrelated numeric cell as the percentage.
_BARE_NUMBER_CELL_RE = re.compile(rf'^{_PERCENT_NUMBER}$')
# A bare decimal no larger than this is how a full-time-equivalent fraction
# is written ("0.6" FTE is 60%, "1.0" is full time), not a percent: read
# as one it would print 60% effort as "0.6%". Refused unless the cell
# itself carries '%' (#2208).
_FTE_FRACTION_MAX = 1

# The hierarchy substring AND, since #260's TRAINING-collision fix, the
# taxonomy code stage 3b can also assign a J row even when dedup leaves it
# under a foreign hierarchy (9TUVGW) -- used both to select candidates and
# to recognize the source table's own header row.
_PERCENT_EFFORT_HIERARCHY_KEYWORD = 'PERCENT EFFORT'
_PERCENT_EFFORT_TAXONOMY_CODE = 'J'

# The template's third-column wording ("... (Yes/No)"), checked as a
# case-insensitive substring against a candidate row's own text -- the
# second half of the header-row positive signature alongside the hierarchy
# keyword above.
_PERCENT_EFFORT_HEADER_YES_NO_KEYWORD = 'YES/NO'

# A real pipe-joined table row (activity | percent | involves-trainees) has
# at least this many pipes; required of a header-row candidate too, so a
# prose sentence merely mentioning the section's own vocabulary can't trip
# the same positive signature (#260).
_PERCENT_EFFORT_MIN_HEADER_PIPES = 2

# A real J DATA row has exactly 3 cells (activity, percent, involves-
# trainees); a candidate with a non-empty 4th+ cell is not one. NOT applied
# to header-row detection -- the real 13-CV corpus header row has 4 columns
# (uid 1FRABQ) -- see `_percent_effort_row_has_extra_cells`.
_PERCENT_EFFORT_MAX_ROW_CELLS = 3

# The separator between a source row's cells, as stage 2 joins a table row.
# A candidate whose text has none holds no row the text parser can read, and
# is read from its stage-4 records instead (#2192, `_percent_effort_rows`).
_PERCENT_EFFORT_CELL_SEPARATOR = '|'

# The separator stage 2 can join a flattened source table's rows with
# (#2192, #2218), where a newline would have given one row per line.
_PERCENT_EFFORT_ROW_TAB = '\t'

# Where stage 4 keeps an entry's 2+ records (`stage4.schemas.STAGE4_RECORDS_KEY`).
# Spelled out, not imported: nothing under `stage6/` may import `stage4`
# (`test_stage6_normalization_import_direction.py`), nor a section its peer
# `teaching.py`, which spells it the same way; the percent-effort tests pin
# this spelling equal to stage 4's.
_STAGE4_RECORDS_KEY = 'stage4_records'

# A J record's fields (`config/field_schemas_v1.1.json`), in the source
# table's column order: activity, percent, involves-trainees.
_PERCENT_EFFORT_RECORD_FIELDS = ('activity', 'percent_effort', 'involves_trainees')


class PercentEffortRow(NamedTuple):
    """One parsed J-table source row, before activity-name mapping.

    `activity` is the raw first-cell text, unmapped. `percent` is normalized
    to "NN%" text, or None if no cell parsed as a percentage. `involves_trainees`
    is "Yes"/"No" when the third cell is exactly (case-insensitively) one of
    those, that cell's own trimmed text when it is non-empty but something
    else (a real run's "Teaching | 3 | X" -- the third cell is real content
    and must not be dropped just for not being yes/no), or None when there is
    no third cell, or it is empty.
    """
    activity: str
    percent: str | None
    involves_trainees: str | None


def _normalize_percent_effort_activity(raw: str) -> str:
    """Lower-case, punctuation-stripped, single-spaced -- for synonym lookup.
    "Clinical Care", "clinical-care" and "Clinical  Care:" all normalize the
    same way."""
    stripped = re.sub(r'[^\w\s]', ' ', raw)
    return re.sub(r'\s+', ' ', stripped).strip().lower()


def _map_percent_effort_activity(raw: str) -> str | None:
    """The template row label `raw` names, or None if it names none of them."""
    return _PERCENT_EFFORT_ACTIVITY_SYNONYMS.get(_normalize_percent_effort_activity(raw))


def _percent_effort_lines(text: str) -> list[str]:
    """The source rows a candidate holds, one per line. A candidate can fuse
    several ("Teaching | 10% | Yes\\nClinical | 20% | No", or a whole table
    under one entry, #2028); parsed whole it would read as one row with a
    corrupted third cell ("Yes\\nClinical") and the later rows vanishing."""
    return [line.strip() for line in text.split('\n') if line.strip()]


def _percent_effort_record_cell(value: object) -> str:
    """One stage-4 J record value as the cell text a source row would hold:
    a bool as Yes/No (stage 4 returns `involves_trainees` either way), None
    as an empty cell, anything else as its own text -- so a 0 stays "0"."""
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    return '' if value is None else str(value)


def _reads_as_percent_effort_header_row(text: str) -> bool:
    """Whether the one source row `text` is the table's own column-header
    row (`_is_percent_effort_header_row`), from its own parse."""
    parsed = _parse_percent_effort_row(text)
    return parsed is not None and _is_percent_effort_header_row(
        _map_percent_effort_activity(parsed.activity), parsed.percent, text)


def _tab_joined_table_rows(lines: list[str]) -> list[str] | None:
    """The source rows of one whole piped table stage 2 flattened into a
    single line, read from that line's own text (#2218), or None when
    `lines` is not that shape. Stage 2 joined the table's rows with tabs, so
    the text parser reads the line as one row: its first cell maps to no
    template activity, and a later '100%' cell stops it being the header.

    One positive shape: exactly one line, which is not the header row read
    whole; every tab segment is either a piped row or a bare template
    activity label (the template prints the label already); and the first
    piped segment is the table's own column-header row. A line with no tab
    is its own only segment, so it can never be both. The piped segments
    are returned, each then placed under every guard a source row meets.
    Any doubt returns None, which keeps the text path: a segment of other
    text, an empty segment, no header first.
    """
    if len(lines) != 1 or _reads_as_percent_effort_header_row(lines[0]):
        return None
    segments = [segment.strip() for segment in lines[0].split(_PERCENT_EFFORT_ROW_TAB)]
    if any(_PERCENT_EFFORT_CELL_SEPARATOR not in segment and _map_percent_effort_activity(segment) is None
           for segment in segments):
        return None
    rows = [segment for segment in segments if _PERCENT_EFFORT_CELL_SEPARATOR in segment]
    if not rows or not _reads_as_percent_effort_header_row(rows[0]):
        return None
    return rows


def _percent_effort_rows(entry: dict) -> list[str]:
    """The source rows `entry` holds, each one pipe-joined line.

    Its text's own lines (`_percent_effort_lines`) when the text has a cell
    separator, or the tab segments of a piped table flattened into one line
    (`_tab_joined_table_rows`, #2218). A text with none is one table stage 2
    joined by spaces and tabs (#2192: rows tab-joined, the column-header
    row first), where no row the parser reads exists -- every line parses
    as one cell, which is never written and never consumed. Its rows are
    then the records stage 4 already split it into, each joined back into
    the row shape the text path reads, so a record meets every guard a
    source row meets.
    """
    text = entry.get('text', '')
    lines = _percent_effort_lines(text)
    tab_joined_rows = _tab_joined_table_rows(lines)
    if tab_joined_rows is not None:
        return tab_joined_rows
    records = (entry.get('extracted_fields') or {}).get(_STAGE4_RECORDS_KEY)
    if (_PERCENT_EFFORT_CELL_SEPARATOR in text or not isinstance(records, list)
            or not all(isinstance(record, dict) for record in records)):
        return lines
    return [f' {_PERCENT_EFFORT_CELL_SEPARATOR} '.join(
                _percent_effort_record_cell(record.get(key)) for key in _PERCENT_EFFORT_RECORD_FIELDS)
            for record in records]


def _percent_effort_row_has_extra_cells(text: str) -> bool:
    """Whether `text` has a non-empty cell beyond the third, e.g.
    "Teaching | 10% | Yes | extra" -- dropped the same way a non-empty third
    cell used to be (F1) if written anyway. An empty trailing cell (the real
    PNLRAA shape, "Teaching | 10% | Yes |") does not count.

    Checked ONLY for a DATA row (mapped activity), never for header-row
    detection: the real 13-CV corpus header row (uid 1FRABQ) has 4 cells,
    and refusing it here before `_is_percent_effort_header_row` gets a
    chance to run put it back in the Appendix on all 13 CVs -- the column-
    header row appearing as content is exactly what #260 forbids.
    """
    cells = [c.strip() for c in text.split('|')]
    return any(cells[_PERCENT_EFFORT_MAX_ROW_CELLS:])


def _is_blank_percent_effort_row(text: str) -> bool:
    """Whether `text` is a blank form row: a template activity and every
    other cell empty ("Research |  |"). The template prints that label
    already, so the row has nothing to write and nothing an entry could
    lose by leaving the Appendix (#2208)."""
    cells = [c.strip() for c in text.split(_PERCENT_EFFORT_CELL_SEPARATOR)]
    return (len(cells) > 1 and not any(cells[1:])
            and _map_percent_effort_activity(cells[0]) is not None)


def _first_percent(cells: list[str], cell_re: re.Pattern[str]) -> str | None:
    """The "NN%" text of the first of `cells` that `cell_re` matches with a
    number no larger than `_PERCENT_EFFORT_MAX`, or None. The whole part
    prints without leading zeros ("05" -> "5%"), a fraction as written
    ("7.50" -> "7.50%"): never rounded (#2208)."""
    for cell in cells:
        m = cell_re.match(cell)
        if m and float(m.group(1)) <= _PERCENT_EFFORT_MAX:
            whole, point, fraction = m.group(1).partition('.')
            return f"{int(whole)}{point}{fraction}%"
    return None


def _is_fte_fraction(cell: str) -> bool:
    """Whether a bare cell is a decimal no larger than `_FTE_FRACTION_MAX`
    ("0.6", "1.0"): a full-time-equivalent fraction, never read as a
    percent."""
    m = _BARE_NUMBER_CELL_RE.match(cell)
    return bool(m) and '.' in cell and float(m.group(1)) <= _FTE_FRACTION_MAX


def _parse_percent_effort_row(text: str) -> PercentEffortRow | None:
    """Parse one pipe-joined J source row (stage 2's table-row shape, e.g.
    "Teaching | 10% | Yes") into a `PercentEffortRow`. Returns None only when
    there is no activity cell at all -- an empty string can't name a row and
    is never worth logging.
    """
    cells = [c.strip() for c in text.split('|')]
    activity = cells[0] if cells else ''
    if not activity:
        return None
    other_cells = cells[1:]

    has_percent_sign = any('%' in c for c in other_cells)
    percent = _first_percent(other_cells, _PERCENT_CELL_RE)
    if percent is None and not has_percent_sign:
        bare_cells = [c for c in other_cells if not _is_fte_fraction(c)]
        percent = _first_percent(bare_cells, _BARE_NUMBER_CELL_RE)

    # Cell 3 (the third pipe-separated cell overall) is the "does it involve
    # trainees" column. A real run's "Teaching | 3 | X" showed this cell can
    # carry real, non-yes/no content -- normalizing anything but an exact
    # yes/no to None dropped it silently, so a non-empty cell that is not
    # exactly (case-insensitively) "yes" or "no" is kept verbatim instead.
    involves_trainees = None
    if len(cells) > 2:
        third_cell = cells[2].strip()
        if third_cell:
            low = third_cell.lower()
            if low == 'yes':
                involves_trainees = 'Yes'
            elif low == 'no':
                involves_trainees = 'No'
            else:
                involves_trainees = third_cell

    return PercentEffortRow(activity=activity, percent=percent, involves_trainees=involves_trainees)


def _is_percent_effort_header_row(
    mapped_activity: str | None, parsed_percent: str | None, text: str,
) -> bool:
    """Whether `text` is the source table's OWN column-header row, coded T
    (or, since candidates can now also be selected by `taxonomy_code == 'J'`,
    coded J) like ordinary content in real runs (e.g. "Current percent
    effort | Percent effort % | Does the activity involve WMC
    students/researchers? (Yes/No)"). Matched by a POSITIVE header signature
    -- an activity cell that maps to nothing, NO parsed percent at all, row
    text naming the columns, AND at least `_PERCENT_EFFORT_MIN_HEADER_PIPES`
    pipes (both real header rows have exactly 2) -- not by "all cells are
    template labels", which is the filter #260's own investigation found
    eating "Total | 100% |" (Total maps to a known activity, so this never
    fires on it).

    The no-percent requirement exists because the keyword+pipe-count checks
    alone are still a substring test: "Other duties | 5% | Yes/No unclear"
    contains "YES/NO" and has 2 pipes, but it carries a real percent cell --
    a genuine header row never does. `parsed_percent` comes from the SAME
    parse the caller already ran (`_parse_percent_effort_row`), so this adds
    no second parse of `text`.
    """
    if mapped_activity is not None:
        return False
    if parsed_percent is not None:
        return False
    if text.count('|') < _PERCENT_EFFORT_MIN_HEADER_PIPES:
        return False
    upper = text.upper()
    return (_PERCENT_EFFORT_HIERARCHY_KEYWORD in upper
            or _PERCENT_EFFORT_HEADER_YES_NO_KEYWORD in upper)


def _percent_effort_table_is_valid(table) -> bool:
    """Guard against writing into a stranger's table, the same way G does:
    the table's own first row must mention the columns this section has, or
    failing that, some row's first cell must be a recognizable Teaching row.
    """
    if not table or not table.rows:
        return False
    header_text = ' '.join(c.text.strip().lower() for c in table.rows[0].cells)
    if any(kw in header_text for kw in ('activity', 'percent', 'effort')):
        return True
    return any(
        row.cells and _map_percent_effort_activity(row.cells[0].text) == 'Teaching'
        for row in table.rows
    )


def _percent_effort_row_index(table) -> dict[str, int]:
    """Map each known activity to the template row that names it. Skips row
    0 (the header) so a header cell that happened to normalize to a known
    activity could never be treated as that activity's row.
    """
    mapping: dict[str, int] = {}
    for i, row in enumerate(table.rows):
        if i == 0 or not row.cells:
            continue
        activity = _map_percent_effort_activity(row.cells[0].text)
        if activity is not None and activity not in mapping:
            mapping[activity] = i
    return mapping


# --- Verbatim copy from a WCM-format source (#1463) ----------------------

# When a letter's block is copied, its writer is skipped, so the entries it
# would have written are consumed here instead -- but only an entry at least
# this share of whose tokens is printed in the copied text. Anything else (a
# J-coded row from some other table, say) still reaches the Appendix.
_COPIED_ENTRY_TOKEN_COVERAGE = 0.8
_ENTRY_TOKEN_RE = re.compile(r"[a-z]{3,}|\d+")
# The fewest distinct tokens another section's entry needs before a copied
# block that prints them counts as its receipt (#534).
_FOREIGN_ENTRY_MIN_TOKENS = 3
# The letters whose source block is copied verbatim. J is not one (#2028):
# its fixed-row table is always filled by `_fill_percent_effort`, because a
# source's J block can hold anything under that heading -- an old-form CV's
# course, clinical, committee and research lists, even the next sections --
# and every one of those lines already renders in its own section.
_VERBATIM_LETTERS = frozenset({'E', 'G'})


def _passthrough_letter(text: str) -> str | None:
    """Which passthrough section `text` (a heading, or a joined hierarchy)
    names: 'E', 'G', 'J' or None -- the writers' own heading predicates."""
    upper = text.upper()
    if _is_affiliation_heading(upper):
        return 'G'
    if _is_employment_status_heading(upper):
        return 'E'
    if _PERCENT_EFFORT_HIERARCHY_KEYWORD in upper:
        return 'J'
    return None


def _belongs_to(entry: dict, letter: str) -> bool:
    """`entry` is `letter`'s section's, by its heading or its code."""
    return (_passthrough_letter(' '.join(entry.get('hierarchy', []))) == letter
            or entry.get('taxonomy_code') == letter)


def _entry_tokens(entry: dict) -> set[str]:
    return set(_ENTRY_TOKEN_RE.findall(str(entry.get('text') or '').lower()))


def _block_prints(entry: dict, block_tokens: set[str]) -> bool:
    """At least `_COPIED_ENTRY_TOKEN_COVERAGE` of `entry`'s tokens are in a copied block's."""
    tokens = _entry_tokens(entry)
    return bool(tokens) and len(tokens & block_tokens) >= _COPIED_ENTRY_TOKEN_COVERAGE * len(tokens)


def _copied_block_covers(entry: dict, letter: str, block_tokens: set[str]) -> bool:
    """`entry` belongs to `letter` (by heading or code) and its text is in the copied block."""
    return _belongs_to(entry, letter) and _block_prints(entry, block_tokens)


def _copy_prints_foreign_entry(entry: dict, copied: dict[str, set[str]]) -> bool:
    """A copied block prints `entry`, which belongs to neither copied letter (#534).

    The copy consumes its own section's entries (`_copied_block_covers`). Any
    other entry it prints is printed outside its own section: the row receipt
    counts it elsewhere, never written, so a line its own writer dropped is
    not reported lost while the copy shows it (LDPDKA entry 31, an NPI line
    inside a copied E block). `copied` holds only the blocks actually copied.
    A line of fewer than `_FOREIGN_ENTRY_MIN_TOKENS` tokens is not counted: a
    bare label ("Current:") is covered by any block that holds the word."""
    return (len(_entry_tokens(entry)) >= _FOREIGN_ENTRY_MIN_TOKENS
            and any(_block_prints(entry, tokens) for tokens in copied.values())
            and not any(_belongs_to(entry, letter) for letter in _VERBATIM_LETTERS))


class PassthroughSection:
    """Section E, G and J writers, mixed into `WCMTemplateGenerator`."""

    def _fill_passthrough_sections(self, all_entries: list[dict],
                                   original_doc_path: str | None = None) -> list[dict]:
        """Fill sections that can be copied directly from source CV when format matches.

        These are short, structured sections in the WCM template that may already exist
        in the source CV in the same format. If found, we copy them directly.

        Sections handled:
        - E. EMPLOYMENT STATUS
        - G. INSTITUTIONAL/HOSPITAL AFFILIATION
        - J. PERCENT EFFORT AND INSTITUTIONAL RESPONSIBILITIES (#260)

        A WCM-format source's own E/G block is copied verbatim instead
        (#1463, `_copy_source_blocks`); that letter's writer then doesn't run.
        J's never is (#2028): `_fill_percent_effort` always runs. An entry of
        another section that a copied block prints is set aside on the row
        receipt (#534, `_copy_prints_foreign_entry`); it is not returned, so
        where it renders does not change.

        Args:
            all_entries: All entries from the pipeline (to search by hierarchy)
            original_doc_path: The source CV, for the verbatim copy; None skips it.

        Returns:
            The union of entry dicts each writer actually wrote into the
            document -- not merely matched by hierarchy. `generate()` uses
            this to keep a consumed entry out of the Appendix a second time
            (#294, #260); an entry a writer matched but refused (e.g. an E
            label with no known template row, #571, or a J row with no
            recognized activity) is NOT in this list, so it still reaches
            the Appendix as before.
        """
        copied = self._copy_source_blocks(original_doc_path)
        consumed = []
        for letter, writer in (('E', self._fill_employment_status),
                               ('G', self._fill_hospital_affiliation),
                               ('J', self._fill_percent_effort)):
            if letter in copied:
                consumed += [e for e in all_entries if _copied_block_covers(e, letter, copied[letter])]
            else:
                consumed += writer(all_entries)
        for entry in all_entries:
            if _copy_prints_foreign_entry(entry, copied):
                self._row_receipts.set_aside(entry)  # printed by the copy: elsewhere, never written (#534)
        return consumed

    def _copy_source_blocks(self, original_doc_path: str | None) -> dict[str, set[str]]:
        """Copy each filled E/G block of a WCM-format source over the
        template's placeholder (#1463). Returns {letter: tokens of the copied
        text} for the letters copied. Any failure costs only that letter,
        whose writer then runs as before; the path each letter took is logged."""
        if not original_doc_path:
            return {}
        try:
            source = {letter: elements for letter, elements
                      in capture_source_blocks(original_doc_path, _passthrough_letter).items()
                      if letter in _VERBATIM_LETTERS}
        except Exception:
            logger.warning("Passthrough: could not read source %s; writers run", original_doc_path, exc_info=True)
            return {}
        _, template = section_blocks(self.doc.element.body, _passthrough_letter) if source else (None, {})
        copied = {}
        for letter, elements in source.items():
            try:
                path = self._insert_source_block(template.get(letter), elements)
            except Exception:
                logger.warning("Passthrough %s: copy failed; writer runs", letter, exc_info=True)
                path = 'failed'
            logger.info("Passthrough %s: %s", letter, path)
            if path == 'copied':
                copied[letter] = set(_ENTRY_TOKEN_RE.findall(' '.join(block_lines(elements)).lower()))
        return copied

    def _insert_source_block(self, template_block: tuple[_Element, list[_Element]] | None,
                             elements: list[_Element]) -> str:
        """Replace the template's placeholder for one letter with cleaned
        copies of the source `elements`; returns 'copied' or why not."""
        if template_block is None:
            return 'no template heading'
        heading, placeholders = template_block
        if is_unfilled(elements, placeholders):
            return 'unfilled'
        # E/G/J have no routed code, so the full Appendix-scope policy applies;
        # a block holding anything it would withhold is left to the writer,
        # whose entries the pre-render deny pass already scrubbed.
        if _pii_matches('\n'.join(element_text(e) for e in elements), SCOPE_PERSONAL_AND_APPENDIX):
            return 'withheld (protected data)'
        copies = [clean_copy(e) for e in elements]
        for el in placeholders:
            el.getparent().remove(el)
        anchor = heading
        for el in copies:
            anchor.addnext(el)
            anchor = el
        self.stats['entries_inserted'] += 1
        self.stats['tables_populated'] += sum(el.tag == qn('w:tbl') for el in copies)
        return 'copied'

    def _fill_employment_status(self, all_entries: list[dict]) -> list[dict]:
        """Fill E. EMPLOYMENT STATUS section.

        Looks for entries with hierarchy containing 'EMPLOYMENT STATUS' (or
        E-coded under a foreign heading, #807; see `_employment_candidates`)
        and text in 'Label: Value' format (e.g., 'Name of Employer(s): Weill Cornell').

        Returns the entries actually written (#294) -- an entry whose label
        names no known row, or whose row is not found in the template, is
        matched but not written, and is excluded from this list.
        """
        heading_entries, foreign_entries = self._employment_candidates(all_entries)
        matching_entries = heading_entries + foreign_entries

        if not matching_entries:
            return []

        # Find "Name of Current Employer" paragraph in template (more specific than section header)
        target_idx = None
        for i, para in enumerate(self.doc.paragraphs):
            text = para.text.lower()
            if 'name of current employer' in text or 'name of employer' in text:
                target_idx = i
                break

        if target_idx is None:
            # Fall back to EMPLOYMENT STATUS section header
            target_idx = self._find_header_paragraph('EMPLOYMENT STATUS')

        if target_idx is None:
            if self.verbose:
                logger.warning("  Passthrough: Could not find Employment Status section")
            return []

        if self.verbose:
            logger.info("  Passthrough: Filling Employment Status (%s entries)", len(matching_entries))

        # Route each entry to the template row its OWN label names. The first
        # 'employer' paragraph must not win for every entry -- that files a
        # position or a date under "Name of Current Employer(s):" (#571).
        consumed = []
        written: dict[str, str] = {}
        foreign_ids = {id(entry) for entry in foreign_entries}
        for entry in matching_entries:
            text = entry.get('text', '').strip()
            if ':' not in text:
                continue
            parts = text.split(':', 1)
            label = parts[0].strip()
            value = parts[1].strip()

            row_key = _employment_row_key(label)
            if row_key is None:
                logger.warning(
                    "Employment Status entry label %r names no known template row; "
                    "entry not written", label)
                continue
            if id(entry) in foreign_ids and row_key in written:
                # An E-coded copy under a foreign heading (#807) never
                # overwrites a row already written: the same value is a true
                # duplicate (consumed); a different one is a conflict, left
                # for the Appendix rather than silently replacing either.
                if written[row_key] == value:
                    consumed.append(entry)
                else:
                    logger.warning(
                        "Employment Status row %r already written; conflicting "
                        "E-coded entry %r under another heading not written",
                        row_key, label)
                continue
            if self._write_employment_row(target_idx, row_key, value):
                written[row_key] = value
                consumed.append(entry)
            else:
                logger.warning(
                    "Employment Status entry %r matched no template row near the "
                    "section; entry not written", label)
        return consumed

    @staticmethod
    def _employment_candidates(all_entries: list[dict]) -> tuple[list[dict], list[dict]]:
        """E's candidate entries as (under the Employment Status heading,
        E-coded under some other heading).

        The second list is #807: stage 1b/2 over-segmentation can extract the
        same rows a second time under a foreign heading, and stage 3b's
        per-code dedup may keep only that copy, so a heading-only match never
        sees it. It is admitted only under the same "Label: Value" shape guard
        as the heading match, and never when the heading belongs to another
        passthrough section (G's affiliation heading, J's percent-effort
        keyword) -- refusing on that positive conflict keeps one entry from
        being written by two writers. The known-label guard in the writer
        (#571) still applies to both lists, so an E-coded line whose label
        names no template row stays Appendix-bound.
        """
        heading_entries, foreign_entries = [], []
        for entry in all_entries:
            hierarchy_str = ' '.join(entry.get('hierarchy', [])).upper()
            on_heading = _is_employment_status_heading(hierarchy_str)
            is_e_coded_candidate = (
                entry.get('taxonomy_code') == _EMPLOYMENT_TAXONOMY_CODE
                and not _is_affiliation_heading(hierarchy_str)
                and _PERCENT_EFFORT_HIERARCHY_KEYWORD not in hierarchy_str
            )
            if not (on_heading or is_e_coded_candidate):
                continue
            text = entry.get('text', '').strip()
            # Accept "Label: Value" entries with a meaningful value
            if ':' not in text or len(text.split(':', 1)[1].strip()) <= 2:
                continue
            (heading_entries if on_heading else foreign_entries).append(entry)
        return heading_entries, foreign_entries

    def _write_employment_row(self, anchor_idx: int, row_key: str, value: str) -> bool:
        """Write `value` into the Employment Status row that classifies as `row_key`.

        Scans forward from the section anchor (bounded, so a look-alike label in
        a later section is unreachable), keeps the template's own label text,
        and appends the value after a tab. Returns False -- and counts nothing --
        when no row in the window matches, so `entries_inserted` never reports a
        write that did not happen.
        """
        window = self.doc.paragraphs[anchor_idx:anchor_idx + _EMPLOYMENT_ROW_SCAN_WINDOW]
        for para in window:
            para_text = para.text.strip()
            if ':' not in para_text:
                continue
            template_label = para_text[:para_text.find(':')]
            if _employment_row_key(template_label) != row_key:
                continue
            para.clear()
            run = para.add_run(f"{template_label}:\t{value}")
            _set_font(run)
            self.stats['entries_inserted'] += 1
            if row_key == _STATUS_ROW_KEY:
                self._remove_status_options(para._p)
            return True
        return False

    def _remove_status_options(self, status_row: _Element) -> None:
        """Delete the template's status options under a status row that now
        states one (#2052). The row's own label asks for it: "Please choose
        one, list here, delete the others". The options are the unbroken run
        of template paragraphs under the row that hold text and no colon; a
        blank line, a "Label:" row or a paragraph stage 6 wrote ends it."""
        options = []
        for element in status_row.itersiblings():
            if element not in self._template_paras:
                break
            text = ''.join(t.text or '' for t in element.iter(qn('w:t'))).strip()
            if not text or ':' in text:
                break
            options.append(element)
        for element in options[:_EMPLOYMENT_ROW_SCAN_WINDOW]:
            element.getparent().remove(element)

    def _fill_hospital_affiliation(self, all_entries: list[dict]) -> list[dict]:
        """Fill G. INSTITUTIONAL/HOSPITAL AFFILIATION section.

        Looks for dedicated hospital affiliation entries or extracts from D2 positions.

        A candidate is selected by an affiliation-shaped heading (as before),
        OR by `taxonomy_code == 'G'` when the heading is not one a DIFFERENT
        passthrough section (Employment Status, Percent Effort) claims for
        itself (#891, the #808 "Phase 2" that PR deferred) -- refusing only
        on that positive conflict is what reaches a G entry filed under
        "Institutional" alone, "Past appointments", or a block whose own
        header was lost to segmentation, none of which a heading allow-list
        can name in advance. It also reaches a stage-3b misclassification
        the same way (a licensure-status line coded G); nothing here judges
        the classifier's call, same as the un-widened match never did.

        This does not reopen #807: `generate()` runs `_dedup_grouped_entries`
        on the G group before this method sees `all_entries`, so two G
        entries with the same content never both reach it. The widened match
        changes which heading the one survivor may carry, not how many
        survive.

        Returns the entries actually written (#294): every entry that matches
        the section's hierarchy gets a row or a bullet UNLESS the section or
        its table cannot be located at all, in which case nothing is written
        and this returns [].
        """
        # Find entries from Affiliation sections
        matching_entries = []
        for entry in all_entries:
            hierarchy = entry.get('hierarchy', [])
            hierarchy_str = ' '.join(hierarchy).upper()

            is_affiliation_heading = _is_affiliation_heading(hierarchy_str)
            is_unclaimed_g_code = (
                entry.get('taxonomy_code') == 'G'
                and not _is_employment_status_heading(hierarchy_str)
                and _PERCENT_EFFORT_HIERARCHY_KEYWORD not in hierarchy_str
            )

            if is_affiliation_heading or is_unclaimed_g_code:
                text = entry.get('text', '').strip()
                if text and len(text) > 5:
                    matching_entries.append(entry)

        if not matching_entries:
            # No dedicated affiliation entries - skip (D2 positions are handled elsewhere)
            return []

        # Find the affiliation table
        section_idx = self._find_header_paragraph('INSTITUTIONAL/HOSPITAL AFFILIATION')
        if section_idx is None:
            section_idx = self._find_header_paragraph('HOSPITAL AFFILIATION')

        if section_idx is None:
            if self.verbose:
                logger.warning("  Passthrough: Could not find Hospital Affiliation section")
            return []

        # Find table after the section
        table = self._find_table_after_paragraph(section_idx)

        consumed = []

        # Validate this is the affiliation table (should have "Primary Hospital" or similar)
        if table and table.rows:
            first_cell = table.rows[0].cells[0].text.lower() if table.rows[0].cells else ''
            if 'hospital' not in first_cell and 'affiliation' not in first_cell and 'primary' not in first_cell:
                # Wrong table - don't modify
                if self.verbose:
                    logger.warning("  Passthrough: Skipping non-affiliation table (first cell: '%s')", first_cell[:30])
                table = None

            if table:
                self.stats['tables_populated'] += 1
                for entry in matching_entries:
                    self._write_affiliation_entry(table, entry)
                    self.stats['entries_inserted'] += 1
                    consumed.append(entry)
            else:
                # No table - insert as bullet points after the section header
                for i, entry in enumerate(matching_entries):
                    text = entry.get('text', '').strip()
                    if text:
                        insert_idx = section_idx + 1 + i
                        self._insert_bulleted_entry(insert_idx, text, entry, add_blank_before=(i == 0), list_level=0)
                        consumed.append(entry)
        return consumed

    def _write_affiliation_entry(self, table: Table, entry: dict) -> None:
        """Write one G entry into the affiliation table, keeping its label rows.

        A "Label: value" entry whose label names a template row fills that
        row's value cell; anything else goes into the Other Hospital value
        cell when its nearest heading names hospitals only
        (`_unlabelled_affiliation_row`), else into the Other Institutional
        value cell. Each lands as its own paragraph. Only a table with
        neither value cell gets a new row, holding the whole text.
        """
        text = entry.get('text', '').strip()
        label, sep, value = text.partition(':')
        value_cells = {}
        for row in table.rows:
            cells = row.cells
            row_key = _affiliation_row_key(cells[0].text)
            # A merged or one-column row has no value cell of its own.
            if row_key is not None and cells[-1]._tc is not cells[0]._tc:
                value_cells.setdefault(row_key, cells[-1])
        entry_key = _affiliation_row_key(label) if sep else None
        unlabelled_key = _unlabelled_affiliation_row(entry.get('hierarchy') or [])
        if entry_key in value_cells:
            _append_cell_paragraph(value_cells[entry_key], value.strip())
        elif unlabelled_key in value_cells:
            _append_cell_paragraph(value_cells[unlabelled_key], text)
        elif _AFFILIATION_CATCH_ALL_ROW in value_cells:
            _append_cell_paragraph(value_cells[_AFFILIATION_CATCH_ALL_ROW], text)
        else:
            _append_cell_paragraph(table.add_row().cells[0], text)

    def _fill_percent_effort(self, all_entries: list[dict]) -> list[dict]:
        """Fill J. PERCENT EFFORT AND INSTITUTIONAL RESPONSIBILITIES (#260).

        Selects candidates by hierarchy OR `taxonomy_code == 'J'` (dedup can
        leave only a mis-hierarchied copy, #260/9TUVGW; see the module
        docstring). A multi-line candidate is split into its rows
        (`_percent_effort_rows`: its text's lines, the tab segments of one
        piped table flattened into a line, #2218, or its stage-4 records
        when the text has no cell separator, #2192), each placed on its own
        (`_place_percent_effort_row`), and the entry is consumed only when
        every row is. A blank form row (`_is_blank_percent_effort_row`) is
        skipped: it neither blocks that nor, alone, consumes an entry. Each row is parsed and activity-mapped FIRST: an unmapped activity may still be
        the source table's own header row (`_is_percent_effort_header_row`,
        checked regardless of cell count -- the real 13-CV corpus header has
        4, uid 1FRABQ), consumed with nothing written. Only a MAPPED
        activity is then checked for a non-empty 4th+ cell
        (`_percent_effort_row_has_extra_cells`), before a percent and a
        known template row are both required to write.

        A second candidate for an already-written activity is consumed
        WITHOUT a second write only when its percent matches what's already
        written and its involves_trainees does too or is blank (a duplicate,
        e.g. 9TUVGW's T-coded/J-coded `Total | 100% |` copies, or #2218's
        second copy of the table with every Yes/No blank); otherwise it's a
        conflict, left unwritten AND unconsumed, and logged.

        Returns the entries written, a true duplicate, or the header row
        (#260, #294) -- anything else stays Appendix-bound.
        """
        candidates = [
            entry for entry in all_entries
            if _PERCENT_EFFORT_HIERARCHY_KEYWORD in ' '.join(entry.get('hierarchy', [])).upper()
            or entry.get('taxonomy_code') == _PERCENT_EFFORT_TAXONOMY_CODE
        ]
        if not candidates:
            return []

        header_idx = self._find_header_paragraph(_PERCENT_EFFORT_HIERARCHY_KEYWORD)
        if header_idx is None:
            header_idx = self._find_paragraph_with_text(_PERCENT_EFFORT_HIERARCHY_KEYWORD)
        if header_idx is None:
            logger.warning("Percent Effort: could not find the section header in the template; entries not written")
            return []

        table = self._find_table_after_paragraph(header_idx)
        if not _percent_effort_table_is_valid(table):
            logger.warning("Percent Effort: could not find a valid table after the section header; entries not written")
            return []

        row_index = _percent_effort_row_index(table)

        consumed = []
        written: dict[str, PercentEffortRow] = {}
        for entry in candidates:
            lines = [line for line in _percent_effort_rows(entry) if not _is_blank_percent_effort_row(line)]
            placed = [self._place_percent_effort_row(table, row_index, written, line) for line in lines]
            if placed and all(placed):
                consumed.append(entry)
        return consumed

    def _place_percent_effort_row(self, table: Table, row_index: dict[str, int],
                                  written: dict[str, PercentEffortRow], text: str) -> bool:
        """Write one source row `text` into its template row (recording it in
        `written`) by `_fill_percent_effort`'s rules; True when the row is
        consumed -- written, a true duplicate, or the header row."""
        parsed = _parse_percent_effort_row(text)
        if parsed is None:
            return False

        activity = _map_percent_effort_activity(parsed.activity)
        if activity is None:
            return _is_percent_effort_header_row(activity, parsed.percent, text)
        if parsed.percent is None:
            return False

        if _percent_effort_row_has_extra_cells(text):
            logger.warning("Percent Effort entry has an extra cell; entry not written: %r", text)
            return False

        row_idx = row_index.get(activity)
        if row_idx is None:
            logger.warning(
                "Percent Effort entry activity %r maps to %r, which has "
                "no row in the template table; entry not written",
                parsed.activity, activity)
            return False

        prior = written.get(activity)
        if prior is not None:
            if parsed.percent == prior.percent and parsed.involves_trainees in (None, prior.involves_trainees):
                return True  # a duplicate: it holds nothing the written row lacks (#2218)
            logger.warning(
                "Percent Effort: %s already written as %r; conflicting "
                "entry %r not written", activity, prior, parsed)
            return False

        self._write_percent_effort_row(table, row_idx, parsed)
        written[activity] = parsed
        return True

    def _write_percent_effort_row(self, table, row_idx: int, parsed: PercentEffortRow) -> None:
        """Write `parsed`'s percent (and Yes/No, if parsed) into the
        template's EXISTING row at `row_idx`. Never clears the table, never
        adds a row, never touches the header row (row 0 is never passed in
        here -- `_percent_effort_row_index` excludes it) -- only the two
        non-label cells of an already-fixed row.
        """
        row = table.rows[row_idx]
        if len(row.cells) > 1:
            row.cells[1].text = parsed.percent
            for para in row.cells[1].paragraphs:
                for run in para.runs:
                    _set_font(run)
        if parsed.involves_trainees is not None and len(row.cells) > 2:
            row.cells[2].text = parsed.involves_trainees
            for para in row.cells[2].paragraphs:
                for run in para.runs:
                    _set_font(run)
        self.stats['entries_inserted'] += 1


# The section codes `_fill_passthrough_sections` writes (E, G, J). This is
# the ONE home for that set: `generate()` threads it into the Appendix
# diversion reporting (#531) rather than `appendix.py` importing a peer
# (CODING_STANDARDS 1.3). A plain literal, not a docstring derivation -- the
# writer selects by hierarchy label, so there is no runtime structure to
# derive it from; `test_passthrough_codes_matches_pinned_value_and_its_own_docstring_source`
# pins it against the "Sections handled:" docstring so the two cannot drift.
PASSTHROUGH_CODES: frozenset[str] = frozenset({'E', 'G', 'J'})
