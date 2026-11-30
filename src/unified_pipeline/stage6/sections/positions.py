"""Section D: academic, hospital and other professional appointments (#398).

Three template tables (D1 academic, D2 hospital, D3 other) filled by one writer,
because the row shape is identical across them and only the source code list
differs.

Most of this module is not rendering. It is repair work on stage-4 output, and
it is why the section is this long for an 85-line writer:

- `_propagate_institution_to_subentries` -- source CVs indent sub-positions
  under an employer heading, and field extraction sees each bullet on its own,
  so the institution has to be carried forward in document order, over D1, D2
  and D3 together. It stops at a source-structure boundary
  (`_crosses_source_boundary`), skips a row whose dates rule it out as the
  parent (`_eligible_donor`, #1692) or sits beyond another code's employer
  (#2031), and records the parent it took each institution from.
- `_merge_grouped_appointments` -- the same appointment arrives split into a
  title-less "employer + dates" row and one or more date-less "title only"
  rows. Rendered straight that produces blank-TITLE rows, which read as
  active/"Present" once sorted, and blank-DATES rows. It merges only where
  `_is_one_appointment` finds evidence the two rows are one appointment;
  adjacency alone is not evidence.
- `_normalized_positions` -- the single place that decides how many rows a
  table gets: sort, drop a source column-header row, recover a tab-joined
  child appointment (`_child_position_records`) as a record of its own, and
  drop a record whose three cells (`_position_row_cells`) all come out empty,
  because an all-blank row is never correct output. The render loop is then
  one row per record, with no early return under it.

`_position_title` and `_position_has_dates` are the predicates that merge pass
reads each record through, and `_PLACEHOLDER_TITLES` is the column-header
vocabulary `_position_title` filters against -- field extraction emits "Title"
or "Role" as a title when the source CV had a table header there. All three are
reached only from this module.
"""
import logging
import math
import re
from bisect import bisect_right
from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType

try:
    from docx.table import Table
except ImportError as exc:
    raise ImportError(
        "python-docx is required for stage 6. Install with: pip install python-docx lxml"
    ) from exc

from unified_pipeline.core.credentials import CREDENTIALS
from unified_pipeline.core.render_check import entry_fragments
from unified_pipeline.core.two_digit_year import expand_two_digit_year

from ..formatting import (
    _set_font,
    format_date_for_section,
    format_date_range,
    with_extra_date_spans,
)
from ..normalization import _get_cleaned_institution_name
from ..parsing.dates import _OPEN_ENDED, _ends_strictly_before, _overlap_boundary
from ..parsing import (
    _dates_overlap_or_match,
    _get_entry_date_range,
    _is_table_header_entry,
    _parse_date_components,
    split_appointment_title,
)
from ..resolution import (
    _dates_rule_out_donor,
    _get_institution_location,
    _location_to_append,
)
from ..sorting import element_idx_sort_key, sort_entries_reverse_chronological
from ..supplementary import Revision, SubpointPlacement, write_row_subpoint

logger = logging.getLogger(__name__)

# One table cell as `_add_table_row_with_mixed_content` takes it: a list of
# (text, is_track_change, track_change_reason) runs.
CellContent = list[tuple[str, bool, str]]

# Section D taxonomy codes, in template table order (docs/CODING_STANDARDS.md
# §8.2): D1 Academic Appointments, D2 Hospital Appointments, D3 Other
# Professional Positions.
POSITION_TAXONOMY_CODES = ('D1', 'D2', 'D3')
ACADEMIC_APPOINTMENT_CODE, HOSPITAL_APPOINTMENT_CODE, OTHER_POSITION_CODE = POSITION_TAXONOMY_CODES

# Personal/Contact Information. A header contact block ("Professor, Department
# of ..., University of ...") is coded A, and may be the only place a CV states
# the owner's appointment (#1697). `_contact_block_appointments` renders its
# title as an Academic Appointments row when no position row already names it.
CONTACT_BLOCK_CODE = 'A'
# The A fields that go with its title into the appointment row: the rest of an
# A record is contact data (email, phone, address) and never reaches a
# position table.
_CONTACT_EMPLOYER_FIELDS = ('department', 'institution')
# Where one contact-block `title` string separates two posts.
_CONTACT_TITLE_SEPARATOR_RE = re.compile(r'[\n\t;]')
# A contact-block title stage 4 filled with the owner's post-nominals ("MD,
# PhD", "DO, FACP") names no post (#2001). It is credentials only when one
# word, periods dropped, is a degree or credential `core.credentials.
# CREDENTIALS` lists, and every word is a listed one or a post-nominal of a
# shape that list lacks. An acronym post ("CEO", "CMO, MD") is neither, so it
# keeps its row.
_CREDENTIAL_WORDS = frozenset(credential.replace('.', '') for credential in CREDENTIALS)
# A listed word counts only when abbreviation-shaped -- 2-6 letters, a capital
# first and another after it -- so a "Prof" or "Dr" stays a word of a post.
_CREDENTIAL_SHAPED_WORD_RE = re.compile(r'(?=(?:[a-z]*[A-Z]){2})[A-Z][A-Za-z]{1,5}')
# The suffix of a certified title: "PA-C", "ANP-BC".
_CERTIFICATION_SUFFIX = r'(?:BC|C)'
# Post-nominals the list lacks: the physical-therapist licence ("PT"), a
# fellowship ("FACS") or licence ("LCSW") but not a rank ("LTC", "LCDR",
# "LCOL"), a board ("ABPP", "BCPS"), a Royal College membership ("MRCP") or a
# certified title ("PA-C").
_UNLISTED_CREDENTIAL_RE = re.compile(
    rf'PT|(?:F|L(?!T|CDR|COL))[A-Z]{{2,4}}|(?:AB|BC|MR)[A-Z]{{1,3}}|[A-Z]{{2,5}}-{_CERTIFICATION_SUFFIX}')
# A title's words: split at commas, slashes and whitespace ("MD/PhD"), and at
# a hyphen ("MD-PhD") unless a certification suffix follows it.
_CREDENTIAL_WORD_SEPARATOR_RE = re.compile(rf'[,/\s]+|-(?!{_CERTIFICATION_SUFFIX}\b)')

# A start-only D row renders "<start>-Present" only when its source text
# leaves that year open ("2019 -", "2019 - present"), else the bare start
# (#1342, decision 2026-10-02, superseding #946's 2026-09-24 one). The CV's
# latest D1 row -- no later D1 row by start year -- is the faculty member's
# current rank and keeps "-Present" without a marker (`_latest_rank_rows`).
#
# #946: the academic-rank ladder the decision on the issue names, lowest
# first -- Instructor -> Assistant Professor -> Associate Professor ->
# Professor. A start-only D1 row renders the bare start, marker or not, when
# a higher rung in the same table starts the same year or later
# (`_superseded_rank_rows`). The word before "professor" -- or
# before a "clinical"/"research" qualifier in front of it -- picks the rung,
# so "Asst.", "Assoc." and "Assistant Clinical Professor" are not read as
# full Professor. "Associate Dean and Professor" is a Professor.
INSTRUCTOR_RANK, ASSISTANT_PROFESSOR_RANK, ASSOCIATE_PROFESSOR_RANK, PROFESSOR_RANK = range(4)
_INSTRUCTOR_RE = re.compile(r'\binstructor\b', re.IGNORECASE)
_PROFESSOR_RE = re.compile(
    r'(?:\b(assistant|asst|associate|assoc)\b\.?\s+(?:(?:clinical|research)\s+)?)?\bprofessor\b',
    re.IGNORECASE)
_PROFESSOR_PREFIX_RANKS = MappingProxyType({
    'assistant': ASSISTANT_PROFESSOR_RANK, 'asst': ASSISTANT_PROFESSOR_RANK,
    'associate': ASSOCIATE_PROFESSOR_RANK, 'assoc': ASSOCIATE_PROFESSOR_RANK,
})

# #476: glyphs that mark a tab-joined child fragment as its own
# career-progression row (a title promoted/re-titled within the same
# appointment -- see _tab_joined_child_fragments below).
_CHILD_BULLET_GLYPHS = ('•', '-', '–', '*')

# Key `_propagate_institution_to_subentries` writes on a record whose
# institution it filled in from a parent row, holding that parent's
# `element_idx_start`. It is the only record-to-record parent link this
# section has. The stage-4 records do carry `parent_code`/`parent_label`, but
# those name the taxonomy node a record was classified under, not a row above
# it, and `parent_idx` matches no other record's `element_idx_start` on any of
# the 361 records the farm's D lists hold (re-derive over a real `generate()`
# of every farm document). So the merge pass reads this key to tell an
# employer a record NAMED from one it INHERITED (#476 review items 1 and 2).
INHERITED_INSTITUTION_KEY = 'institution_propagated_from'

# A child fragment's own date range, e.g. "07/2002 - 06/2003" or
# "2002 - present" -- loose enough to accept the en/em dash the corpus uses
# interchangeably with a hyphen, strict enough that ordinary prose never
# matches (#476 measurement: the only farm entries with a tab followed by a
# bullet glyph are already this exact shape).
_CHILD_DATE_RANGE_RE = re.compile(
    r'^(\d{1,2}/\d{4}|\d{4})\s*[-–—]\s*'
    r'(\d{1,2}/\d{4}|\d{4}|present|current|ongoing)$',
    re.IGNORECASE,
)


def _split_child_date_range(fragment: str) -> tuple[str, str] | None:
    """(start, end) raw date strings out of a child fragment, or None when
    the fragment isn't shaped like a date range."""
    m = _CHILD_DATE_RANGE_RE.match(fragment.strip())
    return (m.group(1), m.group(2)) if m else None


def _tab_joined_child_fragments(text: str) -> list[tuple[str, tuple[str, str]]]:
    """Bullet-prefixed child appointments tab-joined onto a D1/D2/D3 entry's
    header row (#476) -- e.g. the -DAZFA D2 entry "...| 07/2002 - 12/2006\t*
    Attending Physician | 07/2002 - 06/2003\t* Attending Physician &
    Assistant Director | 06/2003 - 12/2006", which today renders only the
    header (positions.py is not an `entry_lines` call site; this is the
    tab-recovery path the issue names).

    `entry_fragments` flattens the whole text through '\\n', then '|', then
    '\\t' -- so a child's bullet-prefixed title and its own date range end up
    as ADJACENT fragments in the flat list even though the pipe split (which
    runs before the tab split) cuts across the tab boundary between the
    header's date field and the child's title. Scanning for a bullet-glyph
    fragment immediately followed by a date-range fragment recovers exactly
    the child unit, without re-deriving the tab/pipe nesting by hand.

    Gated on a literal tab in the raw text (not just the bullet+date shape)
    to keep this from ever firing on an entry that stage 4 already split
    into its own separate D-code records (MNZ7IA/ZZLKMA render the same
    Borman source as three such records, each with a bullet still in its raw
    text but no tab) -- the caller's duplicate-of-the-parent check is a
    second, independent guard for that case, not the only one.
    """
    if '\t' not in text:
        return []
    frags = entry_fragments(text)
    children = []
    i = 0
    while i < len(frags) - 1:
        frag = frags[i].strip()
        if frag[:1] in _CHILD_BULLET_GLYPHS:
            date_range = _split_child_date_range(frags[i + 1])
            if date_range:
                title = frag[1:].strip()
                if title:
                    children.append((title, date_range))
                i += 2
                continue
        i += 1
    return children


# Shortest text fragment that could name an employer -- anything below this is
# a stray delimiter or an initial, never an institution.
_MIN_INSTITUTION_FRAGMENT_CHARS = 3

# A source table's column header emitted as data ("Title", "Dates", "City").
_COLUMN_HEADER_FRAGMENT_RE = re.compile(r'^(title|institution|dates?|city|state|\d)')

# A fragment that opens with a label ending in ':' ("Proposed for Promotion
# to:", "Term:") is a line of a promotion form, not an employer's name: echoed
# into the Institution cell it printed the raw line (EBYSBC HTNNHG-01, VYICGW-06).
# A label that names an employer ("Institution:", "Hospital:") keeps its value.
_LABELLED_FRAGMENT_RE = re.compile(r'^([^:,\d]{1,40}):\s+')
_EMPLOYER_LABEL_RE = re.compile(
    r'\b(?:institution|employer|organi[sz]ation|affiliation|hospital|university|school)\b',
    re.IGNORECASE)

# A location at the END of a fragment: ", NY", ", New York", ", Qatar". Anchored
# on purpose -- a location in the middle of a fragment means the fragment is a
# whole record line, not an employer (#476 review item 5).
_LOCATION_TAIL_RE = re.compile(r',\s*(?:[A-Z]{2}|[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)\.?\s*$')

# A four-digit year anywhere in the fragment. An employer name does not carry
# one; a record line ("Aug 2019-Dec 2023, Associate Director, ...") does, and
# that is the shape the pre-#476 fallback would take for an institution.
_YEAR_IN_FRAGMENT_RE = re.compile(r'\b(?:19|20)\d{2}\b')

# The `extracted_fields` keys a recovered child appointment copies from its
# parent: every key `_position_row_cells` can read while building the
# Institution cell, so the child's employer cell comes out identical to the
# parent's whatever the record carries. `location` is on the list because
# `_get_institution_location` falls back to it when stage-5b enrichment names
# no city, and a child that did not copy it rendered the employer stripped of
# its city and state. Title and dates are deliberately absent: a child has its
# own. Enumerated rather than copied wholesale so a child still carries no
# classification, coverage or comment fields (#476).
_INHERITED_EMPLOYER_FIELDS = ('institution', 'organization', 'department', 'location')

# Point size of a duties continuation row (#1205): the body-text size every
# section writer sets on its runs (`formatting.docx._set_font`'s default), so
# the row reads as part of the table above it.
CONTINUATION_ROW_FONT_PT = 11


def _child_position_records(entry: dict) -> list[dict]:
    """The tab-joined child appointments of `entry`, as position records of
    their own (#476 review item 6).

    Rendering used to discover these mid-render, after the parent row had
    already been written, so the number of rows a section produced could not
    be read off its record list. They are recovered during normalization
    instead, and each one renders through the same `_add_position_row` as any
    other record.

    A child is the same appointment as its parent under a later title, so its
    record copies the parent's enrichment and every employer field the
    Institution cell reads (`_INHERITED_EMPLOYER_FIELDS`, which is that read
    set and not a subset of it), and its Institution cell therefore comes out
    identical to the parent's. It also carries the parent's
    `element_idx_start`, since the child is text of that one source element:
    the duties `_add_title_duties` splits off a child's title are the parent
    stage-4 entry's own sub-point (#1205). It copies nothing else: no
    classification, coverage or comment fields, so a child row carries no
    Word comments, which is what the pre-#476 child rows did by passing
    `entry=None`. `entry` itself is never modified.

    A child whose title and formatted dates are the parent's own is dropped:
    stage 4 sometimes promotes a bullet-prefixed fragment to its own record
    (MNZ7IA, ZZLKMA), and that record arrives here as its own parent. On the
    farm that drop is unreached, because the tab gate in
    `_tab_joined_child_fragments` already returns nothing for those records:
    over a real `generate()` of every farm document the scanner fires on one
    entry, -DAZFA's D2 record, and keeps both of the children it finds.
    """
    text = entry.get('text', '') or ''
    children = _tab_joined_child_fragments(text)
    if not children:
        return []
    fields = entry.get('extracted_fields', {}) or {}
    taxonomy_code = entry.get('taxonomy_code', ACADEMIC_APPOINTMENT_CODE)
    parent_title = PositionsSection._position_title(entry).lower()
    parent_dates = format_date_range(fields.get('start_date', ''),
                                     fields.get('end_date', ''), taxonomy_code)
    enrichment = entry.get('institution_enrichment')
    records = []
    for title, (start, end) in children:
        if (title.lower() == parent_title
                and format_date_range(start, end, taxonomy_code) == parent_dates):
            continue
        child_fields = {key: fields.get(key, '') for key in _INHERITED_EMPLOYER_FIELDS}
        child_fields.update({'title': title, 'start_date': start, 'end_date': end})
        records.append({
            'text': text,
            'taxonomy_code': taxonomy_code,
            'element_idx_start': entry.get('element_idx_start'),
            'institution_enrichment': dict(enrichment) if isinstance(enrichment, dict) else enrichment,
            'extracted_fields': child_fields,
        })
    return records


def _names_employer_and_location(part: str) -> bool:
    """True when a text fragment names an employer AND its location, as in
    "Lincoln Hospital, Bronx, NY".

    The pre-#476 fallback took any City/State-shaped text as an institution
    candidate, so a bare "Bronx, NY" -- or a "Smith, John" -- could become the
    employer of a record that had none (#476 review item 5). Require the
    location to be a tail on something else: three or more comma-separated
    components, the last two being city and state/country, and a head that
    carries a word. And reject any fragment carrying a year, which makes it
    one of the record lines the entry's text is a list of, not a name.
    """
    if not _LOCATION_TAIL_RE.search(part):
        return False
    if _YEAR_IN_FRAGMENT_RE.search(part):
        return False
    components = [component.strip() for component in part.split(',')]
    if len(components) < 3:
        return False
    return bool(re.search(r'[A-Za-z]{3}', ' '.join(components[:-2])))


def _unlabelled_employer_fragment(part: str) -> str:
    """`part` without its label when the label names an employer, '' when
    another label opens it, `part` itself when it has none."""
    label = _LABELLED_FRAGMENT_RE.match(part)
    if label is None:
        return part
    return part[label.end():] if _EMPLOYER_LABEL_RE.search(label.group(1)) else ''


def _institution_from_raw_text(text: str) -> str:
    """Last-resort employer for a record whose extracted fields and stage-5b
    enrichment both name none: the first tab- or newline-separated fragment of
    its raw text that names an employer and a location, '' when none does.

    Structured extraction and enrichment are preferred and the caller checks
    both before calling this (#476 review item 5); this only decides what
    counts as a candidate once they have come back empty.

    Tightening the candidate rule changes nothing the corpus can show: over a
    real `generate()` of every farm document this is reached on 7 records and
    returns '' on all 7, under the pre-#476 rule and this one alike. It is a
    guard on a path the farm does not exercise, not a measured repair.
    """
    if '\t' not in text and '\n' not in text:
        return ''
    for part in re.split(r'[\t\n]', text):
        part = part.strip()
        if len(part) < _MIN_INSTITUTION_FRAGMENT_CHARS:
            continue
        if _COLUMN_HEADER_FRAGMENT_RE.match(part.lower()):
            continue
        part = _unlabelled_employer_fragment(part)
        if part and _names_employer_and_location(part):
            return part
    return ''


def _source_hierarchy(entry: dict) -> tuple[str, ...]:
    """The record's stage-1b heading path, as a comparable tuple."""
    hierarchy = entry.get('hierarchy')
    if isinstance(hierarchy, (list, tuple)):
        return tuple(str(level) for level in hierarchy)
    return (str(hierarchy),) if hierarchy else ()


def _crosses_source_boundary(donor: dict, entry: dict) -> bool:
    """True when `entry` sits in a different block of the source CV than
    `donor`, so an employer carried forward from `donor` is out of scope.

    Two boundaries, both from the source structure rather than from document
    order (#476 review item 3): a different heading path, and a different
    source table. A heading paragraph followed by the table of roles beneath
    it is NOT a boundary -- same heading path, and only one of the two sits
    in a table.

    Coarse by construction: stage 1b gives many CVs a single heading for the
    whole document, and paragraph records carry no table index, so on those
    records this gate allows what it allowed before. It stops propagation
    where the source says there is a break, which is the case the pass could
    not see at all before -- not everywhere one might exist.
    """
    if _source_hierarchy(donor) != _source_hierarchy(entry):
        return True
    donor_table = donor.get('table_index')
    entry_table = entry.get('table_index')
    return (donor_table is not None and entry_table is not None
            and donor_table != entry_table)


def _title_key(title: str) -> str:
    """`title` for a compare: lowercased, whitespace collapsed, edge
    punctuation dropped."""
    return ' '.join(title.split()).strip(' .,;:').lower()


def _contact_titles(title: object) -> list[str]:
    """The titles one A record's `title` field holds: each string of a list,
    or a string split at a line break, tab or semicolon -- a contact block
    can state two posts ("Professor of X; Director of Y")."""
    values = title if isinstance(title, list) else [title]
    return [part.strip() for value in values if isinstance(value, str)
            for part in _CONTACT_TITLE_SEPARATOR_RE.split(value) if _title_key(part)]


def _names_only_credentials(title: str) -> bool:
    """True when `title` is a list of degree and credential abbreviations
    ("MD, PhD", "PsyD, ABPP"), not a post (#2001)."""
    words = [word for word in _CREDENTIAL_WORD_SEPARATOR_RE.split(title.replace('.', '')) if word]
    return (all(_is_credential_word(word) for word in words)
            and any(word in _CREDENTIAL_WORDS for word in words))


def _is_credential_word(word: str) -> bool:
    """True when `word` is an abbreviation-shaped degree or credential
    `CREDENTIALS` lists, or a post-nominal of a shape the list lacks."""
    return ((word in _CREDENTIAL_WORDS and bool(_CREDENTIAL_SHAPED_WORD_RE.fullmatch(word)))
            or bool(_UNLISTED_CREDENTIAL_RE.fullmatch(word)))


def _named_elsewhere(key: str, position_titles: set[str], other_texts: list[str]) -> bool:
    """True when a position record's title is `key`, or another record's
    text holds it as whole words: the CV already renders that post, as an
    appointment or in another section (a leadership role, say)."""
    pattern = re.compile(r'(?<!\w)' + re.escape(key) + r'(?!\w)')
    return key in position_titles or any(pattern.search(text) for text in other_texts)


def _contact_block_appointments(contact_entries: list[dict],
                                other_entries: list[dict]) -> list[dict]:
    """One new D1 record per title an A record states that the rest of the CV
    does not (#1697).

    *other_entries* is every non-A record. A title is dropped when it is
    only the owner's credentials (`_names_only_credentials`), when a D1, D2
    or D3 record's title equals it after `_title_key`, or any record's text
    holds it (`_named_elsewhere`); two A records with one title add one row.

    The new record carries only the A record's title, department and
    institution (`_CONTACT_EMPLOYER_FIELDS`), never its text, so no contact
    line can reach the table. The A records are not modified.
    """
    position_titles = {_title_key(PositionsSection._position_title(entry))
                       for entry in other_entries
                       if entry.get('taxonomy_code') in POSITION_TAXONOMY_CODES}
    other_texts = [_title_key(entry.get('text') or '') for entry in other_entries]
    rows = []
    for entry in contact_entries:
        fields = entry.get('extracted_fields') or {}
        for title in _contact_titles(fields.get('title')):
            if _names_only_credentials(title):
                continue
            if _named_elsewhere(_title_key(title), position_titles, other_texts):
                continue
            position_titles.add(_title_key(title))
            appointment = {key: fields[key] for key in _CONTACT_EMPLOYER_FIELDS
                           if isinstance(fields.get(key), str) and fields[key].strip()}
            rows.append({
                'taxonomy_code': ACADEMIC_APPOINTMENT_CODE,
                'element_idx_start': entry.get('element_idx_start'),
                'text': '',
                'extracted_fields': {'title': title, **appointment},
            })
    return rows


def _entry_employer(entry: dict) -> str:
    """The record's employer, lowercased for comparison, '' when it has none.
    D3 records carry it as `organization` rather than `institution`."""
    fields = entry.get('extracted_fields', {}) or {}
    return (fields.get('institution') or fields.get('organization') or '').strip().lower()


def _inherited_institution(entry: dict) -> bool:
    """True when this record's institution was filled in from a parent row by
    `_propagate_institution_to_subentries`, which records the parent's element
    index. This is the explicit source parent/child link #476 review items 1
    and 2 ask for in place of physical adjacency.

    Membership, not truthiness: a parent whose own `element_idx_start` is
    missing still records the link, and the record still counts as having
    inherited."""
    return INHERITED_INSTITUTION_KEY in entry


def _employer_claim(entry: dict) -> str:
    """The employer this record itself named, '' when it named none.

    An inherited institution is not a claim: the record named no employer, it
    was given one by its parent. Keeping the two apart is what lets the merge
    refuse a pair whose employers genuinely disagree without also refusing a
    sub-position that never named an employer at all.
    """
    return '' if _inherited_institution(entry) else _entry_employer(entry)


def _employers_match(first: str, second: str) -> bool:
    """True when two employer strings are BOTH known and name one employer.

    A missing employer never matches (#476 review item 2): unknown is not
    "equal by default", it is no evidence at all. The comparison is on
    alphanumeric word sets, so punctuation and word order do not matter, and
    a sub-unit of the same employer -- "Lincoln Hospital" against "Lincoln
    Hospital, Department of Emergency Medicine" -- still matches by subset,
    which is the case the pre-#476 rule was written for. Two employers with
    no word in common never match.
    """
    words_first = set(re.findall(r'[a-z0-9]+', first.lower()))
    words_second = set(re.findall(r'[a-z0-9]+', second.lower()))
    if not words_first or not words_second:
        return False
    return words_first <= words_second or words_second <= words_first


def _same_source_element(first: dict, second: dict) -> bool:
    """True when two records came out of the SAME source paragraph or table cell.

    This is the structural evidence #476 review item 1 asks for in place of
    physical adjacency: two records sharing one `element_idx_start`, or one
    (table, row) cell, are a single source line that field extraction split,
    not two appointments that merely sit next to each other in the document.
    """
    idx = first.get('element_idx_start')
    if idx is not None and idx == second.get('element_idx_start'):
        return True
    cell = (first.get('table_index'), first.get('row_index'))
    return (cell[0] is not None and cell[1] is not None
            and cell == (second.get('table_index'), second.get('row_index')))


# A position's month/two-digit-year boundary, "07/00" (#1703).
_MONTH_SLASH_YY = re.compile(r'(\d{1,2})/(\d{2})')


def _span_extends_beyond(header: dict, titled: list[dict]) -> bool:
    """True only when the stated dates PROVE `header` starts before every
    titled row or ends after every one -- a span no titled row carries (#1703).

    Read at the CV's own granularity, like `_dates_overlap_or_match`: an
    unreadable boundary proves nothing, so the header is dropped as before.
    The shared parser leaves a bare mm/yy unread (it may be a day); on a
    position's start or end it is a month and year, as in TJDPJE's "07/00".
    """
    def boundary(date_str: str, *, is_end: bool) -> tuple[int, int | None] | object | None:
        parsed = _overlap_boundary(date_str, is_end=is_end)
        m = _MONTH_SLASH_YY.fullmatch(str(date_str or '').strip())
        if parsed is None and m and 1 <= int(m.group(1)) <= 12:
            return (expand_two_digit_year(int(m.group(2))), int(m.group(1)))
        return parsed

    def bounds(entry: dict) -> tuple:
        start, end = _get_entry_date_range(entry)
        return boundary(start, is_end=False), boundary(end, is_end=True)

    h_start, h_end = bounds(header)
    spans = [bounds(t) for t in titled]
    if h_start is None or h_end is None or any(None in span for span in spans):
        return False
    starts_earlier = all(t_start is not _OPEN_ENDED and _ends_strictly_before(h_start, t_start)
                         for t_start, _ in spans)
    ends_later = all(t_end is not _OPEN_ENDED
                     and (h_end is _OPEN_ENDED or _ends_strictly_before(t_end, h_end))
                     for _, t_end in spans)
    return starts_earlier or ends_later


def _is_one_appointment(first: dict, second: dict) -> bool:
    """True when there is evidence that two records are halves of ONE
    appointment. Document adjacency on its own is not evidence (#476 review
    items 1 and 2): in employment history a false merge invents a plausible
    appointment the CV never claimed and deletes the row it took the dates
    from, which is worse than leaving two rows unmerged.

    Three ways to qualify, weakest last:

    1. the two records came out of one source element — one line that field
       extraction split, so they cannot be two appointments;
    2. both records name an employer, and the two names match;
    3. one names an employer and the other named none but INHERITED one from
       a parent row, which `_propagate_institution_to_subentries` recorded —
       a sub-position under an employer heading, not a competing employer.

    Everything else fails closed, including the case the old rule was loosest
    on: two records that both name an employer and disagree, and two records
    that neither name nor inherit one. So does any pair that
    `_crosses_source_boundary` puts in different blocks of the source CV,
    whatever the rules above say: the institution carry already stops there
    (#476, #1692), and a merge across a heading change gave a title-only row
    the dates of a row under the next heading and dropped that row (#2031).

    Rule 3 is the one that is still evidence-thin, and deliberately so. A
    record inherits from the nearest preceding row that named an employer,
    which is not always the row it is then compared against, so the rule also
    admits a title-only row that inherited employer X sitting next to a
    bare-dates row naming employer Y. Requiring the two effective employers to
    match instead was tried and reverted: the #156 fixture (I5NKUG) is exactly
    that shape and the merge there is the RIGHT one -- "Staff Nurse", which
    inherited "New York Presbyterian Hospital", merges with the bare-dates row
    of "Medical/Surgical Unit", a ward inside it that shares no word with its
    name. Refusing on the name mismatch put back the title-less dated row that
    issue is about. The stage-4 fields cannot tell a ward of the inherited
    employer from a different employer, so the merge stands and
    `_merge_grouped_appointments` counts it instead (the `unmatched_employer`
    tally there).
    """
    if _crosses_source_boundary(first, second):
        return False
    if _same_source_element(first, second):
        return True
    claim_first, claim_second = _employer_claim(first), _employer_claim(second)
    if claim_first and claim_second:
        return _employers_match(claim_first, claim_second)
    if claim_first or claim_second:
        return _inherited_institution(first) or _inherited_institution(second)
    return False


def _names_own_employer(entry: dict) -> bool:
    """True when the record names an employer itself (not inherited).

    Read over records of EVERY code, not only D rows, so it does not assume
    a string: a G record can carry a list of organizations, and treating it
    as text failed the whole positions section."""
    if _inherited_institution(entry):
        return False
    fields = entry.get('extracted_fields') or {}
    for key in ('institution', 'organization'):
        value = fields.get(key)
        if value.strip() if isinstance(value, str) else value:
            return True
    return False


def _source_employers(entries_by_code: Mapping[str, list[dict]]) -> list[tuple[tuple[float, float], str]]:
    """`_source_order_keys`, each key paired with the employer its record
    names: what the institution carry checks a separating record against
    (#2031). An employer that is not a string (a G record's list of
    organizations) pairs with '', which matches nothing."""
    employers = []
    for entries in entries_by_code.values():
        for entry in entries:
            if _names_own_employer(entry):
                fields = entry.get('extracted_fields') or {}
                employer = fields.get('institution') or fields.get('organization')
                employers.append((element_idx_sort_key(entry.get('element_idx_start')),
                                  employer if isinstance(employer, str) else ''))
    return sorted(employers)


def _source_order_keys(entries_by_code: Mapping[str, list[dict]]) -> list[tuple[float, float]]:
    """The document-order key of every record, over all codes, that names an
    employer of its own, sorted -- what `_separated_in_source` searches.

    Only those: a stray heading fragment or a line of duties between an
    employer row and its roles is noise stage 2 cut out of the same block
    (I5NKUG's "EXPERIENCE" line, #156), not a nearer parent. A record with no
    known element index keys to infinity and sorts last, where it can never
    fall strictly between two known positions."""
    return [key for key, _employer in _source_employers(entries_by_code)]


def _separated_in_source(first: dict, second: dict,
                         source_keys: list[tuple[float, float]]) -> bool:
    """True when a record naming an employer sits strictly between `first`
    and `second` in document order (#2031).

    The merge pass sees one taxonomy code at a time, so two rows it finds
    side by side can have other employers between them in the source: in
    IXJMKS a dated consultancy row and a later title-only row are separated
    by three advisory-board rows coded elsewhere, each naming its own
    organization. A row under those is not a role held at the one before
    them.

    An unknown element index proves nothing, so it never separates.
    """
    low, high = sorted((element_idx_sort_key(first.get('element_idx_start')),
                        element_idx_sort_key(second.get('element_idx_start'))))
    if math.isinf(high[0]):
        return False
    nearest_after_low = bisect_right(source_keys, low)
    return nearest_after_low < len(source_keys) and source_keys[nearest_after_low] < high


def _mergeable(first: dict, second: dict, source_keys: list[tuple[float, float]]) -> bool:
    """True when `_merge_grouped_appointments` may join two rows it found side
    by side: no employer-naming record sits between them in the source, and
    `_is_one_appointment` finds them one appointment."""
    return (not _separated_in_source(first, second, source_keys)
            and _is_one_appointment(first, second))


def _copy_dates(src: dict, dst: dict) -> None:
    """Copy `src`'s dates onto `dst`, only when `dst` carries none of its own."""
    src_f = src.get('extracted_fields', {}) or {}
    dst_f = dst.get('extracted_fields')
    if not dst_f:
        dst['extracted_fields'] = dst_f = {}
    if not (dst_f.get('start_date') or dst_f.get('end_date')):
        dst_f['start_date'] = src_f.get('start_date', '')
        dst_f['end_date'] = src_f.get('end_date', '')


# An employer naming only a unit inside some organization, and not the
# organization: "School of Health Professions", "Department of Medicine".
# Without a parent it is no evidence of ANOTHER employer between a row and its
# parent (web204: a School of the parent university's, coded O, sat between
# the university's row and a title-only role there, #2031).
_SUB_UNIT_LEAD_RE = re.compile(
    r'^\W*(?:the\s+)?(?:school|college|department|division|cent(?:er|re)|institute'
    r'|office|program(?:me)?|section|unit|faculty)\s+(?:of|for|in|on)\s', re.IGNORECASE)
# What names the parent beside the unit: a separate part ("..., University of
# X", "X - Y") or an "at", or a university or hospital in the name itself.
_PARENT_NAMED_RE = re.compile(
    r'[,;/()]|\s[-\u2013\u2014]\s|\b(?:at|universit\w*|hospital)\b', re.IGNORECASE)


def _names_only_a_sub_unit(employer: str) -> bool:
    """True when `employer` names a unit (School/Department/Center/... of
    something) and no organization it belongs to."""
    return bool(_SUB_UNIT_LEAD_RE.match(employer)) and not _PARENT_NAMED_RE.search(employer)


def _carry_separated(donor: dict, entry: dict,
                     source_employers: list[tuple[tuple[float, float], str]]) -> bool:
    """True when a record naming ANOTHER employer than `donor`'s sits between
    `donor` and `entry` (`_separated_in_source`, #2031). One naming the
    donor's employer (`_employers_match`) is a role there, and one naming only
    a sub-unit names no other employer: neither separates."""
    donor_employer = _entry_employer(donor)
    keys = [key for key, employer in source_employers
            if not _names_only_a_sub_unit(employer) and not _employers_match(employer, donor_employer)]
    return _separated_in_source(donor, entry, keys)


def _eligible_donor(donors: list[dict], entry: dict,
                    source_employers: list[tuple[tuple[float, float], str]]) -> dict | None:
    """The nearest of `donors` (in document order) that sits in `entry`'s
    source block and whose dates do not rule it out as `entry`'s parent, None
    when none qualifies (#1692). The block check is per donor: the list can
    reach back past a heading change that no blank record sat on.

    Nor is a donor eligible with a record of `source_employers` naming
    another employer between it and `entry` (`_carry_separated`, #2031), and
    the scan ends there: `entry` sits under that other employer, not under
    any donor before it."""
    for donor in reversed(donors):
        if _carry_separated(donor, entry, source_employers):
            return None
        if _crosses_source_boundary(donor, entry):
            continue
        if not _dates_rule_out_donor(donor, entry):
            return donor
    return None


def _inherit_institution(donor: dict, entry: dict) -> None:
    """Give `entry`, which named no institution, `donor`'s institution and its
    stage-5b enrichment, and record which row it came from."""
    fields = entry.get('extracted_fields')
    if not fields:
        entry['extracted_fields'] = fields = {}
    donor_fields = donor.get('extracted_fields') or {}
    fields['institution'] = donor_fields.get('institution') or donor_fields.get('organization')
    # Record which row it came from. Two passes need it: the propagation only
    # to be honest about provenance, and the merge pass to tell an inherited
    # institution from an employer the record named itself (#476 review items
    # 1 and 2).
    entry[INHERITED_INSTITUTION_KEY] = donor.get('element_idx_start')
    enrichment = donor.get('institution_enrichment')
    if not enrichment or entry.get('institution_enrichment'):
        return
    if isinstance(enrichment, Mapping):
        entry['institution_enrichment'] = dict(enrichment)
    else:
        # A non-Mapping (list, str, ...) shouldn't reach here, but stage 5b is
        # an LLM output and one malformed run is enough (#743). Treat it like
        # no enrichment to inherit rather than failing the section.
        logger.warning(
            "institution_enrichment is %s, not a mapping; "
            "treating as absent for propagation",
            type(enrichment).__name__)


def _academic_rank(title: str) -> int | None:
    """The highest ladder rung `title` names, or None for a title on no rung
    ("Core Faculty", "Chair")."""
    ranks = [_PROFESSOR_PREFIX_RANKS.get((m.group(1) or '').lower(), PROFESSOR_RANK)
             for m in _PROFESSOR_RE.finditer(title)]
    if _INSTRUCTOR_RE.search(title):
        ranks.append(INSTRUCTOR_RANK)
    return max(ranks, default=None)


def _superseded_rank_rows(records: list[dict]) -> set[int]:
    """Indexes of the D1 records in one table whose start-only date renders
    as the bare start rather than "<start>-Present" (#946).

    A D1 record qualifies when it has a start and no end, its title is on the
    rank ladder, and another D1 record in the same table holds a higher rung
    whose start year is the same or later -- the promotion ended it, even
    though the source gave it no end date. Every other record, non-rank
    titles included, keeps the default.
    """
    ranked = []
    for index, record in enumerate(records):
        if record.get('taxonomy_code') != ACADEMIC_APPOINTMENT_CODE:
            continue
        fields = record.get('extracted_fields', {}) or {}
        rank = _academic_rank(str(fields.get('title') or ''))
        start_year = _start_year(record)
        if rank is not None and start_year is not None:
            ranked.append((index, rank, start_year, bool(fields.get('end_date'))))
    return {index for index, rank, start_year, has_end in ranked
            if not has_end and any(other_rank > rank and other_start >= start_year
                                   for _, other_rank, other_start, _ in ranked)}


def _start_year(record: dict) -> int | None:
    """The year of a record's start date, None when it has none."""
    fields = record.get('extracted_fields', {}) or {}
    return _parse_date_components(str(fields.get('start_date') or ''))[0]


#: A title that names a visit, not a rank the faculty member holds: "Visiting
#: Professor", "Visiting Scholar". Such a D1 row is never the CV's current
#: rank, so it follows the source-open-marker rule like any other D row
#: (batch KFUTTD, EGHJRK 74, #1342: a one-year visit headed Academic
#: Appointments as "<year>-Present").
_VISITING_TITLE_RE = re.compile(r'\bvisiting\b', re.IGNORECASE)


def is_visiting_title(title: object) -> bool:
    """Whether an appointment title names a visit (`_VISITING_TITLE_RE`).
    Read by the doctor's date_cell_shape lint too, so the row stage 6 denies
    the latest-rank "-Present" is the row the lint stops exempting."""
    return bool(_VISITING_TITLE_RE.search(str(title or '')))


def _latest_rank_rows(records: list[dict]) -> set[int]:
    """Indexes of the D1 records in one table that hold the latest D1 start
    year: the CV's current rank, whose start-only date keeps "-Present"
    without an open marker (#1342, decision 2026-10-02). Rows tied on that
    year are all kept, the same reading as the doctor's date_cell_shape
    lint (`DATE_CELL_LATEST_RANK_CODE`). A visiting title among them is not
    kept (`is_visiting_title`); it leaves the latest year as it was, so no
    earlier row gains "-Present" in its place."""
    years = {index: _start_year(record) for index, record in enumerate(records)
             if record.get('taxonomy_code') == ACADEMIC_APPOINTMENT_CODE}
    known = [year for year in years.values() if year is not None]
    if not known:
        return set()
    latest = max(known)
    return {index for index, year in years.items() if year == latest
            and not is_visiting_title((records[index].get('extracted_fields') or {}).get('title'))}


def _position_row_cells(entry: dict, superseded: bool = False,
                        latest_rank: bool = False) -> tuple[CellContent, CellContent, CellContent]:
    """The Title / Institution / Dates cell contents of one position row.

    Split out of `_add_position_row` so that the decision to render a record
    and the rendering of it read the SAME cells: `_normalized_positions` drops
    a record whose three cells all come out empty, and a predicate that
    re-derived the cells by hand could disagree with the renderer and drop a
    row that would have carried content.

    Each cell is the `(text, is_track_change, reason)` run list that
    `_add_table_row_with_mixed_content` takes. Reads the record only.
    `superseded` renders a start-only date as the bare start
    (`_superseded_rank_rows`, #946). Otherwise a start-only date renders
    "<start>-Present" when `latest_rank` is set (`_latest_rank_rows`) or the
    entry's text leaves the start year open, else the bare start (#1342).
    """
    fields = entry.get('extracted_fields', {}) or {}

    title, _duties = _appointment_title_parts(entry)
    # D3 entries often use 'organization' instead of 'institution' in field extraction
    raw_institution = fields.get('institution', '') or fields.get('organization', '')
    department = fields.get('department', '')

    # Structured sources first (#476 review item 5): the stage-5b cleaned
    # name, then the extracted field. The raw text is read only when both
    # come back empty -- the cleaned name already won over anything the
    # text scan produced, so consulting it first drops a scan whose result
    # was going to be discarded, and nothing else.
    # Don't overwrite valid extracted institutions like "Weill Cornell Medical College"
    # just because they don't include city/state (that comes from enrichment)
    cleaned_institution = _get_cleaned_institution_name(entry)
    if not raw_institution and not cleaned_institution:
        raw_institution = _institution_from_raw_text(entry.get('text', ''))

    # Use LLM-cleaned institution name (strips embedded location); fall back to raw field
    institution = cleaned_institution or raw_institution

    # Build base institution string with department
    institution_base = institution
    if department:
        institution_base = f"{institution}, {department}"

    # Location from Stage 5b enrichment
    location, location_is_enriched = _get_institution_location(entry)

    # Get taxonomy code for this entry (D1, D2, or D3)
    taxonomy_code = entry.get('taxonomy_code', 'D1')

    # Dates - format according to D1/D2/D3 requirements (mm/yy - mm/yy)
    start = fields.get('start_date', '')
    end = fields.get('end_date', '')
    if superseded:
        dates = format_date_for_section(start, taxonomy_code)
    elif latest_rank:
        dates = with_extra_date_spans(format_date_range(start, end, taxonomy_code),
                                      fields, taxonomy_code)
    else:
        dates = with_extra_date_spans(
            format_date_range(start, end, taxonomy_code,
                              source_text=entry.get('text', '') or ''),
            fields, taxonomy_code)

    # Build cell contents with mixed normal/track-change content
    title_content = [(title, False, "")]

    # "University of Pittsburgh, Pittsburgh, PA" must not gain a second
    # ", Pittsburgh, PA"; "New York University" must still gain its
    # ", New York, NY" (#897); an employer ending in its city alone gains the
    # state alone (#2004) -- one shared tail predicate decides.
    location = _location_to_append(location, institution_base)

    if location and location_is_enriched:
        # Institution/dept is normal text, ", City, State" is track change
        if institution_base:
            institution_content = [
                (institution_base, False, ""),
                (f", {location}", True, "Institution Enrichment")
            ]
        else:
            institution_content = [(location, True, "Institution Enrichment")]
    elif location:
        institution_full = f"{institution_base}, {location}" if institution_base else location
        institution_content = [(institution_full, False, "")]
    else:
        institution_content = [(institution_base, False, "")]

    dates_content = [(dates, False, "")]

    return title_content, institution_content, dates_content


def _appointment_title_parts(entry: dict) -> tuple[str, str]:
    """`(role, duties)` of a position record's title: the Title column shows
    the role only, and duty prose stage 4 packed into `title` goes on a
    continuation row under the appointment (`split_appointment_title`, #1205).

    A placeholder title -- a source column header field extraction emitted as
    data ("Title" from "Title | Institution | Dates") -- reads as no title.
    """
    fields = entry.get('extracted_fields', {}) or {}
    title = fields.get('title') or ''
    if title.strip().lower() in PositionsSection._PLACEHOLDER_TITLES:
        return '', ''
    return split_appointment_title(title)


def _renders_no_content(cells: tuple[CellContent, ...]) -> bool:
    """True when every cell of the row would come out empty.

    Such a record has no title, no employer the renderer can resolve from any
    of its four sources, and no dates -- so its row is three blank cells in
    the delivered document, which is never correct output. A row that carries
    even one populated cell is legitimately sparse and is kept: the binding
    rule is that no row may lose its last populated cell.
    """
    return not any(text.strip() for cell in cells for text, _, _ in cell)


def _add_continuation_row(table: Table, text: str) -> None:
    """Append one row spanning the whole table that holds `text` as plain
    text: duty prose split off an appointment title (#1205), shown under the
    appointment's own row instead of in its Title column. Not counted in
    `entries_inserted` -- it is part of the record above it, not a record.
    """
    row = table.add_row()
    cell = row.cells[0].merge(row.cells[-1]) if len(row.cells) > 1 else row.cells[0]
    for extra in cell.paragraphs[1:]:  # merge() keeps one paragraph per cell
        extra._p.getparent().remove(extra._p)
    _set_font(cell.paragraphs[0].add_run(text), size=CONTINUATION_ROW_FONT_PT)


class PositionsSection:
    """Section D writers, mixed into `WCMTemplateGenerator`."""

    @staticmethod
    def _propagate_institution_to_subentries(
            entries: list[dict], verbose: bool = False,
            source_employers: list[tuple[tuple[float, float], str]] | None = None) -> list[dict]:
        """Fill blank institutions from the nearest preceding entry that could be their parent.

        Source CVs often list sub-positions as indented bullets under a parent
        institution.  Stage 4 field extraction treats each bullet as a separate
        entry but can't see the parent's institution.  This forward-propagates
        institution (and its enrichment data) in document order so sub-entries
        inherit their parent context.

        Document order alone is not enough to say two records belong together
        (#476 review item 3): if extraction loses an institution boundary, an
        employer would otherwise stay in scope for every later record in the
        list. `_crosses_source_boundary` stops the carry at a heading-path or
        source-table change, and the carried employer is dropped there rather
        than resumed after the unrelated record. Each filled-in institution
        records its parent under `INHERITED_INSTITUTION_KEY`, which is also
        what `_is_one_appointment` reads to tell an inherited institution from
        one the record named itself.

        Nor is "the nearest record that named one" (#1692). `_eligible_donor`
        skips a record whose dates rule it out as the parent, so a 1975-1976
        position does not lend its employer to a 1981 appointment; it takes the
        nearest earlier one the dates allow, or nothing. And `_fill_positions`
        passes D1, D2 and D3 as ONE list, so an organization-only D3 row heading
        the D1 rows under it is the donor they see, not an older D1 employer.

        Nor across a record of another code that names another employer
        (#2031): `source_employers`, from `_source_employers`, are what
        `_eligible_donor` checks for one between donor and record (none given,
        nothing separates). Only a record with no dates of its own is
        separated: on the farm, every dated record a separation changed was a
        dated rank in one employer's list with that employer's leadership
        roles (coded O) listed between, and lost the right employer. So the
        position rows in the keys never separate either: an undated record
        takes the nearest donor in its block, and a dated-out donor the scan
        passes over (#1692) is only ever passed over for a dated one. A record
        that inherits nothing keeps its own fields and still renders.
        """
        if not entries:
            return entries
        source_employers = source_employers or []
        # Sort by document order (element_idx_start) to ensure parent comes first
        ordered = sorted(entries, key=lambda e: element_idx_sort_key(e.get('element_idx_start')))
        donors: list[dict] = []
        propagated = 0
        stopped = 0
        refused = 0
        for entry in ordered:
            fields = entry.get('extracted_fields', {}) or {}
            if fields.get('institution') or fields.get('organization'):
                donors.append(entry)
                continue
            if not donors:
                continue
            if _crosses_source_boundary(donors[-1], entry):
                # A different block of the source CV: the employers carried
                # this far are out of scope, and stay out — a later record is
                # not re-attached to them across the unrelated one.
                donors = []
                stopped += 1
                continue
            # Only a row with no dates of its own is ever separated: that is
            # the only row the merge's separation test governs, and a dated
            # row in a list of one employer's appointments takes that
            # employer past the leadership roles listed between (#2031).
            separators = [] if fields.get('start_date') or fields.get('end_date') else source_employers
            donor = _eligible_donor(donors, entry, separators)
            if donor is None:
                refused += 1
                continue
            _inherit_institution(donor, entry)
            propagated += 1
        if verbose and propagated > 0:
            logger.info("Propagated institution to %d sub-entries", propagated)
        if verbose and stopped > 0:
            logger.info("Stopped institution propagation at %d source-structure boundaries", stopped)
        if verbose and refused > 0:
            logger.info("Refused institution propagation to %d entries whose candidate parents ended before "
                        "they began or sat beyond another employer", refused)
        return entries

    # Title strings that field extraction sometimes emits when the source CV had
    # a column header instead of a real role (mirrors the filter in
    # ``_add_position_row``). Treated as "no title" for grouping purposes.
    _PLACEHOLDER_TITLES = frozenset({'title', 'position', 'role', 'name',
                                     'description', 'activity'})

    @classmethod
    def _position_title(cls, entry: dict) -> str:
        """Real title for a position entry, with column-header placeholders removed."""
        fields = entry.get('extracted_fields', {}) or {}
        title = (fields.get('title') or '').strip()
        if title.lower() in cls._PLACEHOLDER_TITLES:
            return ''
        return title

    @staticmethod
    def _position_has_dates(entry: dict) -> bool:
        """True if the entry carries any date of its own (start or end)."""
        fields = entry.get('extracted_fields', {}) or {}
        return bool(fields.get('start_date') or fields.get('end_date'))

    @classmethod
    def _merge_grouped_appointments(
            cls, entries: list[dict], verbose: bool = False,
            source_keys: list[tuple[float, float]] | None = None) -> list[dict]:
        """Reassemble appointments fragmented across title / employer rows.

        Source CVs commonly list one employer with a date range on its own line
        and the several roles held there on the lines beneath it (or vice-versa:
        a role line followed by the unit + date range).  Stage 4 field extraction
        treats each line as a separate entry, so the same appointment is split
        into a title-less "employer + dates" row and one or more date-less
        "title only" rows.  Rendered straight, that produces blank-TITLE rows
        (which read as active/"Present" once sorted) and blank-DATES rows.

        This pass works in document order on a single taxonomy-code list (run
        after institution propagation) and applies three general rules:

        Rule 2 (header + children): a title-less dated entry immediately followed
            by one or more title-only entries at the same employer is an employer
            header over the roles held there — copy its dates onto each child and
            drop the now-redundant bare header.
        Rule 1 (adjacent pair): a remaining title-only entry document-adjacent to
            a title-less dated entry (either order) is one appointment split in
            two — copy the dates onto the titled row and drop the bare dates row.
        Rule 3 (employer summary): a title-less dated header whose date span is
            already covered by an overlapping *titled* row at the same employer is
            redundant — drop it (but keep it if it is the only record).

        Rules 2 and 1 both require `_is_one_appointment` — a known, matching
        employer or a shared source element — on top of adjacency (#476 review
        items 1 and 2). Adjacency alone used to be enough, and a missing
        employer used to count as a match, so a title-only row could inherit
        the dates of an unrelated employer's row and delete it: that is a
        plausible appointment the CV never claimed, and it happens on the
        corpus farm today: one D1 pair, in 2082, whose two employers share no
        word. Re-derive it by logging every pair `_is_one_appointment` refuses
        over a real `generate()` of every farm document. Both merge sites call
        it only once the title/dates shape has already qualified the pair, so
        a refusal under Rule 1 -- which tested no employer at all before #476
        -- is exactly a merge the old rule made; a refusal under Rule 2 has to
        be read against that rule's own `same_employer` test, which counted a
        missing employer as a match. It is that one pair on the stage-4
        inputs and none on stage-5 or -5d, 2082 being a stage-4-only document.

        Both rules also refuse a pair with another employer-naming record
        between them in the source (`_separated_in_source`, over `source_keys`
        from `_source_order_keys`; none given, nothing separates), and
        `_is_one_appointment` refuses a pair across a source boundary (#2031).

        Rules 2 then 1 run as separate passes so a header is never mistaken for a
        lone adjacent dates row. Dates are only ever *copied into* a row that
        lacks them; an entry that already carries its own dates is never
        overwritten. No titles or dates are fabricated — a row stays blank if the
        group genuinely has no source.
        """
        if not entries or len(entries) < 2:
            return entries

        ordered = sorted(entries,
                         key=lambda e: element_idx_sort_key(e.get('element_idx_start')))
        source_keys = source_keys or []

        # Positions in `ordered`, never id() of the dicts (#476 review item 4):
        # the bookkeeping then reads as "row 4 was absorbed by row 3" -- the
        # thing the rules are actually about -- and a caller can reproduce it
        # without holding the same objects the pass ran on.
        dropped: set[int] = set()  # indices of header rows absorbed by children
        merged = 0
        # Merges that rest on rule 3 of `_is_one_appointment` alone: one row
        # inherited its employer from a parent row and the other names an
        # employer whose name does not match it. The pair is one appointment
        # when the named one is a ward or unit inside the inherited one (the
        # #156 fixture), and is not when it is a different employer -- a
        # distinction the stage-4 fields do not carry. Counted rather than
        # refused, so a run says how much of its merging rests on it.
        unmatched_employer = 0

        # Pass 1 — Rule 2: a title-less dated entry is an employer header; the
        # immediately-following title-only rows are the roles held there. Copy the
        # header's dates onto each child, then drop the redundant bare header.
        # A child must be evidently the header's own row: institution
        # propagation runs first and has already pushed the header's
        # institution onto its sub-rows, so a legitimate child arrives here
        # carrying that employer. A child whose employer is missing or
        # different ends the run instead of joining it -- unknown is not a
        # match (#476 review item 2). Done before Rule 1 so a header is never
        # mistaken for a lone adjacent dates row.
        for i, entry in enumerate(ordered):
            if i in dropped:
                continue
            if cls._position_title(entry) or not cls._position_has_dates(entry):
                continue
            children = []
            for j in range(i + 1, len(ordered)):
                if j in dropped:
                    continue
                nxt = ordered[j]
                # Separation is read against the row above (the header, or
                # the previous child); the appointment test against the header.
                if (cls._position_title(nxt) and not cls._position_has_dates(nxt)
                        and not _separated_in_source(children[-1] if children else entry,
                                                     nxt, source_keys)
                        and _is_one_appointment(entry, nxt)):
                    children.append(nxt)
                else:
                    break
            if children:
                for child in children:
                    _copy_dates(entry, child)
                    merged += 1
                    if not _employers_match(_entry_employer(entry),
                                            _entry_employer(child)):
                        unmatched_employer += 1
                dropped.add(i)

        # Pass 2 — Rule 1: a title-only row immediately adjacent (in document
        # order) to a remaining bare dates row, in either order, is one
        # appointment split across two lines (e.g. "Staff Nurse" /
        # "Medical/Surgical Unit (07/04-04/10)") -- but only where
        # `_is_one_appointment` finds the two halves actually related.
        # Adjacency alone is not the fingerprint (#476 review item 1); the
        # sub-unit/department case the loose rule was written for still
        # merges, because `_employers_match` matches a sub-unit against its
        # parent employer by word subset.
        def _date_neighbor(anchor: dict, j: int) -> int | None:
            """Index of a surviving bare-dates row at `j` that belongs to the
            same appointment as `anchor`, or None."""
            if not 0 <= j < len(ordered) or j in dropped:
                return None
            cand = ordered[j]
            if cls._position_title(cand) or not cls._position_has_dates(cand):
                return None
            if not _mergeable(anchor, cand, source_keys):
                return None
            return j

        for i, entry in enumerate(ordered):
            if i in dropped:
                continue
            if not cls._position_title(entry) or cls._position_has_dates(entry):
                continue
            neighbor = _date_neighbor(entry, i + 1)
            if neighbor is None:
                neighbor = _date_neighbor(entry, i - 1)
            if neighbor is not None:
                _copy_dates(ordered[neighbor], entry)
                dropped.add(neighbor)
                merged += 1
                if not _employers_match(_entry_employer(entry),
                                        _entry_employer(ordered[neighbor])):
                    unmatched_employer += 1

        # Rule 3: a title-less dated "employer summary" header whose date range is
        # already represented by titled sub-positions at the same employer is
        # redundant — its only content (institution + a date span) reappears, with
        # a title, on the rows beneath it.  Drop it so it does not render as a
        # blank-TITLE row.  Requires an overlapping *titled* sibling at the same
        # institution; a header with no such sibling is the sole record and kept.
        # So is a header that names its own employer and that the titled
        # siblings only partly cover (#1703): in
        # "07/00-05/10 Practice (Managing Partner 2005-2010)" the 2000-2005
        # employment is on the header alone, and dropping it loses that span.
        for i, entry in enumerate(ordered):
            if i in dropped:
                continue
            if cls._position_title(entry) or not cls._position_has_dates(entry):
                continue
            employer = _entry_employer(entry)
            if not employer:
                continue
            titled = [other for j, other in enumerate(ordered)
                      if j != i and j not in dropped
                      and cls._position_title(other) and cls._position_has_dates(other)
                      and _entry_employer(other) == employer
                      and _dates_overlap_or_match(entry, other)]
            # A header that only inherited its employer keeps the old drop: its
            # extra span is not on any employer the CV names for it (CBNXND 50).
            if titled and (_inherited_institution(entry)
                           or not _span_extends_beyond(entry, titled)):
                dropped.add(i)
                merged += 1

        if verbose and unmatched_employer:
            logger.info("%d merged row(s) matched no employer name; one row "
                         "had inherited its employer from a parent row", unmatched_employer)
        if not dropped:
            if verbose and merged:
                logger.info("    Merged dates into %s fragmented appointment rows", merged)
            return entries

        result = [e for k, e in enumerate(ordered) if k not in dropped]
        if verbose:
            logger.info("    Merged %s fragmented appointment row(s); "
                        "propagated dates to %s role row(s)", len(dropped), merged)
        return result

    def _fill_positions(self, entries_by_code: dict[str, list[dict]]) -> None:
        """Fill positions tables with track changes for enriched content.

        The WCM template has THREE separate position tables:
        1. Academic Appointments (D1) - faculty positions
        2. Hospital Appointments (D2) - clinical positions
        3. Other Professional Positions (D3) - non-academic positions

        Track changes are used for city/state from institution enrichment only.
        """
        d1_entries = entries_by_code.get(ACADEMIC_APPOINTMENT_CODE, [])
        d2_entries = entries_by_code.get(HOSPITAL_APPOINTMENT_CODE, [])
        d3_entries = entries_by_code.get(OTHER_POSITION_CODE, [])

        # Propagate institution from parent entries to blank sub-entries, over
        # the three codes at once: an organization-only D3 row is the parent of
        # the D1/D2 rows under it, which a per-code pass cannot see (#1692).
        # Then reassemble appointments that were fragmented into separate
        # title / employer+dates rows (see _merge_grouped_appointments).
        # The same records before the carry as after it: a record that
        # inherits names no employer of its own, so neither list holds it.
        source_employers = _source_employers(entries_by_code)
        source_keys = [key for key, _employer in source_employers]
        self._propagate_institution_to_subentries(
            d1_entries + d2_entries + d3_entries, verbose=self.verbose,
            source_employers=source_employers)
        for code, entry_list in zip(POSITION_TAXONOMY_CODES, (d1_entries, d2_entries, d3_entries)):
            merged = self._merge_grouped_appointments(entry_list, verbose=self.verbose,
                                                      source_keys=source_keys)
            if merged is not entry_list:
                entry_list[:] = merged
                entries_by_code[code] = entry_list
        # An appointment stated only in the header contact block (#1697).
        d1_entries = d1_entries + _contact_block_appointments(
            entries_by_code.get(CONTACT_BLOCK_CODE, []),
            [entry for code, entries in entries_by_code.items() if code != CONTACT_BLOCK_CODE
             for entry in entries])

        total_positions = len(d1_entries) + len(d2_entries) + len(d3_entries)
        if self.verbose:
            logger.info("Filling Positions (%s entries)...", total_positions)
            if d1_entries:
                logger.info("  D1 Academic: %s entries", len(d1_entries))
            if d2_entries:
                logger.info("  D2 Hospital: %s entries", len(d2_entries))
            if d3_entries:
                logger.info("  D3 Other: %s entries", len(d3_entries))

        # Fill Academic Appointments table (D1)
        acad_idx = self._find_header_paragraph("Academic Appointments")
        if acad_idx is not None and d1_entries:
            acad_table = self._find_table_after_paragraph(acad_idx)
            if acad_table:
                self._clear_table_data(acad_table, keep_header=True)
                self.stats['tables_populated'] += 1
                self._add_position_rows(acad_table, d1_entries)

        # Fill Hospital Appointments table (D2)
        hosp_idx = self._find_header_paragraph("Hospital Appointments")
        if hosp_idx is not None and d2_entries:
            hosp_table = self._find_table_after_paragraph(hosp_idx)
            if hosp_table:
                self._clear_table_data(hosp_table, keep_header=True)
                self.stats['tables_populated'] += 1
                self._add_position_rows(hosp_table, d2_entries)

        # Fill Other Professional Positions table (D3)
        other_idx = self._find_header_paragraph("Other Professional Positions")
        if other_idx is not None and d3_entries:
            other_table = self._find_table_after_paragraph(other_idx)
            if other_table:
                self._clear_table_data(other_table, keep_header=True)
                self.stats['tables_populated'] += 1
                self._add_position_rows(other_table, d3_entries)

        # Fallback: If no specific subsection tables found, use the generic PROFESSIONAL POSITIONS table
        if acad_idx is None and hosp_idx is None and other_idx is None:
            pos_idx = self._find_header_paragraph("PROFESSIONAL POSITIONS")
            if pos_idx is None:
                return

            table = self._find_table_after_paragraph(pos_idx)
            if not table:
                return

            self._clear_table_data(table, keep_header=True)
            self.stats['tables_populated'] += 1

            # Combine all and sort
            all_entries = d1_entries + d2_entries + d3_entries
            self._add_position_rows(table, all_entries)

    def _is_source_column_header(self, entry: dict) -> bool:
        """True for a source table's column-header row that field extraction
        emitted as a data record -- "Title | Institution | Dates" and the like.

        Lives here rather than in `_add_position_row` (#476 review items 6 and
        7): what does and does not become a row is a normalization decision,
        and taking it before rendering is what lets the render loop increment
        the row counter once per iteration with no early return under it.
        """
        fields = entry.get('extracted_fields', {}) or {}
        # Valid extracted fields win, even if the text looks like a header
        has_valid_fields = bool(
            fields.get('title') or
            fields.get('institution') or
            fields.get('organization') or
            (fields.get('start_date') and fields.get('end_date'))
        )
        if has_valid_fields:
            return False
        original_text = entry.get('text', '')
        if not _is_table_header_entry(original_text, ['title', 'institution', 'organization', 'dates', 'city', 'state', 'position']):
            return False
        if self.verbose:
            logger.info("Skipping position header entry: '%s...'", original_text[:50])
        return True

    def _normalized_positions(self, entries: list[dict]) -> list[dict]:
        """The position records a table renders, in rendered order.

        Everything that decides HOW MANY rows the section produces happens
        here (#476 review item 6): the reverse-chronological sort, dropping a
        source column-header row extraction mistook for data, recovering a
        tab-joined child appointment as a record of its own, immediately after
        the parent it came from, and dropping a record that would render three
        blank cells.

        So the caller is `for position in positions: self._add_position_row(...)`
        with nothing under it that can skip or add a row, and
        `entries_inserted` -- incremented once, at the end of
        `_add_table_row_with_mixed_content` (stage_6_word_template.py) --
        counts exactly one per physical row, child rows included (review item
        7). This method never modifies the records it is given.

        The blank-row drop is a content check, not a programming error, so it
        warns and counts rather than raising: stage 3b classifies the odd
        stray sentence into a D code, field extraction finds no title,
        employer or dates in it, and the record reaches here with nothing to
        put in any of the three columns. Rendering it puts an empty row in the
        delivered CV. Measured on the corpus farm at three rows, one record
        each in 6NGAYQ, NGFNYQ and SO2IVQ, the same three on stage-4, stage-5
        and stage-5d inputs alike, so the count is a property of the records
        and not of which stage a run reads them from. Re-derive it by summing
        `stats['blank_position_rows_skipped']` over a real `generate()` of
        every farm document: exercising this function on its own undercounts,
        because grouping records by the taxonomy code they were STORED with
        misses the ones stage 6 reroutes into a D code mid-render, which is
        what 6NGAYQ's is (stored `I`, rendered as D1).

        The three are not one shape. NGFNYQ's and SO2IVQ's lead their D1 list
        in document order, so no employer was ever carried onto them and they
        were three blank cells before this section grew a boundary check.
        6NGAYQ's is the opposite case, and the reason that check and this drop
        belong together: its record sits ~200 elements after the only D1 row
        it could have inherited from, under a different source heading, and it
        is the one record on the farm whose employer carry
        `_crosses_source_boundary` refuses. Before that check it rendered a row
        naming an employer its own text never mentions; after it, the record
        has nothing in any column and this drop is what keeps it out.
        """
        positions = []
        blank = 0
        for entry in sort_entries_reverse_chronological(entries):
            if self._is_source_column_header(entry):
                continue
            for record in (entry, *_child_position_records(entry)):
                if _renders_no_content(_position_row_cells(record)):
                    blank += 1
                    logger.warning(
                        "%s: position record at element %s has no title, "
                        "employer or dates; its row would be blank, dropping it",
                        record.get('taxonomy_code', ''),
                        record.get('element_idx_start'))
                    continue
                positions.append(record)
        if blank:
            self.stats['blank_position_rows_skipped'] = (
                self.stats.get('blank_position_rows_skipped', 0) + blank)
            if self.verbose:
                logger.info("Dropped %d position record(s) with no title, "
                             "employer or dates", blank)
        return positions

    def _add_position_rows(self, table: Table, entries: list[dict]) -> None:
        """Render a table's normalized position records, one row each, with
        the rank-ladder dates of `_superseded_rank_rows` (#946) and the
        latest D1 rank of `_latest_rank_rows` (#1342) decided over the whole
        table."""
        positions = self._normalized_positions(entries)
        superseded = _superseded_rank_rows(positions)
        latest_rank = _latest_rank_rows(positions)
        for index, position in enumerate(positions):
            self._add_position_row(table, position, superseded=index in superseded,
                                   latest_rank=index in latest_rank)

    def _add_position_row(self, table: Table, entry: dict, superseded: bool = False,
                          latest_rank: bool = False) -> None:
        """Render one normalized position record as one table row, plus a
        row of duties when its title holds them.

        Renders unconditionally: every record `_normalized_positions` yields
        becomes exactly one record row (#476 review item 7). Whether a record
        yields a row at all is decided there, against these same cells. A
        record whose title holds duty prose (#1205) also gets one full-width
        row under it, holding the duties split off the title
        (`_add_title_duties`); that row is part of the record, not another.
        """
        self._add_table_row_with_mixed_content(
            table,
            list(_position_row_cells(entry, superseded, latest_rank)),
            entry=entry
            )
        _role, duties = _appointment_title_parts(entry)
        if duties:
            self._add_title_duties(table, entry, duties)
            self.stats['appointment_title_duties_split'] = (
                self.stats.get('appointment_title_duties_split', 0) + 1)

    def _add_title_duties(self, table: Table, entry: dict, duties: str) -> None:
        """The duties split off `entry`'s title, on a row under its appointment
        row (the table's last row). With sub-points on (`supplementary_subpoints`
        and track changes, as `_add_supplementary_subpoints` requires) the row
        is the entry's tracked-deleted sub-point, recorded in `_subpoint_lines`
        and `_subpoint_entry_ids`, so the sub-point pass, the overflow routing
        and the #221 recovery all read the duties as already offered, and in
        `_subpoint_placements` for the sidecar, under the record's
        `taxonomy_code`, the code its table renders it as, and its
        `element_idx_start`, which a tab-joined child record
        (`_child_position_records`) takes from its parent.
        Otherwise it is a plain continuation row (#1641)."""
        if not (self.supplementary_subpoints and self.emit_track_changes):
            _add_continuation_row(table, duties)
            return
        revision = Revision(self._revision_id, datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ'))
        texts = (self._sanitize_run_text(duties),)
        self._subpoint_lines.append(write_row_subpoint(table.rows[-1]._tr, texts, revision))
        self._subpoint_entry_ids.add(id(entry))
        self._subpoint_placements.append(SubpointPlacement(
            entry.get('element_idx_start'), entry.get('taxonomy_code'), texts))
        self._revision_id = revision.next_id
        self.stats['track_changes_added'] += 1
