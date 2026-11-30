"""Section D (positions) tab/pipe child rows (#476, PR1 of the accuracy wave).

`positions.py` is not an `entry_lines` call site -- it never called the
ten-times-duplicated newline splitter the issue is about. What it has instead
is a narrower loss of the same shape: a D1/D2/D3 entry whose text carries a
tab-joined, bullet-prefixed child appointment after its header row renders
only the header. The confirmed instance on the corpus farm is the -DAZFA D2
entry below (`stage_5_enrichment/-DAZFA_..._enriched.json`): stage 4 extracted
fields for the header only, and the two child promotions --
"Attending Physician | 07/2002 - 06/2003" and "Attending Physician & Assistant
Director | 06/2003 - 12/2006" -- rendered nowhere. `_tab_joined_child_
fragments` (positions.py) recovers them from `entry_fragments`, gated on a
literal tab in the raw text.

MNZ7IA and ZZLKMA render the same Borman source pre-split by stage 4 into
three separate D2 entries (no tab in any one entry's text) and are the model
for what -DAZFA's rendering should now look like; `test_negative_control_
already_split_entry_is_unchanged` pins that this fix does not touch them.

The corpus fixture is one production shape, so it is the regression case and
not the specification: groups (b) and (c) state the cardinality contract on
synthetic fixtures instead -- parent + N valid children renders N + 1 rows,
in source order, for N = 1, 2 and 3, and a child that is malformed, that is
ordinary tab-separated prose, or that repeats its parent adds no row at all.

Groups (d) and (e) cover the rest of the section's repair work rather than the
fragment scanner: that one record yields exactly one rendered row and one
increment of `entries_inserted`, and that the two passes which rewrite stage-4
output -- institution propagation and appointment merging -- refuse to act
without evidence rather than falling back on document adjacency.

Group (f) is the other side of (e). A record can reach the renderer with no
title, no employer and no dates -- stage 3b routes a stray line to a D code
and stage 4 finds no field in it, or the employer that would have been carried
onto it is refused at a source-structure boundary -- and rendering it put
three blank cells into a delivered CV. The rule the group pins is two-sided: a
record with nothing to put in any column renders no row at all, and a row
carrying even one populated cell is kept.

The farm's own instances of it are the three the `_normalized_positions`
docstring names. Two, NGFNYQ and SO2IVQ, are a fieldless D1 record leading its
code list, so no employer was ever carried onto it and it was already three
blank cells before this branch. The third, 6NGAYQ, is this group's fixture
shape and the boundary half of it: a fieldless record ~200 elements past the
one row it could have inherited from, under a different source heading. It is
the only record on the farm where the propagation boundary stop fires.

Both counts need a real `generate()` of every farm document to see. 6NGAYQ's
record is stored under code `I` and reaches the D1 list only because stage 6
reroutes it mid-render, so a harness that groups records by the code they were
stored with misses it and reports two blank rows and no boundary stop at all.

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_positions_fragments.py -p no:cacheprovider
"""

import copy
import logging
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from docx import Document  # noqa: E402
from docx.oxml.ns import qn  # noqa: E402

from unified_pipeline.core.render_check import (  # noqa: E402
    entry_fragments,
    entry_lines,
)
from unified_pipeline.stage6.sections.positions import (  # noqa: E402
    INHERITED_INSTITUTION_KEY,
    _child_position_records,
    _contact_block_appointments,
    _employers_match,
    _institution_from_raw_text,
    _is_one_appointment,
    _position_row_cells,
    _names_only_a_sub_unit,
    _separated_in_source,
    _source_employers,
    _source_order_keys,
    _tab_joined_child_fragments,
)
from unified_pipeline.stage6.supplementary import SubpointPlacement  # noqa: E402
from unified_pipeline.stage_6_word_template import WCMTemplateGenerator  # noqa: E402

# The exact -DAZFA D2 entry text (stage_5_enrichment JSON), en-dash and bullet
# glyph verbatim.
BORMAN_D2_TEXT = (
    "Attending Physician, Department of Emergency Medicine | Lincoln Hospital, Bronx, NY | 07/2002 – 12/2006"
    "\t• Attending Physician | 07/2002 – 06/2003"
    "\t• Attending Physician & Assistant Director | 06/2003 – 12/2006"
)

# Farm-derived shapes with no tab-joined child (newline-only or pipe-only, or
# a stage-4-already-split header/child that carries a bullet but no tab).
NO_CHILD_CASES = [
    "Program\tOchsner Clinic Foundation\t2009 - 2018",
    "Role | Organization | 2013 - present",
    "Attending Physician | Lincoln Hospital, Bronx, NY | 07/2023 – Present",
    # MNZ7IA/ZZLKMA's own already-split child entry: a bullet immediately
    # followed by a pipe-date, but NO tab -- the gate this function's own
    # docstring names as the reason it must not fire here.
    "• Attending Physician | 07/2002 – 06/2003",
]

# The same four shapes as whole records: text, the fields stage 4 extracted
# for them, and the single row each must still render (test item 6 -- the
# helper returning no children does not by itself prove the record renders).
NO_CHILD_RENDER_CASES = [
    (NO_CHILD_CASES[0],
     {"title": "Program Director", "institution": "Quexley Clinic Foundation",
      "start_date": "2009", "end_date": "2018"},
     ["Program Director", "Quexley Clinic Foundation", "2009-2018"]),
    (NO_CHILD_CASES[1],
     {"title": "Consulting Physician", "institution": "Quexley Health Network",
      "start_date": "2013", "end_date": "present"},
     ["Consulting Physician", "Quexley Health Network", "2013-Present"]),
    (NO_CHILD_CASES[2],
     {"title": "Attending Physician", "institution": "Quexley General Hospital, Crab Hollow, ZQ",
      "start_date": "2023-07", "end_date": "Present"},
     ["Attending Physician", "Quexley General Hospital, Crab Hollow, ZQ", "07/23-Present"]),
    (NO_CHILD_CASES[3],
     {"title": "Attending Physician", "institution": None,
      "start_date": "2002-07", "end_date": "2003-06"},
     ["Attending Physician", "", "07/02-06/03"]),
]

# Synthetic employer and template anchors for the cardinality fixtures. No
# corpus name: these state the accepted input shape, and a production UID
# should not be the only specification of it (test item 8).
SYNTHETIC_EMPLOYER = "Quexley General Hospital, Crab Hollow, ZQ"
TABLE_ANCHORS = {
    "D1": "Academic Appointments",
    "D2": "Hospital Appointments",
    "D3": "Other Professional Positions",
}
GENERIC_TABLE_ANCHOR = "PROFESSIONAL POSITIONS"


def _positions_generator(anchor="Hospital Appointments"):
    """A generator whose document holds just one section anchor and an empty
    three-column table, ready for `_fill_positions`."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    gen.doc.add_paragraph("D. POSITIONS")
    gen.doc.add_paragraph().add_run(anchor).bold = True
    table = gen.doc.add_table(rows=1, cols=3)
    for i, header in enumerate(["Title", "Institution/Location", "Dates"]):
        table.rows[0].cells[i].text = header
    return gen, table


def _rendered_rows(table):
    return [[c.text for c in r.cells] for r in table.rows[1:]]


def _render_positions(entries, code="D2"):
    gen, table = _positions_generator(TABLE_ANCHORS[code])
    gen._fill_positions({code: entries})
    return _rendered_rows(table)


def _position_entry(idx, title, institution, hierarchy, start="", end=""):
    """A minimal D2 record: document position, title, employer and the source
    heading path propagation reads."""
    return {
        "element_idx_start": idx,
        "taxonomy_code": "D2",
        "hierarchy": hierarchy,
        "extracted_fields": {
            "title": title,
            "institution": institution,
            "start_date": start,
            "end_date": end,
        },
    }


def _institution_of(entry):
    return (entry.get("extracted_fields") or {}).get("institution") or ""


def _borman_entry():
    return {
        "text": BORMAN_D2_TEXT,
        "taxonomy_code": "D2",
        "extracted_fields": {
            "title": "Attending Physician, Department of Emergency Medicine",
            "institution": "Lincoln Hospital, Bronx, NY",
            "start_date": "2002-07",
            "end_date": "2006-12",
        },
    }


def _tab_joined_entry(children, title="Attending Physician",
                      institution=SYNTHETIC_EMPLOYER, start="2002-07",
                      end="2006-12", header_dates="07/2002 – 12/2006",
                      code="D2", idx=1):
    """A synthetic parent record whose text carries `children` -- each a
    (title, start, end) triple -- as bullet-prefixed, tab-joined fragments in
    the -DAZFA shape."""
    text = f"{title} | {institution} | {header_dates}" + "".join(
        f"\t• {child_title} | {child_start} – {child_end}"
        for child_title, child_start, child_end in children)
    return {
        "text": text,
        "taxonomy_code": code,
        "element_idx_start": idx,
        "extracted_fields": {
            "title": title,
            "institution": institution,
            "start_date": start,
            "end_date": end,
        },
    }


def _synthetic_row(title, dates, institution=SYNTHETIC_EMPLOYER):
    return [title, institution, dates]


# --- (a) no content the old split saw is lost or fabricated -----------------

def test_tab_joined_child_fragments_recovers_exactly_the_two_children():
    children = _tab_joined_child_fragments(BORMAN_D2_TEXT)
    assert children == [
        ("Attending Physician", ("07/2002", "06/2003")),
        ("Attending Physician & Assistant Director", ("06/2003", "12/2006")),
    ]
    # Every entry_lines "line" -- here there is exactly one, the whole blob,
    # since the text carries no literal newline -- is still fully accounted
    # for: nothing in the recovered children is absent from entry_fragments.
    assert entry_lines(BORMAN_D2_TEXT) == [BORMAN_D2_TEXT]
    frags = entry_fragments(BORMAN_D2_TEXT)
    for title, (start, end) in children:
        assert any(title in f for f in frags)
        assert any(start in f for f in frags)
        assert any(end in f for f in frags)


@pytest.mark.parametrize("count", [1, 2, 3])
def test_tab_joined_child_fragments_recovers_every_child_at_any_cardinality(count):
    """Pins the scanner's cardinality contract, which the two-child corpus
    fixture cannot state on its own: N bullet-prefixed children in the text
    come back as N children, whatever N is.

    A `>1 child` guard, or a loop that consumed one fragment too many after a
    match, would still satisfy the -DAZFA regression while dropping data.
    """
    children = [("Attending Physician", "07/2002", "06/2003"),
                ("Senior Attending Physician", "06/2003", "12/2004"),
                ("Interim Director", "01/2005", "12/2006")][:count]
    entry = _tab_joined_entry(children)

    assert _tab_joined_child_fragments(entry["text"]) == [
        (title, (start, end)) for title, start, end in children]


def test_no_tab_no_children_even_with_a_leading_bullet():
    """The gate is a literal tab, not just bullet-then-date-range -- this is
    what keeps MNZ7IA/ZZLKMA's already-split entries (a bullet-prefixed
    title immediately followed by its own pipe-date, no tab) untouched."""
    for case in NO_CHILD_CASES:
        assert _tab_joined_child_fragments(case) == [], f"unexpected children for {case!r}"


@pytest.mark.parametrize("tail", [
    "\tSupervised residents in the emergency department",   # ordinary prose
    "\t• Directed the residency programme year-round",      # bullet, no dates
    "\t• Interim Director | Summer 2005",                   # bullet, unparseable dates
    "\t• Interim Director 01/2005 – 12/2006",               # no pipe: one fragment
    "\t• | 01/2005 – 12/2006",                              # dates, no title
    "\t01/2005 – 12/2006",                                  # dates, no bullet
])
def test_a_tab_fragment_that_is_not_a_child_appointment_yields_nothing(tail):
    """Pins the boundary the tab gate draws (test items 4 and 5).

    The production gate is tab presence, so everything after a tab reaches
    the scanner. A fragment only becomes a child when it is bullet-prefixed,
    carries a title, and is immediately followed by a fragment that is
    wholly a date range: arbitrary tab-separated descriptions, and children
    missing a title or a parseable date, are dropped whole rather than
    recovered half-populated.
    """
    text = f"Attending Physician | {SYNTHETIC_EMPLOYER} | 07/2002 – 12/2006{tail}"
    assert _tab_joined_child_fragments(text) == []


def test_a_malformed_child_does_not_take_its_valid_siblings_with_it():
    """A child with an unparseable date range is skipped where it stands and
    the scan continues: the well-formed child after it is still recovered.

    Pinned because the scanner advances by one fragment on a non-match and by
    two on a match; an unconditional two-step would swallow the next child.
    """
    text = (f"Attending Physician | {SYNTHETIC_EMPLOYER} | 07/2002 – 12/2006"
            "\t• Interim Director | Summer 2005"
            "\t• Senior Attending Physician | 06/2003 – 12/2004")

    assert _tab_joined_child_fragments(text) == [
        ("Senior Attending Physician", ("06/2003", "12/2004")),
    ]


# --- (b) positive control: fails on dev today --------------------------------

def test_positive_control_borman_entry_gains_both_child_rows():
    """The -DAZFA D2 entry renders as three complete rows, asserted cell for
    cell: a row count plus a title check would pass on a regression that put
    the wrong institution or dates in a row, and two legitimate appointments
    may share a title, so per-row uniqueness is not the contract either.
    """
    assert _render_positions([_borman_entry()]) == [
        ["Attending Physician, Department of Emergency Medicine",
         "Lincoln Hospital, Bronx, NY", "07/02-12/06"],
        ["Attending Physician", "Lincoln Hospital, Bronx, NY", "07/02-06/03"],
        ["Attending Physician & Assistant Director",
         "Lincoln Hospital, Bronx, NY", "06/03-12/06"],
    ]


# --- (c) the cardinality contract, on synthetic fixtures ---------------------

def test_parent_with_one_child_renders_two_rows():
    """Parent + 1 valid child = 2 rows. The corpus fixture has two children,
    so an off-by-one that dropped the first child would still pass it."""
    entry = _tab_joined_entry([("Senior Attending Physician", "06/2003", "12/2006")])

    assert _render_positions([entry]) == [
        _synthetic_row("Attending Physician", "07/02-12/06"),
        _synthetic_row("Senior Attending Physician", "06/03-12/06"),
    ]


def test_parent_with_three_children_renders_four_rows():
    """Parent + 3 valid children = 4 rows, each carrying its own title and
    dates and the parent's employer. A `>1 child` guard would pass the
    two-child corpus fixture and drop the third child here."""
    entry = _tab_joined_entry([
        ("Attending Physician", "07/2002", "06/2003"),
        ("Senior Attending Physician", "06/2003", "12/2004"),
        ("Interim Director", "01/2005", "12/2006"),
    ])

    assert _render_positions([entry]) == [
        _synthetic_row("Attending Physician", "07/02-12/06"),
        _synthetic_row("Attending Physician", "07/02-06/03"),
        _synthetic_row("Senior Attending Physician", "06/03-12/04"),
        _synthetic_row("Interim Director", "01/05-12/06"),
    ]


def test_children_render_in_source_order_not_date_order():
    """Children follow their parent in the order the source text lists them.

    The section sorts records reverse-chronologically, and children are
    recovered after that sort, so a CV that lists its promotions newest-first
    keeps that order instead of having it reversed under the parent.
    """
    entry = _tab_joined_entry([
        ("Interim Director", "01/2005", "12/2006"),
        ("Senior Attending Physician", "06/2003", "12/2004"),
        ("Attending Physician", "07/2002", "06/2003"),
    ])

    assert [row[0] for row in _render_positions([entry])] == [
        "Attending Physician",           # the parent header row
        "Interim Director",
        "Senior Attending Physician",
        "Attending Physician",
    ]


@pytest.mark.parametrize("tail", [
    "\tSupervised residents in the emergency department",
    "\t• Directed the residency programme year-round",
    "\t• Interim Director | Summer 2005",
    "\t• | 01/2005 – 12/2006",
])
def test_no_valid_child_renders_the_parent_row_alone(tail):
    """The render-level half of the boundary: a tab fragment that is not a
    child appointment must not become a phantom position row.

    Asserted through `_fill_positions` rather than the scanner, because the
    row count is decided in normalization and a phantom row would be visible
    only here.
    """
    entry = _tab_joined_entry([])
    entry["text"] += tail

    assert _render_positions([entry]) == [
        _synthetic_row("Attending Physician", "07/02-12/06"),
    ]


def test_a_child_that_repeats_its_parent_is_not_rendered_twice():
    """A child whose title and formatted dates are the parent's own is
    dropped: stage 4 sometimes promotes a bullet-prefixed fragment to its own
    record, and that record arrives here as its own parent. This is the one
    documented exception to parent + N children = N + 1 rows."""
    entry = _tab_joined_entry([("Attending Physician", "07/2002", "12/2006")])

    assert _render_positions([entry]) == [
        _synthetic_row("Attending Physician", "07/02-12/06"),
    ]


def test_parent_without_an_institution_still_renders_its_child():
    """A child copies the parent's employer fields verbatim, so a parent with
    no employer yields a child with none -- an empty Institution cell on both
    rows, never a fabricated one, and never a child dropped for lack of it."""
    entry = _tab_joined_entry(
        [("Senior Attending Physician", "06/2003", "12/2006")], institution="")

    assert _render_positions([entry]) == [
        ["Attending Physician", "", "07/02-12/06"],
        ["Senior Attending Physician", "", "06/03-12/06"],
    ]


def test_multiple_parents_keep_their_own_children():
    """Two tab-joined parents in one table: each child follows its own parent
    and carries that parent's employer. A recovery pass that collected
    children globally, or attached them to the wrong record, would show up
    here as a row under the wrong employer."""
    recent = _tab_joined_entry(
        [("Senior Attending Physician", "06/2003", "12/2006")], idx=1)
    earlier = _tab_joined_entry(
        [("Staff Physician", "01/1997", "12/1998")],
        title="Resident Physician", institution="Norvale University Hospital, Crab Hollow, ZQ",
        start="1995-07", end="1998-12", header_dates="07/1995 – 12/1998", idx=2)

    assert _render_positions([recent, earlier]) == [
        _synthetic_row("Attending Physician", "07/02-12/06"),
        _synthetic_row("Senior Attending Physician", "06/03-12/06"),
        ["Resident Physician", "Norvale University Hospital, Crab Hollow, ZQ", "07/95-12/98"],
        ["Staff Physician", "Norvale University Hospital, Crab Hollow, ZQ", "01/97-12/98"],
    ]


@pytest.mark.parametrize("code", ["D1", "D2", "D3"])
def test_a_recovered_child_renders_in_its_own_code_table(code):
    """The same record shape through each of the three template tables.

    `_fill_positions` looks each table up by its own anchor paragraph and
    normalizes each code list separately, so child recovery has to be proved
    on all three routes, not only on the D2 one the corpus fixture uses.
    """
    entry = _tab_joined_entry(
        [("Senior Attending Physician", "06/2003", "12/2006")], code=code)

    assert _render_positions([entry], code=code) == [
        _synthetic_row("Attending Physician", "07/02-12/06"),
        _synthetic_row("Senior Attending Physician", "06/03-12/06"),
    ]


def test_a_recovered_child_renders_into_the_generic_positions_table():
    """The fourth route: a template with none of the three subsection anchors
    falls back to one combined PROFESSIONAL POSITIONS table, which normalizes
    D1 + D2 + D3 together. Recovery has to survive that path too."""
    gen, table = _positions_generator(GENERIC_TABLE_ANCHOR)
    entry = _tab_joined_entry([("Senior Attending Physician", "06/2003", "12/2006")])

    gen._fill_positions({"D2": [entry]})

    assert _rendered_rows(table) == [
        _synthetic_row("Attending Physician", "07/02-12/06"),
        _synthetic_row("Senior Attending Physician", "06/03-12/06"),
    ]


def test_a_d3_child_inherits_the_organization_field():
    """D3 records carry their employer as `organization`, not `institution`.
    A child copies both, so the D3 Institution cell is the parent's whatever
    field name it arrived under."""
    organization = "Quexley Medical Society, Crab Hollow, ZQ"
    entry = _tab_joined_entry(
        [("Board Chair", "01/2004", "12/2006")], title="Board Member",
        institution=organization, code="D3")
    entry["extracted_fields"] = {
        "title": "Board Member",
        "organization": organization,
        "start_date": "2002-07",
        "end_date": "2006-12",
    }

    assert _render_positions([entry], code="D3") == [
        ["Board Member", organization, "07/02-12/06"],
        ["Board Chair", organization, "01/04-12/06"],
    ]


def test_a_child_keeps_the_parent_location_field():
    """Pins the parent's `location` field onto the recovered child's row.

    `_get_institution_location` falls back to `extracted_fields['location']`
    when stage-5b enrichment names no city, and the child record copied
    institution, organization and department but not that field. The child row
    then named the employer without its city and state while the parent row
    directly above it kept them -- two rows of one appointment disagreeing
    about where it was.
    """
    entry = _tab_joined_entry([("Senior Attending Physician", "06/2003", "12/2004")],
                              institution="Norvale University Hospital")
    entry["extracted_fields"]["location"] = "Crab Hollow, ZQ"

    assert _render_positions([entry]) == [
        ["Attending Physician", "Norvale University Hospital, Crab Hollow, ZQ", "07/02-12/06"],
        ["Senior Attending Physician", "Norvale University Hospital, Crab Hollow, ZQ", "06/03-12/04"],
    ]


# The employer-field shapes a stage-4 position record arrives in. The
# Institution cell reads four fields and any subset of them can be populated,
# so the parent/child equality is asserted across the subsets rather than
# against whichever one a single fixture happens to use.
EMPLOYER_FIELD_SHAPES = [
    {"institution": "Norvale University Hospital"},
    {"institution": "Norvale University Hospital", "location": "Crab Hollow, ZQ"},
    {"organization": "Quexley Medical Society", "location": "Crab Hollow, ZQ"},
    {"institution": "Norvale University Hospital",
     "department": "Department of Emergency Medicine",
     "location": "Crab Hollow, ZQ"},
    {"location": "Crab Hollow, ZQ"},
]


@pytest.mark.parametrize("employer_fields", EMPLOYER_FIELD_SHAPES)
def test_a_child_institution_cell_is_the_parents_whichever_field_carries_it(employer_fields):
    """`_child_position_records` claims a child's Institution cell comes out
    identical to its parent's. That holds only while the record copies every
    field the cell reads, so the claim is asserted against the renderer itself
    -- the two cells, run lists and all -- across the employer-field subsets a
    stage-4 record arrives in, rather than against a list of field names that
    can silently fall behind the cell.
    """
    parent = _tab_joined_entry([("Senior Attending Physician", "06/2003", "12/2004")])
    parent["extracted_fields"] = {"title": "Attending Physician",
                                  "start_date": "2002-07", "end_date": "2006-12",
                                  **employer_fields}

    children = _child_position_records(parent)
    parent_cell = _position_row_cells(parent)[1]

    assert len(children) == 1
    assert any(text.strip() for text, _, _ in parent_cell)
    assert _position_row_cells(children[0])[1] == parent_cell


def test_recovery_does_not_mutate_the_supplied_entries():
    """Stage-4 records are pipeline data later stages read, so recovering a
    child must not write into the record it came from (test item 9).

    Scoped to the recovery path, which is what these entries exercise: the
    two repair passes deliberately write into the records they repair --
    institution propagation fills a blank employer in place, and the merge
    copies dates onto the row it keeps, both asserted in group (e). This
    fixture gives every record its own employer, title and dates so neither
    pass has anything to do and any difference is the recovery path's.
    """
    entries = [
        _tab_joined_entry([("Senior Attending Physician", "06/2003", "12/2006")], idx=1),
        _position_entry(2, "Chief Resident", "Norvale University Hospital, Crab Hollow, ZQ",
                        ["Hospital Appointments"], "1999-07", "2001-06"),
    ]
    before = copy.deepcopy(entries)

    rows = _render_positions(entries, code="D2")

    assert len(rows) == 3
    assert entries == before


# --- (c) negative control: a single-part entry is unchanged ------------------

def test_negative_control_single_part_entry_unchanged():
    entry = {
        "text": "Attending Physician | Weill Cornell Medicine, New York, NY | 07/2020 – Present",
        "taxonomy_code": "D2",
        "extracted_fields": {
            "title": "Attending Physician",
            "institution": "Weill Cornell Medicine, New York, NY",
            "start_date": "2020-07",
            "end_date": "Present",
        },
    }
    rows = _render_positions([entry])
    assert len(rows) == 1
    assert rows[0][0] == "Attending Physician"
    assert rows[0][2] == "07/20-Present"


def test_negative_control_already_split_entry_is_unchanged():
    """MNZ7IA/ZZLKMA's shape: the child was already promoted to its own D2
    entry by stage 4 (institution None, own start/end dates, bullet still in
    the raw text but no tab). Must render as exactly one row, not two."""
    entry = {
        "text": "• Attending Physician | 07/2002 – 06/2003",
        "taxonomy_code": "D2",
        "extracted_fields": {
            "title": "Attending Physician",
            "institution": None,
            "start_date": "2002-07",
            "end_date": "2003-06",
        },
    }
    rows = _render_positions([entry])
    assert len(rows) == 1
    assert rows[0][0] == "Attending Physician"
    assert rows[0][2] == "07/02-06/03"


@pytest.mark.parametrize("text,fields,expected", NO_CHILD_RENDER_CASES)
def test_an_entry_with_no_tab_joined_child_renders_exactly_one_row(text, fields, expected):
    """The render-level complement to `test_no_tab_no_children_even_with_a_
    leading_bullet`: the scanner returning no children proves the helper is
    quiet, not that the record still renders. Each of these shapes must come
    out as the single row it was before the recovery path existed.
    """
    entry = {"text": text, "taxonomy_code": "D2", "extracted_fields": dict(fields)}

    assert _render_positions([entry]) == [expected]


def test_an_already_split_child_beside_a_tab_joined_parent_is_not_duplicated():
    """Both shapes in one table (test item 7): a stage-4 record that is already
    its own row, and a parent whose child still has to be recovered from the
    text. The recovery path must add the parent's child once and leave the
    already-split record alone -- not duplicate it, not give it the other
    employer, not drop it.
    """
    parent = _tab_joined_entry([("Senior Attending Physician", "06/2003", "12/2006")], idx=1)
    already_split = _position_entry(
        2, "Chief Resident", "Norvale University Hospital, Crab Hollow, ZQ",
        ["Hospital Appointments"], "1999-07", "2001-06")

    assert _render_positions([parent, already_split]) == [
        _synthetic_row("Attending Physician", "07/02-12/06"),
        _synthetic_row("Senior Attending Physician", "06/03-12/06"),
        ["Chief Resident", "Norvale University Hospital, Crab Hollow, ZQ", "07/99-06/01"],
    ]


# --- (d) the rendering layer owns the row count ------------------------------

def test_entries_inserted_counts_one_per_rendered_row():
    """Pins the row-count invariant: `entries_inserted` is incremented exactly
    once per physical row, child rows included.

    A parent with two recovered children must leave the counter at 3. One
    (children not counted) or five (children counted at two levels) both mean
    the statistic no longer describes the document.
    """
    gen, table = _positions_generator()
    gen._fill_positions({"D2": [_borman_entry()]})
    assert len(table.rows) - 1 == 3
    assert gen.stats["entries_inserted"] == 3


@pytest.mark.parametrize("count", [1, 2, 3])
def test_entries_inserted_counts_child_rows_at_every_cardinality(count):
    """The same invariant across N: a parent with N valid children leaves the
    counter at N + 1, and the table holds exactly that many rows. Pinning one
    cardinality cannot tell a per-row increment from a per-record one."""
    children = [("Attending Physician", "07/2002", "06/2003"),
                ("Senior Attending Physician", "06/2003", "12/2004"),
                ("Interim Director", "01/2005", "12/2006")][:count]
    gen, table = _positions_generator()

    gen._fill_positions({"D2": [_tab_joined_entry(children)]})

    assert len(table.rows) - 1 == count + 1
    assert gen.stats["entries_inserted"] == count + 1


# --- (e) the repair passes fail closed ---------------------------------------

def test_institution_propagation_stops_at_unrelated_entries():
    """Pins that a carried-forward employer stops at a source-structure
    boundary instead of running to the end of the code list.

    Document order alone used to keep an employer in scope for every later
    record, so a record under a different source heading inherited it. The
    record under the other heading must stay empty, and so must the record
    after it -- the carry is dropped at the boundary, not resumed across it.
    """
    parent = _position_entry(1, "Chief of Service", "Lincoln Hospital",
                             ["Hospital Appointments"], "2001", "2004")
    sibling = _position_entry(2, "Attending Physician", "", ["Hospital Appointments"])
    unrelated = _position_entry(3, "Course Director", "", ["Teaching"])
    after = _position_entry(4, "Preceptor", "", ["Hospital Appointments"])

    WCMTemplateGenerator._propagate_institution_to_subentries(
        [parent, sibling, unrelated, after])

    assert _institution_of(sibling) == "Lincoln Hospital"
    assert _institution_of(unrelated) == ""
    assert _institution_of(after) == ""


@pytest.mark.parametrize("malformed_enrichment", [["a"], "abc", 7])
def test_propagation_survives_a_non_mapping_enrichment(malformed_enrichment, caplog):
    """#743: stage 5b is an LLM output, and `institution_enrichment` can come
    back as a list, a string, or another non-mapping instead of a dict. The
    parent-to-subentry carry used to call `dict(last_enrichment)` on whatever
    the parent held, which raises on a non-mapping (`ValueError` for a
    single-character list, `TypeError` for an int) and fails the
    Positions section, which `_render_section` then sends to the Appendix. It must instead treat the malformed value like no enrichment and
    keep propagating the institution name."""
    parent = _position_entry(1, "Chief of Service", "Lincoln Hospital",
                             ["Hospital Appointments"], "2001", "2004")
    parent["institution_enrichment"] = malformed_enrichment
    sub_entry = _position_entry(2, "Attending Physician", "",
                                ["Hospital Appointments"])

    with caplog.at_level(logging.WARNING):
        WCMTemplateGenerator._propagate_institution_to_subentries(
            [parent, sub_entry])

    assert _institution_of(sub_entry) == "Lincoln Hospital"
    assert "institution_enrichment" not in sub_entry
    assert "not a mapping" in caplog.text


def test_raw_text_employer_candidate_must_name_an_employer():
    """Pins the last-resort employer scan against City/State-shaped text.

    It used to take any fragment containing a "City, ST" pattern wherever it
    sat, so a bare location, a "Surname, Forename", or a whole date-prefixed
    record line became the Institution cell of a record that had no employer.
    A candidate must name something in front of a location tail, and must
    carry no year.
    """
    employer = "Attending Physician\tLincoln Hospital, Bronx, NY\t07/2002"
    assert _institution_from_raw_text(employer) == "Lincoln Hospital, Bronx, NY"

    for text in (
        "Attending Physician\tBronx, NY",                       # bare location
        "Reviewer\tMarblegate, Quenby",                         # a person
        "Aug 2019-Dec 2023, Associate Director, Institute of "
        "Speculative Metrics, Norvale University, Crab Hollow, ZQ\n"
        "Jan 2024-Present, Vice Chair",                         # record lines
    ):
        assert _institution_from_raw_text(text) == "", f"accepted {text!r}"


def test_a_labelled_form_line_is_never_echoed_as_the_employer():
    """EBYSBC HTNNHG-01, VYICGW-06: a promotion form's "Proposed for ...:" line
    reads as employer + location ("..., Traditional Track"), so the raw line
    printed in the Institution cell. A label that names an employer keeps
    its value, without the label."""
    for text in (
        "Proposed for Promotion to: Assistant Professor, Department of Widgets, Standard Track"
        "\tTerm: 2031 to 2034",
        "Proposed for Reappointment as: Associate Professor, Section of Gadgets, Educator Track"
        "\tTerm: 2031 - 2036",
    ):
        assert _institution_from_raw_text(text) == "", f"accepted {text!r}"
    assert (_institution_from_raw_text("Staff Physician\tHospital: Quexley Infirmary, Norvale, ZQ")
            == "Quexley Infirmary, Norvale, ZQ")
    # A colon after a comma or a digit does not end a label: the fragment is kept whole.
    for text in ("Staff Physician\tQuexley Infirmary, Unit: West, Norvale, ZQ",
                 "Staff Physician\tBuilding 4: Quexley Infirmary, Norvale, ZQ"):
        assert _institution_from_raw_text(text) == text.split("\t")[1], f"lost {text!r}"


def test_merge_needs_employer_evidence_not_adjacency():
    """Pins that the merge refuses a pair whose employers disagree.

    A title-only row next to a bare dates row used to take that row's dates
    and delete it whatever the two said about their employers, which invents
    an appointment the CV never claimed. Two employers with no word in common
    must leave both rows standing and the titled row date-less.
    """
    dated = _position_entry(1, "", "Quexley College", ["Hospital Appointments"],
                            "2019-09", "2021-06")
    titled = _position_entry(2, "Program Director", "Norvale University Medical College",
                             ["Hospital Appointments"])

    merged = WCMTemplateGenerator._merge_grouped_appointments([dated, titled])

    assert len(merged) == 2
    # the titled row keeps its own employer, and gains no dates from the other
    assert _institution_of(titled) == "Norvale University Medical College"
    assert not (titled["extracted_fields"].get("start_date")
                or titled["extracted_fields"].get("end_date"))


def test_merge_refuses_a_pair_that_names_no_employer_at_all():
    """Pins the other half of the same rule: a missing employer is not a match.

    Two records that neither name an employer nor inherited one from a parent
    row used to merge on adjacency alone, because the header test read two
    unknown employers as equal.
    """
    dated = _position_entry(1, "", "", ["Hospital Appointments"], "2002-07", "2006-12")
    titled = _position_entry(2, "Attending Physician", "", ["Hospital Appointments"])

    merged = WCMTemplateGenerator._merge_grouped_appointments([dated, titled])

    assert len(merged) == 2
    assert not (titled["extracted_fields"].get("start_date")
                or titled["extracted_fields"].get("end_date"))


# Employer strings a source CV produces that carry no word at all: an empty
# field, whitespace, and the dash or ampersand a table cell is left as when the
# CV had nothing to put there. Field extraction passes these through as an
# institution, so they arrive at the merge looking like a named employer.
NAMELESS_EMPLOYERS = ["", "   ", "-", "–", "—", "&", ", ,"]


@pytest.mark.parametrize("nameless", NAMELESS_EMPLOYERS)
def test_an_employer_with_no_word_in_it_matches_nothing(nameless):
    """Pins `_employers_match`'s first guard: an employer that names nobody is
    no evidence, in either argument position and against itself.

    The comparison is on word sets, so a value with no word in it produces an
    empty set, and every empty set is a subset of every other. Without the
    guard the subset test reads "unknown" as "equal to anything" -- the exact
    reading review item 2 asked to be replaced with a fail-closed one.
    """
    assert not _employers_match(nameless, "Lincoln Hospital")
    assert not _employers_match("Lincoln Hospital", nameless)
    assert not _employers_match(nameless, nameless)


def test_two_named_employers_still_match_by_word_subset():
    """The guard's positive control: refusing the nameless ones must not cost
    the sub-unit match the comparison exists for."""
    assert _employers_match("Lincoln Hospital",
                            "Lincoln Hospital, Department of Emergency Medicine")


def test_a_placeholder_employer_does_not_license_a_merge():
    """The same guard at the merge decision rather than in the helper.

    A source table that leaves its employer cell as a dash hands field
    extraction an institution with no word in it. That is a missing employer
    wearing a name, and it is no evidence that the row beside it is the same
    appointment: both rows must survive carrying what they came with. Read as
    a match, it copies the dates off one row onto the other and deletes it --
    an appointment the CV never claimed, which is the loss review item 2 is
    about.
    """
    dated = _position_entry(1, "", "Lincoln Hospital", ["Hospital Appointments"],
                            "2002-07", "2006-12")
    titled = _position_entry(2, "Attending Physician", "—", ["Hospital Appointments"])

    assert _render_positions([dated, titled], code="D2") == [
        ["", "Lincoln Hospital", "07/02-12/06"],
        ["Attending Physician", "—", ""],
    ]


def _rule_1_pair_resting_on_inheritance():
    """A title-only row that inherited employer X, then a bare-dates row
    naming employer Y: Rule 1 (adjacent pair) merges them on the inheritance
    alone, because the CV cannot say whether Y is a unit inside X."""
    return [
        _position_entry(1, "Chief of Service", "Quexley General Hospital",
                        ["Hospital Appointments"], "1998-01", "2001-12"),
        _position_entry(2, "Attending Physician", "", ["Hospital Appointments"]),
        _position_entry(3, "", "Norvale University Medical College",
                        ["Hospital Appointments"], "2002-07", "2006-12"),
    ]


def _rule_2_pair_resting_on_inheritance():
    """The same thin evidence through Rule 2 (header + children): the header
    named no employer and inherited one, and the role beneath it names a
    different employer. The donor's span holds the header's start, so the
    inheritance itself is one the dates allow (#1692)."""
    return [
        _position_entry(1, "Chief of Service", "Quexley General Hospital",
                        ["Hospital Appointments"], "1998-01", "2008-12"),
        _position_entry(2, "", "", ["Hospital Appointments"], "2002-07", "2006-12"),
        _position_entry(3, "Attending Physician", "Norvale University Medical College",
                        ["Hospital Appointments"]),
    ]


def _rule_1_pair_with_matching_employers():
    return [
        _position_entry(1, "Attending Physician",
                        "Lincoln Hospital, Department of Emergency Medicine",
                        ["Hospital Appointments"]),
        _position_entry(2, "", "Lincoln Hospital", ["Hospital Appointments"],
                        "2002-07", "2006-12"),
    ]


def _rule_2_pair_with_matching_employers():
    return [
        _position_entry(1, "", "Lincoln Hospital", ["Hospital Appointments"],
                        "2002-07", "2006-12"),
        _position_entry(2, "Attending Physician", "", ["Hospital Appointments"]),
    ]


@pytest.mark.parametrize("build_entries", [_rule_1_pair_resting_on_inheritance,
                                           _rule_2_pair_resting_on_inheritance])
def test_a_merge_resting_on_inheritance_alone_is_counted(build_entries, caplog):
    """Pins the one merge rule that still fires without a matching employer,
    and the tally that makes it visible, at both merge sites.

    A record inherits its employer from the nearest preceding row that named
    one, which is not always the row it is later compared against, so a row
    carrying employer X can merge with one naming employer Y. The merge
    happens: refusing it on the name mismatch was tried and put back the
    title-less dated row that the #156 fixture -- a ward, "Medical/Surgical
    Unit", inside an inherited "New York Presbyterian Hospital" -- exists to
    keep out, and the stage-4 fields cannot tell that ward from a different
    employer. So the run reports how many of its merges rest on this.
    """
    entries = build_entries()
    WCMTemplateGenerator._propagate_institution_to_subentries(entries)

    with caplog.at_level("DEBUG", logger="unified_pipeline.stage6.sections.positions"):
        merged = WCMTemplateGenerator._merge_grouped_appointments(entries, verbose=True)

    assert len(merged) == len(entries) - 1
    assert "1 merged row(s) matched no employer name" in caplog.text


def test_the_unmatched_employer_tally_counts_every_such_merge(caplog):
    """The tally is a count, not a flag.

    A header that inherited one employer over two roles that both name another
    rests on the thin rule twice, and the run has to say two -- every other
    fixture in this group produces exactly one, which a tally hard-wired to
    that number, or a boolean dressed up as one, would satisfy just as well.
    """
    entries = [
        _position_entry(1, "Chief of Service", "Quexley General Hospital",
                        ["Hospital Appointments"], "1998-01", "2008-12"),
        _position_entry(2, "", "", ["Hospital Appointments"], "2002-07", "2006-12"),
        _position_entry(3, "Attending Physician", "Norvale University Medical College",
                        ["Hospital Appointments"]),
        _position_entry(4, "Associate Attending Physician",
                        "Norvale University Medical College", ["Hospital Appointments"]),
    ]
    WCMTemplateGenerator._propagate_institution_to_subentries(entries)

    with caplog.at_level("DEBUG", logger="unified_pipeline.stage6.sections.positions"):
        merged = WCMTemplateGenerator._merge_grouped_appointments(entries, verbose=True)

    assert len(merged) == 3
    assert "2 merged row(s) matched no employer name" in caplog.text


@pytest.mark.parametrize("build_entries", [_rule_1_pair_with_matching_employers,
                                           _rule_2_pair_with_matching_employers])
def test_a_merge_whose_employers_match_is_not_counted(build_entries, caplog):
    """The tally's other half, at both merge sites: a row merging with an
    employer it matches -- a sub-unit of it, or one it inherited from that
    very row -- is not reported, so the count measures the thin-evidence
    merges only and not merging in general."""
    entries = build_entries()
    WCMTemplateGenerator._propagate_institution_to_subentries(entries)

    with caplog.at_level("DEBUG", logger="unified_pipeline.stage6.sections.positions"):
        merged = WCMTemplateGenerator._merge_grouped_appointments(entries, verbose=True)

    assert len(merged) == len(entries) - 1
    assert "matched no employer name" not in caplog.text


def test_merge_still_joins_a_sub_unit_of_the_same_employer():
    """The other half of the same rule: a record naming a sub-unit of the
    header's employer is still one appointment with it, so requiring evidence
    does not cost the merge the case it was written for.
    """
    dated = _position_entry(1, "", "Lincoln Hospital", ["Hospital Appointments"],
                            "2002-07", "2006-12")
    titled = _position_entry(
        2, "Attending Physician",
        "Lincoln Hospital, Department of Emergency Medicine",
        ["Hospital Appointments"])

    merged = WCMTemplateGenerator._merge_grouped_appointments([dated, titled])

    assert len(merged) == 1
    assert merged[0]["extracted_fields"]["title"] == "Attending Physician"
    assert merged[0]["extracted_fields"]["start_date"] == "2002-07"
    assert merged[0]["extracted_fields"]["end_date"] == "2006-12"


def test_merge_still_joins_a_sub_position_that_inherited_its_employer():
    """The inheritance case the employer match must not cost: a title-only
    sub-position that inherited the header's own employer still merges with
    it, so a CV that indents its roles under one employer heading is
    unaffected by the stricter rule.
    """
    header = _position_entry(1, "", "Lincoln Hospital", ["Hospital Appointments"],
                             "2002-07", "2006-12")
    sub_position = _position_entry(2, "Attending Physician", "", ["Hospital Appointments"])
    entries = [header, sub_position]
    WCMTemplateGenerator._propagate_institution_to_subentries(entries)

    merged = WCMTemplateGenerator._merge_grouped_appointments(entries)

    assert len(merged) == 1
    assert merged[0]["extracted_fields"]["title"] == "Attending Physician"
    assert merged[0]["extracted_fields"]["start_date"] == "2002-07"
    assert merged[0]["extracted_fields"]["end_date"] == "2006-12"


# --- (e2) no merge across the source: #2031 -----------------------------------
# Invented rows in the shape of the issue's reproduction: dated employer rows
# under one heading, a title-only row at the end of it, and a dated row under
# the next heading.

CONSULTING_HEADING = ["CONSULTANT"]
LEGAL_HEADING = ["LEGAL EXPERIENCE"]


def _dates_of(entry):
    fields = entry.get("extracted_fields") or {}
    return fields.get("start_date") or "", fields.get("end_date") or ""


def test_a_title_only_row_takes_no_dates_from_under_the_next_heading():
    """The issue's second variant. The title-only row inherits the adviser
    row's company, which is the carry's rule; rule 1 then used to merge it
    with the dated row under the next heading, giving it that row's dates and
    dropping the row. Every row now survives, and the title-only row stays
    date-less."""
    first = _position_entry(899, "", "Alpha Corporation", CONSULTING_HEADING, "2031", "2033")
    second = _position_entry(901, "", "Beta", CONSULTING_HEADING, "2035", "2036")
    adviser = _position_entry(904, "Adviser", "Gamma Pharma", CONSULTING_HEADING, "2037", "2039")
    projects = _position_entry(905, "Several one-time projects", "", CONSULTING_HEADING)
    legal = _position_entry(909, "", "Delta & Delta", LEGAL_HEADING, "2025", "2027")
    entries = [first, second, adviser, projects, legal]
    WCMTemplateGenerator._propagate_institution_to_subentries(entries)

    merged = WCMTemplateGenerator._merge_grouped_appointments(entries)

    assert [e["element_idx_start"] for e in merged] == [899, 901, 904, 905, 909]
    assert _dates_of(projects) == ("", "")
    assert _dates_of(legal) == ("2025", "2027")


def test_the_same_employer_under_two_headings_is_not_one_appointment():
    """The rules alone would admit this pair (both name one employer); the
    source boundary refuses it, as it refuses the institution carry."""
    dated = _position_entry(1, "", "Quexley College", CONSULTING_HEADING, "2010", "2012")
    titled = _position_entry(2, "Lecturer", "Quexley College", LEGAL_HEADING)
    assert not _is_one_appointment(dated, titled)
    titled["hierarchy"] = CONSULTING_HEADING
    assert _is_one_appointment(dated, titled)


def _consulting_rows(with_interleaved):
    """D3 rows as the issue's first variant has them, and optionally the three
    advisory-board rows coded elsewhere that sit between the last dated row and
    the title-only one in the source."""
    d3 = [_position_entry(899, "", "Alpha Corporation", CONSULTING_HEADING, "2031", "2033"),
          _position_entry(901, "", "Beta", CONSULTING_HEADING, "2035", "2036"),
          _position_entry(905, "Several one-time projects", "", CONSULTING_HEADING)]
    boards = [_position_entry(idx, "", f"Board {idx}", CONSULTING_HEADING, "2037", "2039")
              for idx in (902, 903, 904)]
    return {"D3": d3, "Q2": boards} if with_interleaved else {"D3": d3}


def test_a_dated_row_is_not_absorbed_by_a_row_other_records_sit_between():
    """The issue's first variant. Rule 2 read the dated "Beta" row as the
    header of the title-only row because the two are adjacent in the D3 list,
    though three rows coded elsewhere, each naming its own board, sit between
    them in the source; it gave
    the title-only row Beta's dates and dropped Beta's row."""
    rows = _fill_all_three(_consulting_rows(with_interleaved=True))["D3"]

    assert len(rows) == 3
    dates_by_title = {title: dates for title, _institution, dates in rows}
    assert dates_by_title["Several one-time projects"] == ""
    assert any(institution.startswith("Beta") and dates
               for _title, institution, dates in rows)


def test_the_same_rows_with_nothing_between_them_still_merge():
    """Positive control for the test above: the separation is what refuses
    the merge, not some other property of the rows."""
    rows = _fill_all_three(_consulting_rows(with_interleaved=False))["D3"]

    assert len(rows) == 2
    dates_by_title = {title: dates for title, _institution, dates in rows}
    assert dates_by_title["Several one-time projects"] != ""


def test_a_header_with_consecutive_roles_merges_them_all():
    """Rule 2 reads separation row to row, not header to each role: the
    first role names the header's employer itself, so it sits between the
    header and the second role, and that is not a separation."""
    header = _position_entry(10, "", "Quexley College", CONSULTING_HEADING, "2001", "2009")
    roles = [_position_entry(11, "Lecturer", "Quexley College", CONSULTING_HEADING),
             _position_entry(12, "Senior Lecturer", "", CONSULTING_HEADING)]
    entries = [header, *roles]
    WCMTemplateGenerator._propagate_institution_to_subentries(entries)

    merged = WCMTemplateGenerator._merge_grouped_appointments(
        entries, source_keys=_source_order_keys({"D2": entries}))

    assert merged == roles
    assert all(_dates_of(role) == ("2001", "2009") for role in roles)


def test_a_record_naming_no_employer_does_not_separate():
    """A stray heading line between an employer row and its roles (the #156
    fixture's "EXPERIENCE") is not a nearer parent, so the roles still merge."""
    header = _position_entry(7, "", "Quexley College", CONSULTING_HEADING, "2013", "present")
    stray = _position_entry(8, "", "", CONSULTING_HEADING)
    role = _position_entry(9, "Lecturer", "", CONSULTING_HEADING)
    keys = _source_order_keys({"D2": [header, role], "T": [stray]})
    assert not _separated_in_source(header, role, keys)


def test_a_record_that_inherited_its_employer_does_not_separate():
    """A sibling role whose employer was carried down from the header names no
    employer of its own, so it is not a nearer parent between the two."""
    header = _position_entry(7, "", "Quexley College", CONSULTING_HEADING, "2013", "present")
    sibling = _position_entry(8, "Tutor", "Quexley College", CONSULTING_HEADING)
    sibling["institution_propagated_from"] = 7
    role = _position_entry(9, "Lecturer", "", CONSULTING_HEADING)
    keys = _source_order_keys({"D2": [header, role], "Q2": [sibling]})
    assert not _separated_in_source(header, role, keys)


def test_a_non_string_employer_on_another_code_separates_and_does_not_raise():
    """Every code's records are read, and a G record can carry a list of
    organizations; the keys must not assume a string."""
    header = _position_entry(1, "", "Quexley College", CONSULTING_HEADING, "2001", "2009")
    role = _position_entry(3, "Lecturer", "", CONSULTING_HEADING)
    listed = {"element_idx_start": 2, "taxonomy_code": "G",
              "extracted_fields": {"organization": ["Norvale Society", "Quexley Board"]}}
    keys = _source_order_keys({"D2": [header, role], "G": [listed]})
    assert _separated_in_source(header, role, keys)


def test_an_unknown_element_index_never_separates():
    """No index, no place in the order: nothing can be shown to sit between."""
    known = _position_entry(5, "", "Quexley College", CONSULTING_HEADING, "2001", "2009")
    unknown = _position_entry(None, "Lecturer", "", CONSULTING_HEADING)
    other = _position_entry(6, "", "Norvale", CONSULTING_HEADING)
    keys = _source_order_keys({"D2": [known, unknown], "Q2": [other]})
    assert not _separated_in_source(known, unknown, keys)
    assert _separated_in_source(known, _position_entry(7, "", "", CONSULTING_HEADING), keys)


def test_a_title_only_row_inherits_no_employer_across_other_code_rows():
    """The residual of #2031: with the merge refused, the carry still gave the
    title-only row Beta's employer across the three boards between them. It
    now inherits nothing, and still renders as a row of its own."""
    rows = _fill_all_three(_consulting_rows(with_interleaved=True))["D3"]

    assert len(rows) == 3
    by_title = {title: institution for title, institution, _dates in rows}
    assert by_title["Several one-time projects"] == ""


def test_a_record_of_another_code_naming_an_employer_stops_the_carry():
    """MRJDWE's shape: an education record naming its school sits between an
    employer row and a later title-only row under the same heading."""
    employer = _position_entry(20, "", "Quexley College", CONSULTING_HEADING, "2001", "2009")
    school = _position_entry(25, "", "Norvale Institute", CONSULTING_HEADING, "1995", "1999")
    school["taxonomy_code"] = "C"
    titled = _position_entry(31, "Research Fellow", "", CONSULTING_HEADING)

    WCMTemplateGenerator._propagate_institution_to_subentries(
        [employer, titled], source_employers=_source_employers({"C": [school]}))

    assert _institution_of(titled) == ""
    assert INHERITED_INSTITUTION_KEY not in titled


@pytest.mark.parametrize("start, end", [("2009", "present"), ("2009", ""), ("", "2012")],
                         ids=["both-dates", "start-only", "end-only"])
def test_a_dated_row_keeps_its_employer_across_another_employer(start, end):
    """A dated rank in one employer's list, with a role coded elsewhere naming
    another employer listed between, still takes the list's employer: only a
    row with no dates of its own is separated. Either date alone dates it."""
    employer = _position_entry(20, "Assistant Professor", "Quexley College",
                               CONSULTING_HEADING, "2001", "2009")
    board = _position_entry(25, "Board Member", "Brindlemoor Trust", CONSULTING_HEADING, "2005", "2012")
    board["taxonomy_code"] = "O"
    rank = _position_entry(31, "Professor", "", CONSULTING_HEADING, start, end)

    WCMTemplateGenerator._propagate_institution_to_subentries(
        [employer, rank], source_employers=_source_employers({"O": [board]}))

    assert _institution_of(rank) == "Quexley College"


def test_a_record_naming_only_a_sub_unit_does_not_stop_the_carry():
    """web204's shape: a role coded O whose institution is only a School of
    the employer, no parent named, sits between the employer's row and a
    title-only role there. It names no other employer, so the role still
    takes the employer."""
    employer = _position_entry(80, "Professor", "Quexley University", CONSULTING_HEADING, "2001", "")
    dean = _position_entry(85, "Associate Dean", "School of Allied Studies", CONSULTING_HEADING)
    dean["taxonomy_code"] = "O"
    titled = _position_entry(90, "Director, Nutrition Center", "", CONSULTING_HEADING)

    WCMTemplateGenerator._propagate_institution_to_subentries(
        [employer, titled], source_employers=_source_employers({"O": [dean]}))

    assert _institution_of(titled) == "Quexley University"


def test_a_record_naming_the_donors_employer_does_not_stop_the_carry():
    """A role coded elsewhere at the same employer as the donor is a role
    there, not another employer between them."""
    employer = _position_entry(20, "", "Quexley College, Norvale, Texas", CONSULTING_HEADING, "2001", "")
    chair = _position_entry(25, "Chair", "Quexley College", CONSULTING_HEADING)
    chair["taxonomy_code"] = "O"
    titled = _position_entry(31, "Lecturer", "", CONSULTING_HEADING)

    WCMTemplateGenerator._propagate_institution_to_subentries(
        [employer, titled], source_employers=_source_employers({"O": [chair]}))

    assert _institution_of(titled) == "Quexley College, Norvale, Texas"


def test_the_carry_ends_at_the_nearest_separated_donor():
    """The nearest donor separated from the row ends the scan, even where the
    separating record names an EARLIER donor's employer: the row is not
    handed an employer from before the one it sits beyond."""
    first = _position_entry(10, "", "Norvale University", CONSULTING_HEADING)
    nearest = _position_entry(20, "", "Quexley College", CONSULTING_HEADING)
    role = _position_entry(25, "Board Member", "Norvale University", CONSULTING_HEADING)
    role["taxonomy_code"] = "O"
    titled = _position_entry(31, "Lecturer", "", CONSULTING_HEADING)

    WCMTemplateGenerator._propagate_institution_to_subentries(
        [first, nearest, titled], source_employers=_source_employers({"O": [role]}))

    assert _institution_of(titled) == ""


def test_a_sub_unit_of_another_named_parent_still_stops_the_carry():
    """Control for the two above: a School that names its own, different
    university is another employer, and separates."""
    employer = _position_entry(80, "Professor", "Quexley University", CONSULTING_HEADING, "2001", "")
    dean = _position_entry(85, "Associate Dean", "School of Allied Studies, Norvale University",
                           CONSULTING_HEADING)
    dean["taxonomy_code"] = "O"
    titled = _position_entry(90, "Director, Nutrition Center", "", CONSULTING_HEADING)

    WCMTemplateGenerator._propagate_institution_to_subentries(
        [employer, titled], source_employers=_source_employers({"O": [dean]}))

    assert _institution_of(titled) == ""


@pytest.mark.parametrize("employer, only_a_unit", [
    ("School of Health Professions", True),
    ("the Department of Medicine", True),
    ("Center for Rural Studies", True),
    ("Office of Research", True),
    ("Institute of Molecular Medicine, Norvale", False),
    ("School of Medicine at Quexley", False),
    ("College of Medicine - Norvale", False),
    ("Institute for Children's Hospital Studies", False),
    ("College of Physicians of Norvale University", False),
    ("Graduate School of Quexley University", False),
    ("Quexley Institute of Technology", False),
    ("Schooling of Medicine", False),
    ("Center Point Partners", False),
    ("", False),
])
def test_names_only_a_sub_unit(employer, only_a_unit):
    assert _names_only_a_sub_unit(employer) is only_a_unit


def test_source_employers_pairs_each_key_with_its_employer():
    """A G record's list of organizations pairs with '', and the keys are
    exactly `_source_order_keys`."""
    named = _position_entry(5, "", "Quexley College", CONSULTING_HEADING)
    listed = _position_entry(3, "", "", CONSULTING_HEADING)
    listed["extracted_fields"]["organization"] = ["Norvale Society", "Brindlemoor Trust"]
    board = _position_entry(7, "", "", CONSULTING_HEADING)
    board["extracted_fields"]["organization"] = "Norvale Society"
    by_code = {"D2": [named], "G": [listed], "Q2": [board]}

    employers = _source_employers(by_code)

    assert [employer for _key, employer in employers] == ["", "Quexley College", "Norvale Society"]
    assert [key for key, _employer in employers] == _source_order_keys(by_code)


def test_another_code_record_naming_no_employer_leaves_the_carry_alone():
    """Control for the test above: only an employer-naming record separates,
    so a stray line coded elsewhere does not stop the carry."""
    employer = _position_entry(20, "", "Quexley College", CONSULTING_HEADING, "2001", "2009")
    stray = _position_entry(25, "", "", CONSULTING_HEADING)
    stray["taxonomy_code"] = "T"
    titled = _position_entry(31, "Lecturer", "", CONSULTING_HEADING)

    WCMTemplateGenerator._propagate_institution_to_subentries(
        [employer, titled], source_employers=_source_employers({"T": [stray]}))

    assert _institution_of(titled) == "Quexley College"


# --- (f) no all-blank row, and no populated row dropped ----------------------

def _fieldless_record(idx, text, hierarchy, code="D1"):
    """A record stage 3b routed to a D code and stage 4 found no field in:
    no title, no employer, no dates. The shape that reaches the renderer with
    nothing to put in any of the three columns."""
    return {
        "element_idx_start": idx,
        "taxonomy_code": code,
        "hierarchy": hierarchy,
        "text": text,
        "extracted_fields": {},
    }


APPOINTMENTS_HEADING = ["ACADEMIC APPOINTMENTS AND OTHER WORK EXPERIENCE"]
LEADERSHIP_HEADING = ["ADMINISTRATIVE AND ACADEMIC LEADERSHIP"]


def _appointment_and_distant_prose():
    """The 6NGAYQ D1 shape, with synthetic names and text: one real
    appointment under the appointments heading, and a fieldless stray record
    ~200 elements later under the leadership heading that reaches the D1 list
    anyway.

    6NGAYQ's element-217 record is the only one on the whole farm where the
    propagation boundary stop fires, so the two passes this fixture runs
    through are the two that disagreed about a real corpus record. What is
    reproduced from it: the two element indices, the leadership heading, and a
    record with no title, employer or dates arriving in the D1 list from
    somewhere other than the appointments heading. What is not: the employer,
    the titles and the sentence are invented, the appointments heading is
    shortened, and the farm record arrives as D1 by stage 6's own mismatch
    correction (stage 3b stored it as `I`) rather than out of stage 3b."""
    appointment = _position_entry(
        19, "Faculty member of the residency program",
        "Northgate Hospitals Psychiatry Residency Program",
        APPOINTMENTS_HEADING, "January 2025", "Present")
    appointment["taxonomy_code"] = "D1"
    prose = _fieldless_record(217, "I remain subscribed to their newsletter.",
                              LEADERSHIP_HEADING)
    return appointment, prose


def test_a_stray_sentence_under_another_heading_renders_no_row():
    """Pins the 6NGAYQ regression, both halves at once: a fieldless record on
    the far side of a source-structure boundary must render no row at all.

    Two defects meet on this record. The employer used to propagate to it in
    document order across ~200 elements and a different source heading, so it
    rendered a row claiming an employer the sentence never named. Stopping the
    carry then leaves the record with nothing in any column, and rendering it
    puts three blank cells in the delivered CV -- a row a reader cannot read
    as anything. Neither is correct output: the record must not become a row,
    and it must not become a row with a borrowed employer either.
    """
    appointment, prose = _appointment_and_distant_prose()

    rows = _render_positions([appointment, prose], code="D1")

    assert rows == [
        ["Faculty member of the residency program",
         "Northgate Hospitals Psychiatry Residency Program", "01/25-Present"],
    ]


def test_the_stray_sentence_inherits_no_employer():
    """The first half of the same regression, read off the record rather than
    the rendered table: the boundary check must still refuse the carry, so a
    later blank-row guard can never be what is hiding a false employer."""
    appointment, prose = _appointment_and_distant_prose()

    WCMTemplateGenerator._propagate_institution_to_subentries([appointment, prose])

    assert _institution_of(prose) == ""


@pytest.mark.parametrize("fields,expected", [
    ({"title": "Attending Physician"},
     ["Attending Physician", "", ""]),
    ({"institution": "Northgate Hospital"},
     ["", "Northgate Hospital", ""]),
    ({"start_date": "2002-07", "end_date": "2006-12"},
     ["", "", "07/02-12/06"]),
])
def test_a_row_with_a_single_populated_cell_is_still_rendered(fields, expected):
    """The guard's other side: only an all-blank row is dropped.

    A legitimately sparse record -- a title the CV gave no employer or dates
    for, an employer with neither, a bare date span -- still carries content a
    reader needs, so it keeps its row. Dropping on "incomplete" rather than on
    "empty" would delete real appointments.
    """
    entry = {"element_idx_start": 1, "taxonomy_code": "D2",
             "text": "", "extracted_fields": dict(fields)}

    assert _render_positions([entry]) == [expected]


def test_a_blank_record_is_reported_rather_than_dropped_silently():
    """A dropped row is a content defect upstream, so the run has to say it
    happened: a verbose line and a stats counter, not a silent skip."""
    gen, table = _positions_generator(TABLE_ANCHORS["D1"])
    gen.verbose = True
    appointment, prose = _appointment_and_distant_prose()

    gen._fill_positions({"D1": [appointment, prose]})

    assert len(_rendered_rows(table)) == 1
    assert gen.stats["blank_position_rows_skipped"] == 1


def test_entries_inserted_still_counts_one_per_rendered_row():
    """Review item 7's invariant across the new drop: the counter follows the
    physical rows, so a record that renders no row increments nothing."""
    gen, table = _positions_generator(TABLE_ANCHORS["D1"])
    appointment, prose = _appointment_and_distant_prose()

    gen._fill_positions({"D1": [appointment, prose]})

    assert gen.stats["entries_inserted"] == len(_rendered_rows(table)) == 1


def test_a_blank_parent_still_yields_its_recovered_children():
    """The guard is applied per record, not per entry: a parent stage 4 found
    no field for is dropped, and the child appointments recovered from its own
    text still render. Dropping the entry wholesale would lose them.
    """
    parent = _tab_joined_entry([("Attending Physician", "07/2002", "06/2003"),
                                ("Assistant Director", "06/2003", "12/2006")])
    parent["extracted_fields"] = {}

    assert _render_positions([parent]) == [
        _synthetic_row("Attending Physician", "07/02-06/03", institution=""),
        _synthetic_row("Assistant Director", "06/03-12/06", institution=""),
    ]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_a_city_named_employer_still_gets_its_location():
    """#897: stage 5b hands back `cleaned_name` (location stripped) plus the
    city/state; the row builder then refused to append the location because
    the city WORD was inside the employer's own name. Every "New York
    University" / "New York Presbyterian" appointment rendered without a
    location. The location is appended (as the enrichment tracked change)
    unless the employer string already ends in it. The source states no
    location on purpose: since #899 a source-stated location is written
    plain, not as a tracked change, so the city is left to stage 5b here."""
    entry = _position_entry(1, "Attending Physician",
                            "Crab Hollow University Hospital",
                            ("PROFESSIONAL POSITIONS",), "2018-10", "current")
    entry["institution_enrichment"] = {
        "cleaned_name": "Crab Hollow University Hospital",
        "city": "Crab Hollow", "state": "New York", "country_code": "US",
    }

    gen, table = _positions_generator(TABLE_ANCHORS["D2"])
    gen._fill_positions({"D2": [entry]})
    cell = table.rows[1].cells[1]

    # the name is plain text; the location is the enrichment tracked change,
    # which `cell.text` cannot see (it reads direct `w:r` children only)
    assert cell.text == "Crab Hollow University Hospital"
    inserted = "".join(t.text or "" for p in cell.paragraphs
                       for ins in p._p.findall(qn("w:ins")) for t in ins.iter(qn("w:t")))
    assert inserted == ", Crab Hollow, NY"


def _city_tail_entry(employer, enrichment=None, location=None):
    entry = _position_entry(1, "Attending Physician", employer,
                            ("PROFESSIONAL POSITIONS",), "2018-10", "current")
    if enrichment:
        entry["institution_enrichment"] = enrichment
    if location:
        entry["extracted_fields"]["location"] = location
    return entry


_CRAB_HOLLOW_NY = {"city": "Crab Hollow", "state": "New York", "country_code": "US"}


@pytest.mark.parametrize("entry, cell", [
    # #2004: an employer ending in its city alone gains the state alone --
    # tracked when enrichment found it, plain when stage 4 read it
    (_city_tail_entry("Norvale State University, Crab Hollow", enrichment=_CRAB_HOLLOW_NY),
     [("Norvale State University, Crab Hollow", False, ""),
      (", NY", True, "Institution Enrichment")]),
    (_city_tail_entry("Norvale State University, Crab Hollow", location="Crab Hollow, NY"),
     [("Norvale State University, Crab Hollow, NY", False, "")]),
    # never: a city that is a state name, or a tail that already has the state
    (_city_tail_entry("Norvale University, New York", location="New York, NY"),
     [("Norvale University, New York", False, "")]),
    (_city_tail_entry("Norvale State University, Crab Hollow, NY", enrichment=_CRAB_HOLLOW_NY),
     [("Norvale State University, Crab Hollow, NY", False, "")]),
    (_city_tail_entry("Norvale University, New York",
                      enrichment={"city": "New York", "state": "New York", "country_code": "US"}),
     [("Norvale University, New York", False, "")]),
])
def test_a_city_only_employer_tail_gains_the_state_alone(entry, cell):
    assert _position_row_cells(entry)[1] == cell


# --- (g) #946: a start-only D1 rank row ended by a promotion ----------------
#
# Decision on #946 (2026-09-24): a D1 row with a start and no end keeps
# "<start>-Present", except when a higher rung of Instructor -> Assistant
# Professor -> Associate Professor -> Professor in the same table starts the
# same year or later -- then the lower row renders the bare start. Non-rank
# titles and D2/D3 rows keep "-Present".

from unified_pipeline.stage6.sections.positions import (  # noqa: E402
    ASSISTANT_PROFESSOR_RANK,
    ASSOCIATE_PROFESSOR_RANK,
    INSTRUCTOR_RANK,
    PROFESSOR_RANK,
    _academic_rank,
    _superseded_rank_rows,
)


def _rank_entry(idx, title, start, end="", code="D1"):
    entry = _position_entry(idx, title, "Quexley Medical College", ("ACADEMIC APPOINTMENTS",),
                            start, end)
    entry["taxonomy_code"] = code
    return entry


def _dates_by_title(rows):
    return {title: dates for title, _, dates in rows}


@pytest.mark.parametrize("title, rank", [
    ("Instructor in Clinical Medicine", INSTRUCTOR_RANK),
    ("Clinical Instructor", INSTRUCTOR_RANK),
    ("Assistant Professor of Medicine", ASSISTANT_PROFESSOR_RANK),
    ("Asst. Professor of Medicine", ASSISTANT_PROFESSOR_RANK),
    ("Adjunct Associate Professor", ASSOCIATE_PROFESSOR_RANK),
    ("Assoc Professor of Pediatrics", ASSOCIATE_PROFESSOR_RANK),
    ("Professor", PROFESSOR_RANK),
    ("Professor of Medicine", PROFESSOR_RANK),
    ("Professor and Chair", PROFESSOR_RANK),
    ("Assistant Clinical Professor", ASSISTANT_PROFESSOR_RANK),
    ("Adjunct Associate Research Professor", ASSOCIATE_PROFESSOR_RANK),
    ("Associate Dean and Professor of Medicine", PROFESSOR_RANK),
    ("Associate Professor (Professor from 2020)", PROFESSOR_RANK),
    ("Core Faculty", None),
    ("Named Professorship Holder", None),
    ("Instructorship Program Director", None),
    ("", None),
])
def test_academic_rank_reads_the_ladder_rung(title, rank):
    assert _academic_rank(title) == rank


def test_a_rank_row_superseded_the_same_year_renders_the_bare_year():
    """The ZA1VOV shape, synthesized: Instructor and Assistant Professor both
    start in 2022 with no end, beside a non-rank title starting later."""
    rows = _render_positions([
        _rank_entry(1, "Core Faculty", "2025"),
        _rank_entry(2, "Assistant Professor of Clinical Medicine", "2022"),
        _rank_entry(3, "Instructor in Clinical Medicine", "2022"),
    ], code="D1")
    assert _dates_by_title(rows) == {
        "Core Faculty": "2025-Present",
        "Assistant Professor of Clinical Medicine": "2022-Present",
        "Instructor in Clinical Medicine": "2022",
    }


def test_a_higher_rank_starting_later_supersedes_every_lower_rung():
    rows = _render_positions([
        _rank_entry(1, "Professor of Medicine", "2020"),
        _rank_entry(2, "Associate Professor of Medicine", "2015"),
        _rank_entry(3, "Assistant Professor of Medicine", "2010-07"),
    ], code="D1")
    assert _dates_by_title(rows) == {
        "Professor of Medicine": "2020-Present",
        "Associate Professor of Medicine": "2015",
        "Assistant Professor of Medicine": "07/10",
    }


def test_a_higher_rank_that_started_earlier_does_not_end_a_later_row():
    rows = _render_positions([
        _rank_entry(1, "Instructor in Surgery", "2018"),
        _rank_entry(2, "Professor of Surgery", "2010", "2015"),
    ], code="D1")
    assert _dates_by_title(rows)["Instructor in Surgery"] == "2018-Present"


def test_the_same_rung_does_not_supersede():
    rows = _render_positions([
        _rank_entry(1, "Assistant Professor of Medicine", "2020"),
        _rank_entry(2, "Assistant Professor of Pediatrics", "2020"),
    ], code="D1")
    assert [dates for _, _, dates in rows] == ["2020-Present", "2020-Present"]


def test_a_superseded_row_with_its_own_end_date_keeps_it():
    rows = _render_positions([
        _rank_entry(1, "Assistant Professor of Medicine", "2022"),
        _rank_entry(2, "Instructor in Medicine", "2020", "2022"),
        _rank_entry(3, "Instructor in Pediatrics", "2020", "present"),
    ], code="D1")
    dates = _dates_by_title(rows)
    assert dates["Instructor in Medicine"] == "2020-2022"
    assert dates["Instructor in Pediatrics"] == "2020-Present"


def test_a_higher_rank_without_a_start_supersedes_nothing():
    rows = _render_positions([
        _rank_entry(1, "Assistant Professor of Medicine", ""),
        _rank_entry(2, "Instructor in Medicine", "2020"),
    ], code="D1")
    assert _dates_by_title(rows)["Instructor in Medicine"] == "2020-Present"


@pytest.mark.parametrize("code", ["D2", "D3"])
def test_hospital_and_other_positions_keep_present(code):
    rows = _render_positions([
        _rank_entry(1, "Professor", "2023", code=code),
        _rank_entry(2, "Instructor", "2022", code=code),
    ], code=code)
    assert [dates for _, _, dates in rows] == ["2023-Present", "2022-Present"]


def test_the_ladder_applies_in_the_generic_positions_table_to_d1_rows_only():
    gen, table = _positions_generator(GENERIC_TABLE_ANCHOR)
    gen._fill_positions({
        "D1": [_rank_entry(1, "Associate Professor of Medicine", "2021"),
               _rank_entry(2, "Assistant Professor of Medicine", "2019")],
        "D2": [_rank_entry(3, "Instructor", "2018", code="D2")],
    })
    assert _dates_by_title(_rendered_rows(table)) == {
        "Associate Professor of Medicine": "2021-Present",
        "Assistant Professor of Medicine": "2019",
        "Instructor": "2018-Present",
    }


def test_superseded_rank_rows_reads_the_records_it_is_given():
    records = [_rank_entry(1, "Associate Professor", "2021"),
               _rank_entry(2, "Assistant Professor", "2021"),
               _rank_entry(3, "Core Faculty", "2019")]
    before = copy.deepcopy(records)
    assert _superseded_rank_rows(records) == {1}
    assert records == before


def test_a_further_span_follows_the_appointments_own_dates():
    """EBYSBC E22 (#1245): a second term of one appointment under
    `additional_dates` rendered nowhere; the date cell now lists it."""
    entry = _position_entry(1, "Attending Physician", "Fictional Valley Hospital",
                            ["D. POSITIONS", "Hospital Appointments"],
                            start="2001-07", end="2004-06")
    entry["extracted_fields"]["additional_dates"] = [
        {"start_date": "2008-07", "end_date": "2010-06"}]
    (row,) = _render_positions([entry])
    assert row[2] == "07/01-06/04, 07/08-06/10"


# --- #1342 (decision 2026-10-02): the source-open-marker rule on D rows -----
# A start-only D row renders "<start>-Present" only when its own text leaves
# the start year open; the CV's latest D1 row (no later D1 start year) keeps
# "-Present" without one. Superseded rungs (#946) still render the bare start.

from unified_pipeline.stage6.sections.positions import (  # noqa: E402
    _latest_rank_rows,
    is_visiting_title,
)


def _texted_entry(idx, title, start, text, code="D2", end=""):
    entry = _rank_entry(idx, title, start, end, code=code)
    entry["text"] = text
    return entry


@pytest.mark.parametrize("code", ["D2", "D3"])
@pytest.mark.parametrize("text, dates", [
    ("Visiting Fellow | Quexley Institute | 2014", "2014"),
    ("Visiting Fellow | Quexley Institute | 2014 -", "2014-Present"),
    ("Visiting Fellow | Quexley Institute | 2014-", "2014-Present"),
    ("Visiting Fellow | Quexley Institute | 2014 - present", "2014-Present"),
    ("Visiting Fellow | Quexley Institute | 2014 to current", "2014-Present"),
])
def test_a_start_only_d2_d3_row_is_open_only_when_its_text_says_so(code, text, dates):
    rows = _render_positions([_texted_entry(1, "Visiting Fellow", "2014", text, code=code)],
                             code=code)
    assert [row[2] for row in rows] == [dates]


def test_only_the_latest_d1_row_keeps_present_without_a_marker():
    rows = _render_positions([
        _texted_entry(1, "Vice Chair for Quality", "2021", "Vice Chair for Quality, 2021", code="D1"),
        _texted_entry(2, "Postdoctoral Associate", "2009", "Postdoctoral Associate, 2009", code="D1"),
        _texted_entry(3, "Clinical Lecturer", "2012", "Clinical Lecturer, 2012 -", code="D1"),
    ], code="D1")
    assert _dates_by_title(rows) == {
        "Vice Chair for Quality": "2021-Present",
        "Postdoctoral Associate": "2009",
        "Clinical Lecturer": "2012-Present",
    }


def test_a_closed_d2_row_keeps_its_further_span_under_the_open_marker_rule():
    """#1342's source-open-marker rule and #1245's extra spans meet on one
    cell: a start-only D2 row with no open marker renders its bare start year,
    and the further span stage 4 returned still follows it."""
    entry = _texted_entry(1, "Visiting Fellow", "2014",
                          "Visiting Fellow | Quexley Institute | 2014; 2018", code="D2")
    entry["extracted_fields"]["additional_dates"] = [{"start_date": "2018", "end_date": "2018"}]
    rows = _render_positions([entry], code="D2")
    assert [row[2] for row in rows] == ["2014, 2018"]


def test_a_d1_row_opened_with_a_two_digit_year_keeps_present():
    rows = _render_positions([
        _texted_entry(1, "Section Chief", "2015", "Section Chief, 2015", code="D1"),
        _texted_entry(2, "Attending Physician", "2004-06-01",
                      "Attending Physician, Quexley Hospital 6/01/04-", code="D1"),
    ], code="D1")
    assert _dates_by_title(rows)["Attending Physician"] == "06/04-Present"


def test_rows_tied_on_the_latest_d1_year_all_keep_present():
    rows = _render_positions([
        _texted_entry(1, "Assistant Professor of Medicine", "2020", "Assistant Professor, 2020", code="D1"),
        _texted_entry(2, "Program Director", "2020", "Program Director, 2020", code="D1"),
    ], code="D1")
    assert [row[2] for row in rows] == ["2020-Present", "2020-Present"]


def test_a_later_ended_d1_row_takes_the_exception_from_an_earlier_one():
    rows = _render_positions([
        _texted_entry(1, "Associate Director", "2018", "Associate Director, 2018-2022",
                      code="D1", end="2022"),
        _texted_entry(2, "Research Scientist", "2015", "Research Scientist, 2015", code="D1"),
    ], code="D1")
    assert _dates_by_title(rows)["Research Scientist"] == "2015"


def test_a_superseded_rung_stays_bare_even_with_an_open_marker():
    rows = _render_positions([
        _texted_entry(1, "Associate Professor of Surgery", "2019", "Associate Professor, 2019 -", code="D1"),
        _texted_entry(2, "Assistant Professor of Surgery", "2013", "Assistant Professor, 2013 -", code="D1"),
    ], code="D1")
    assert _dates_by_title(rows) == {
        "Associate Professor of Surgery": "2019-Present",
        "Assistant Professor of Surgery": "2013",
    }


def test_the_generic_table_takes_the_latest_rank_from_d1_rows_only():
    gen, table = _positions_generator(GENERIC_TABLE_ANCHOR)
    gen._fill_positions({
        "D1": [_texted_entry(1, "Lecturer in Biology", "2016", "Lecturer, 2016", code="D1")],
        "D3": [_texted_entry(2, "Consultant", "2023", "Consultant, 2023", code="D3")],
    })
    assert _dates_by_title(_rendered_rows(table)) == {
        "Lecturer in Biology": "2016-Present",
        "Consultant": "2023",
    }


@pytest.mark.parametrize("title", ["Visiting Professor", "visiting scholar, Fern Program"])
def test_a_visiting_title_is_not_the_latest_rank(title):
    # EGHJRK 74 (#1342): a one-year visit, the CV's latest D1 row, rendered
    # "<year>-Present" at the head of Academic Appointments.
    rows = _render_positions([
        _texted_entry(1, title, "2021", f"2021 {title}, Quexley Institute", code="D1"),
        _texted_entry(2, "Professor of Medicine", "2012", "Professor of Medicine, 2012", code="D1"),
    ], code="D1")
    # The visit follows its source, and the earlier row gains nothing by it.
    assert _dates_by_title(rows) == {title: "2021", "Professor of Medicine": "2012"}


def test_a_visiting_title_still_reads_present_from_an_open_source():
    rows = _render_positions([
        _texted_entry(1, "Visiting Professor", "2021", "Visiting Professor, 2021 - present",
                      code="D1"),
        _texted_entry(2, "Visiting Lecturer", "2021", "Visiting Lecturer, 2021", code="D1"),
        _texted_entry(3, "Professor of Medicine", "2021", "Professor of Medicine, 2021", code="D1"),
    ], code="D1")
    assert _dates_by_title(rows) == {"Visiting Professor": "2021-Present",
                                     "Visiting Lecturer": "2021",
                                     "Professor of Medicine": "2021-Present"}


def test_latest_rank_rows_leaves_a_visiting_title_out_without_moving_the_latest_year():
    records = [_rank_entry(1, "Visiting Professor", "2021"),
               _rank_entry(2, "Professor", "2019"),
               _rank_entry(3, "Revisiting Fellow", "2021")]
    assert _latest_rank_rows(records) == {2}
    assert not is_visiting_title(None) and not is_visiting_title("Advisiting")


def test_latest_rank_rows_reads_d1_start_years_only():
    records = [_rank_entry(1, "Fellow", "2019"),
               _rank_entry(2, "Consultant", "2024", code="D3"),
               _rank_entry(3, "Lecturer", ""),
               _rank_entry(4, "Instructor", "2019-09")]
    before = copy.deepcopy(records)
    assert _latest_rank_rows(records) == {0, 3}
    assert records == before
    assert _latest_rank_rows([_rank_entry(1, "Lecturer", "")]) == set()


# --- (f) duty prose in an appointment title (#1205) --------------------------
# The YUYVIG DYLJXC 661/668 shape, synthetic: stage 4 wrote the role, an FTE
# share and the duties into `title`.

DUTY_TITLE_ROLE = "Visiting Fellow in Example Science, Example Policy Office"
DUTY_TITLE_DUTIES = "50% FTE Appointment to help plan the example programme"


def _duty_title_entry(code="D3"):
    return {
        "element_idx_start": 7,
        "taxonomy_code": code,
        "text": f"{DUTY_TITLE_ROLE} 2013-15\t{DUTY_TITLE_DUTIES}",
        "extracted_fields": {
            "title": f"{DUTY_TITLE_ROLE} - {DUTY_TITLE_DUTIES}",
            "organization": "Example Institute for Science",
            "start_date": "2013", "end_date": "2015",
        },
    }


def _row_spans(table):
    """Per data row, the gridSpan of each of its w:tc cells (1 when unset)."""
    spans = []
    for row in table.rows[1:]:
        spans.append([int(tc.find(qn("w:tcPr") + "/" + qn("w:gridSpan")).get(qn("w:val")))
                      if tc.find(qn("w:tcPr") + "/" + qn("w:gridSpan")) is not None else 1
                      for tc in row._tr.findall(qn("w:tc"))])
    return spans


@pytest.mark.parametrize("code", ["D1", "D2", "D3"])
def test_a_duty_title_shows_only_the_role_and_the_duties_on_a_row_under_it(code):
    gen, table = _positions_generator(TABLE_ANCHORS[code])
    gen._fill_positions({code: [_duty_title_entry(code)]})

    rows = _rendered_rows(table)
    assert rows[0] == [DUTY_TITLE_ROLE, "Example Institute for Science", "2013-2015"]
    # The continuation row is one cell spanning the table's three columns.
    assert rows[1] == [DUTY_TITLE_DUTIES] * 3
    assert _row_spans(table) == [[1, 1, 1], [3]]
    assert gen.stats["entries_inserted"] == 1
    assert gen.stats["appointment_title_duties_split"] == 1


_SUBPOINT_AUTHOR = "CViche: source text with no template field"


def _deleted_rows(table):
    return [tr for tr in table._tbl.findall(qn("w:tr"))
            if (d := tr.find(f"{qn('w:trPr')}/{qn('w:del')}")) is not None
            and d.get(qn("w:author")) == _SUBPOINT_AUTHOR]


def test_with_sub_points_on_the_duties_row_is_a_tracked_deletion():
    """#1205: with the sub-points on, the duties split off the title are the
    entry's tracked-deleted sub-point -- a deleted row spanning the table --
    and are recorded so the sub-point pass, overflow and recovery skip them."""
    gen, table = _positions_generator(TABLE_ANCHORS["D3"])
    gen.supplementary_subpoints = True
    entry = _duty_title_entry()
    gen._fill_positions({"D3": [entry]})

    deleted = _deleted_rows(table)
    assert len(deleted) == 1 and deleted[0].getprevious() is table.rows[1]._tr
    assert "".join(t.text for t in deleted[0].iter(qn("w:delText"))) == DUTY_TITLE_DUTIES
    assert deleted[0].find(f".//{qn('w:t')}") is None  # nothing left once accepted
    assert _row_spans(table) == [[1, 1, 1], [3]]
    assert gen._subpoint_lines == [
        f"{DUTY_TITLE_ROLE} Example Institute for Science 2013-2015 {DUTY_TITLE_DUTIES}"]
    assert gen._subpoint_entry_ids == {id(entry)}
    # Its placement, for the render sidecar: the entry's index and code (#1205).
    assert gen._subpoint_placements == [SubpointPlacement(7, "D3", (DUTY_TITLE_DUTIES,))]
    assert gen.stats["appointment_title_duties_split"] == 1


def test_the_duties_placement_holds_the_text_the_row_holds():
    """The duties' placement is the deleted row's own text, control
    characters stripped as the row's are: the doctor finds a placement's text
    among the docx's sub-points."""
    gen, table = _positions_generator(TABLE_ANCHORS["D3"])
    gen.supplementary_subpoints = True
    entry = _duty_title_entry()
    fields = entry["extracted_fields"]
    fields["title"] = fields["title"].replace("Appointment", "Appoint\x0bment")
    gen._fill_positions({"D3": [entry]})

    (deleted,) = _deleted_rows(table)
    assert "".join(t.text for t in deleted.iter(qn("w:delText"))) == DUTY_TITLE_DUTIES
    assert gen._subpoint_placements == [SubpointPlacement(7, "D3", (DUTY_TITLE_DUTIES,))]


def test_a_child_appointments_duties_are_placed_under_its_parents_index():
    """A tab-joined child record is text of its parent's source element, so
    the duties split off its title are placed under the parent's index, the
    stage-4 entry the doctor reads them for, not under no entry (#1205)."""
    duties = "to coordinate the example regional response network"
    gen, table = _positions_generator(TABLE_ANCHORS["D2"])
    gen.supplementary_subpoints = True
    parent = _tab_joined_entry([(f"Attending Physician {duties}", "07/2002", "06/2003")], idx=42)
    gen._fill_positions({"D2": [parent]})

    (deleted,) = _deleted_rows(table)
    assert "".join(t.text for t in deleted.iter(qn("w:delText"))) == duties
    assert gen._subpoint_placements == [SubpointPlacement(42, "D2", (duties,))]


def test_with_track_changes_off_the_duties_stay_a_plain_row():
    """A deletion means nothing without track changes, so the #1641 plain row stays."""
    gen, table = _positions_generator(TABLE_ANCHORS["D3"])
    gen.supplementary_subpoints, gen.emit_track_changes = True, False
    gen._fill_positions({"D3": [_duty_title_entry()]})

    assert _deleted_rows(table) == []
    assert _rendered_rows(table)[1] == [DUTY_TITLE_DUTIES] * 3
    assert gen._subpoint_lines == [] and gen._subpoint_entry_ids == set()


def test_a_title_without_duty_prose_gets_no_continuation_row():
    entry = _duty_title_entry()
    entry["extracted_fields"]["title"] = DUTY_TITLE_ROLE
    gen, table = _positions_generator(TABLE_ANCHORS["D3"])
    gen._fill_positions({"D3": [entry]})

    assert _rendered_rows(table) == [[DUTY_TITLE_ROLE, "Example Institute for Science", "2013-2015"]]
    assert "appointment_title_duties_split" not in gen.stats


def test_the_title_cell_holds_the_role_only():
    title, _institution, _dates = _position_row_cells(_duty_title_entry())
    assert title == [(DUTY_TITLE_ROLE, False, "")]


def test_a_placeholder_title_still_reads_as_no_title():
    entry = _duty_title_entry()
    entry["extracted_fields"]["title"] = "Title"
    title, _institution, _dates = _position_row_cells(entry)
    assert title == [("", False, "")]


def test_the_split_does_not_change_the_record():
    entry = _duty_title_entry()
    before = copy.deepcopy(entry)
    gen, _table = _positions_generator(TABLE_ANCHORS["D3"])
    gen._fill_positions({"D3": [entry]})
    assert entry == before


# --- (h) #1692: carry-forward only from a row that could be the parent -------
#
# Propagation used to fill a blank employer from the nearest preceding record
# that named one, one code list at a time. NECRGC RSVENL: an
# organization-only D3 row (1981-present) heads the D1 professorships beneath
# it, but the D1 pass never saw it and gave all five the employer of a
# 1975-1976 D1 row, with that row's 5b city.

EMPLOYMENT = ["Employment"]


def _coded(code, idx, title, institution, start="", end="", hierarchy=EMPLOYMENT):
    entry = _position_entry(idx, title, institution, hierarchy, start, end)
    entry["taxonomy_code"] = code
    return entry


def _rsvenl_shape():
    """D1 (own employer, 1975-1976), D3 org-only parent (1981-present), then
    D1 rows that name no employer, from 1981 on."""
    earlier = _coded("D1", 16, "Assistant Professor, Computer Science",
                     "Quexley College", "1975", "1976")
    earlier["institution_enrichment"] = {"city": "Crab Hollow", "state": "ZQ"}
    parent = _coded("D3", 18, "", None, "1981", "present")
    parent["extracted_fields"]["organization"] = "Norvale University"  # D3's employer field
    children = [_coded("D1", 19, "Assistant Professor, Anesthesiology", "", "1981", "1987"),
                _coded("D1", 20, "Associate Professor, Anesthesiology", "", "1987", "1992"),
                _coded("D1", 22, "Professor Emeritus", "", "2016", "present")]
    return earlier, parent, children


def _fill_all_three(entries_by_code):
    """`_fill_positions` over a document holding all three D tables; returns
    the rendered rows of each, keyed by code."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    gen.doc.add_paragraph("D. POSITIONS")
    tables = {}
    for code, anchor in TABLE_ANCHORS.items():
        gen.doc.add_paragraph().add_run(anchor).bold = True
        tables[code] = gen.doc.add_table(rows=1, cols=3)
        for i, header in enumerate(["Title", "Institution/Location", "Dates"]):
            tables[code].rows[0].cells[i].text = header
    gen._fill_positions(entries_by_code)
    return {code: _rendered_rows(table) for code, table in tables.items()}


def test_an_org_only_d3_row_is_the_parent_of_the_d1_rows_under_it():
    earlier, parent, children = _rsvenl_shape()

    rows = _fill_all_three({"D1": [earlier, *children], "D3": [parent]})

    institutions = {title: institution for title, institution, _dates in rows["D1"]}
    for child in children:
        assert institutions[child["extracted_fields"]["title"]] == "Norvale University"
    assert institutions["Assistant Professor, Computer Science"].startswith("Quexley College")


def test_an_inherited_row_takes_the_parents_enrichment_not_an_earlier_siblings():
    earlier, parent, children = _rsvenl_shape()

    WCMTemplateGenerator._propagate_institution_to_subentries([earlier, parent, *children])

    for child in children:
        assert child[INHERITED_INSTITUTION_KEY] == 18
        assert "institution_enrichment" not in child


def test_a_sibling_that_ended_before_the_record_began_lends_it_no_employer():
    earlier = _coded("D1", 1, "Assistant Professor", "Quexley College", "1975", "1976")
    later = _coded("D1", 2, "Assistant Professor, Anesthesiology", "", "1981", "1987")

    rows = _render_positions([earlier, later], code="D1")

    assert ["Assistant Professor, Anesthesiology", "", "1981-1987"] in rows
    assert INHERITED_INSTITUTION_KEY not in later


def test_a_dated_parent_still_lends_its_employer_to_the_positions_it_contains(caplog):
    """The control: a parent whose span holds its sub-positions -- including
    one starting the very year the parent ends -- still propagates, and no
    refusal is reported."""
    parent = _coded("D2", 1, "", "Lincoln Hospital", "2001", "2004")
    inside = _coded("D2", 2, "Attending Physician", "", "2001", "2003")
    at_the_end = _coded("D2", 3, "Assistant Director", "", "2004", "2004")
    undated = _coded("D2", 4, "Preceptor", "")

    with caplog.at_level(logging.INFO, logger="unified_pipeline.stage6.sections.positions"):
        WCMTemplateGenerator._propagate_institution_to_subentries(
            [parent, inside, at_the_end, undated], verbose=True)

    for entry in (inside, at_the_end, undated):
        assert _institution_of(entry) == "Lincoln Hospital"
    assert "Refused" not in caplog.text


def test_the_nearest_donor_the_dates_allow_is_taken_past_one_they_rule_out():
    heading = _coded("D1", 1, "", "Norvale University", "1981", "present")
    visiting = _coded("D1", 2, "Visiting Professor", "Quexley College", "1983", "1984")
    later = _coded("D1", 3, "Professor", "", "1990", "2000")

    WCMTemplateGenerator._propagate_institution_to_subentries([heading, visiting, later])

    assert _institution_of(later) == "Norvale University"
    assert later[INHERITED_INSTITUTION_KEY] == 1


def test_a_reverse_chronological_ladder_still_shares_its_employer():
    """Only a donor that ENDED before the record began is ruled out: a
    later-dated rank listed first is the same employer the CV names once."""
    current = _coded("D1", 1, "Professor", "Kestrel University", "2011", "present")
    earlier_rank = _coded("D1", 2, "Associate Professor", "", "2007", "2011")

    WCMTemplateGenerator._propagate_institution_to_subentries([current, earlier_rank])

    assert _institution_of(earlier_rank) == "Kestrel University"


def test_a_donor_under_another_heading_is_never_reached_back_to():
    """The scan back past a ruled-out donor stays inside the record's own
    source block: an employer named under an earlier heading, with no blank
    record between to stop the carry there, is still out of scope."""
    elsewhere = _coded("D1", 1, "Instructor", "Quexley College", hierarchy=["Personal Data"])
    ended = _coded("D3", 2, "Clinical Social Worker", "Norvale Clinic", "2003", "2005")
    blank = _coded("D3", 3, "Psychiatric Social Worker", "", "2012", "2014")

    WCMTemplateGenerator._propagate_institution_to_subentries([elsewhere, ended, blank])

    assert _institution_of(blank) == ""


def test_a_refused_carry_is_logged_when_verbose(caplog):
    earlier = _coded("D1", 1, "Assistant Professor", "Quexley College", "1975", "1976")
    later = _coded("D1", 2, "Professor", "", "1981", "1987")

    with caplog.at_level(logging.INFO, logger="unified_pipeline.stage6.sections.positions"):
        WCMTemplateGenerator._propagate_institution_to_subentries([earlier, later], verbose=True)

    assert "Refused institution propagation to 1 entries" in caplog.text


def test_a_record_with_its_own_enrichment_keeps_it_when_it_inherits():
    parent = _coded("D2", 1, "", "Lincoln Hospital", "2001", "2004")
    parent["institution_enrichment"] = {"city": "Crab Hollow"}
    child = _coded("D2", 2, "Attending Physician", "", "2002", "2003")
    child["institution_enrichment"] = {"city": "Kestrel Bay"}

    WCMTemplateGenerator._propagate_institution_to_subentries([parent, child])

    assert _institution_of(child) == "Lincoln Hospital"
    assert child["institution_enrichment"] == {"city": "Kestrel Bay"}


# --- #1697: an appointment held only in the header contact block -------------

CONTACT_TITLE = "Professor of Medicine"


def _contact_entry(title=CONTACT_TITLE, idx=0, **fields):
    """An A record: a header contact block with its appointment fields."""
    return {
        "element_idx_start": idx,
        "taxonomy_code": "A",
        "text": f"Jane Example\t{title}\tDepartment of Medicine\tExample University"
                "\tjane@example.edu\t555-0100",
        "extracted_fields": {
            "name": "Jane Example", "email": "jane@example.edu", "phone": "555-0100",
            "title": title, "department": "Department of Medicine",
            "institution": "Example University", **fields,
        },
    }


def _render_with_contact(entries_by_code, anchor="Academic Appointments"):
    gen, table = _positions_generator(anchor)
    gen._fill_positions(entries_by_code)
    return _rendered_rows(table)


def test_a_contact_block_title_with_no_d1_renders_one_academic_row():
    """The issue's gate, first half: OQBDNQ's shape, no D-coded entry at all."""
    assert _render_with_contact({"A": [_contact_entry()]}) == [
        [CONTACT_TITLE, "Example University, Department of Medicine", ""]]


@pytest.mark.parametrize("d1_title", [CONTACT_TITLE, "  professor of medicine. ", "PROFESSOR  OF MEDICINE"])
def test_a_contact_block_title_a_d1_row_names_adds_no_row(d1_title):
    """The issue's gate, second half: the same title, after normalization."""
    d1 = _position_entry(5, d1_title, "Example University", ["Appointments"], start="2015")
    d1["taxonomy_code"] = "D1"
    rows = _render_with_contact({"A": [_contact_entry()], "D1": [d1]})
    assert len(rows) == 1
    assert rows[0][2] == "2015-Present"


@pytest.mark.parametrize("code", ["D2", "D3"])
def test_a_contact_block_title_another_position_table_names_adds_no_row(code):
    """A title the CV already lists as a hospital or other position is not
    repeated as an academic one."""
    other = _position_entry(5, CONTACT_TITLE, "Example University", ["Positions"], start="2015")
    other["taxonomy_code"] = code
    assert _render_with_contact({"A": [_contact_entry()], code: [other]}) == []


def test_a_contact_block_title_beside_a_different_d1_adds_its_row():
    d1 = _position_entry(5, "Associate Professor of Medicine", "Example University",
                         ["Appointments"], start="2010", end="2015")
    d1["taxonomy_code"] = "D1"
    rows = _render_with_contact({"A": [_contact_entry()], "D1": [d1]})
    assert sorted(row[0] for row in rows) == ["Associate Professor of Medicine", CONTACT_TITLE]


@pytest.mark.parametrize("title", [None, "", "   ", " ; ", {"rank": "Professor"}, [None, ""]])
def test_a_contact_block_without_a_usable_title_adds_no_row(title):
    assert _render_with_contact({"A": [_contact_entry(title=title)]}) == []


def test_two_contact_blocks_with_one_title_add_one_row():
    rows = _render_with_contact({"A": [_contact_entry(idx=0), _contact_entry(idx=9)]})
    assert [row[0] for row in rows] == [CONTACT_TITLE]


def test_the_contact_row_carries_no_contact_line():
    """Only title, department and institution reach the table: no email or
    phone from the A record's text or fields."""
    rows = _render_with_contact({"A": [_contact_entry()]})
    flat = " ".join(" ".join(row) for row in rows)
    assert "jane@example.edu" not in flat
    assert "555-0100" not in flat
    assert "Jane Example" not in flat


def test_a_contact_block_title_renders_into_the_generic_positions_table():
    assert _render_with_contact({"A": [_contact_entry()]}, anchor=GENERIC_TABLE_ANCHOR) == [
        [CONTACT_TITLE, "Example University, Department of Medicine", ""]]


def test_the_contact_block_records_are_not_modified():
    contact = _contact_entry()
    before = copy.deepcopy(contact)
    entries_by_code = {"A": [contact]}
    _render_with_contact(entries_by_code)
    assert contact == before
    assert "D1" not in entries_by_code


def test_the_contact_row_holds_only_the_appointment_fields():
    """The new record is built from title, department and institution alone:
    no contact field and none of the contact block's text, which the
    renderer would otherwise scan for an employer."""
    [row] = _contact_block_appointments([_contact_entry()], [])
    assert row == {
        "taxonomy_code": "D1", "element_idx_start": 0, "text": "",
        "extracted_fields": {"title": CONTACT_TITLE, "department": "Department of Medicine",
                             "institution": "Example University"},
    }


def test_a_contact_block_title_another_section_renders_adds_no_row():
    """A post the CV already lists elsewhere -- a leadership role, say -- is
    in that record's text, and is not repeated as an appointment."""
    leadership = {"element_idx_start": 7, "taxonomy_code": "O",
                  "text": "2018-present  Vice Chair for Research, Department of Medicine",
                  "extracted_fields": {"leadership_role": "Vice Chair for Research"}}
    contact = _contact_entry(title="Vice Chair for Research")
    assert _render_with_contact({"A": [contact], "O": [leadership]}) == []


def test_another_records_text_must_hold_the_title_as_whole_words():
    other = {"element_idx_start": 7, "taxonomy_code": "O",
             "text": "Directorate of Example Studies", "extracted_fields": {}}
    rows = _render_with_contact({"A": [_contact_entry(title="Director")], "O": [other]})
    assert [row[0] for row in rows] == ["Director"]


@pytest.mark.parametrize("title", [
    f"{CONTACT_TITLE}; Director of Example Imaging",
    f"{CONTACT_TITLE}\nDirector of Example Imaging",
    [CONTACT_TITLE, "Director of Example Imaging"],
])
def test_a_contact_block_with_two_posts_adds_only_the_one_not_named(title):
    """A block stating two posts: the one a D1 row already names is dropped,
    the other still gains its row."""
    d1 = _position_entry(5, CONTACT_TITLE, "Example University", ["Appointments"], start="2015")
    d1["taxonomy_code"] = "D1"
    rows = _render_with_contact({"A": [_contact_entry(title=title)], "D1": [d1]})
    assert sorted(row[0] for row in rows) == ["Director of Example Imaging", CONTACT_TITLE]


@pytest.mark.parametrize("title", [
    "MD, PhD", "M.D., Ph.D.", "MD PhD", "MD/PhD", "MD-PhD", "PharmD", "PT, DPT",
    "DO, FACP", "DO, FACOG", "PsyD, ABPP", "DO, ABS", "PharmD, BCACP", "MBBS, MRCP", "MSW, LCSW",
    "MA, LPC", "MS, PA-C", "MSN, ANP-BC", "MSN, PMHNP-BC",
    # a hyphen before a board that starts like a certification suffix
    "MS-BCBA",
    # a separator with nothing after it
    "MD - PhD", "MD, PhD,",
    # listed only with periods ("Psy.M.", "M.S.C.I.")
    "PsyM, LCSW", "MSCI",
    # a master's degree, not a Medical Assistant post
    "MA",
])
def test_a_contact_block_title_of_only_credentials_adds_no_row(title):
    """#2001: stage 4 put the owner's post-nominals in the A title. They name
    no post, so no Academic Appointments row is made from them."""
    assert _render_with_contact({"A": [_contact_entry(title=title)]}) == []


def test_a_contact_block_with_credentials_and_a_post_adds_only_the_post():
    rows = _render_with_contact({"A": [_contact_entry(title="MD, PhD; Director of Example Imaging")]})
    assert [row[0] for row in rows] == ["Director of Example Imaging"]


@pytest.mark.parametrize("title", [
    "Assistant Professor", "Director", "Attending Physician", "Fellow", "Research Associate",
    "Chief, Division of Example Medicine", "Director, MPH Program", "CEO", "VP, CMO",
    "CEO, MBA", "CMO, MD", "Chief, MD", "Prof., MD", "Vice-Chair, MD", "LTC, MD",
    "LCDR, MD", "LCOL, MD",
])
def test_a_contact_block_job_title_still_adds_its_row(title):
    """A post keeps its row: one with a degree word in it, an acronym post
    no degree list names, and either one beside the owner's degree."""
    rows = _render_with_contact({"A": [_contact_entry(title=title)]})
    assert [row[0] for row in rows] == [title]


@pytest.mark.parametrize("title", ["FACS", "PT", "LCSW, LMFT"])
def test_a_contact_block_title_with_no_listed_degree_keeps_its_row(title):
    """A title counts as credentials only beside a degree `CREDENTIALS`
    lists: an acronym of fellowship or licence shape alone keeps its row, as
    before #2001, since an unlisted acronym could be a post."""
    rows = _render_with_contact({"A": [_contact_entry(title=title)]})
    assert [row[0] for row in rows] == [title]


@pytest.mark.parametrize("header_span, titled_spans, kept", [
    # #1703: the titled row covers only the tail of the employment span
    (("07/00", "05/10"), [("2005", "2010")], True),
    # the header runs on after every titled row ends
    (("2005", "present"), [("2005", "2010")], True),
    # covered by one titled row, or by two between them: still redundant
    (("2005", "2010"), [("2005", "2010")], False),
    (("2000", "2010"), [("2000", "2005"), ("2005", "2010")], False),
    # same year, month on one side only: nothing proven, dropped as before
    (("07/05", "2010"), [("2005", "2010")], False),
    (("2005", "present"), [("2008", "present")], True),
    (("2008", "present"), [("2005", "present")], False),
])
def test_an_employer_summary_is_dropped_only_when_titled_rows_cover_its_span(
        header_span, titled_spans, kept):
    """Pins Rule 3 to containment, not overlap (#1703).

    An untitled employer row is redundant only when its titled siblings carry
    its whole span; one they only partly cover is the sole record of the rest.
    """
    header = _position_entry(1, "", "Example Practice", ["Employment"], *header_span)
    titled = [_position_entry(2 + k, f"Role {k}", "Example Practice", ["Employment"], *span)
              for k, span in enumerate(titled_spans)]

    merged = WCMTemplateGenerator._merge_grouped_appointments([header, *titled])

    assert (header in merged) is kept
    assert all(t in merged for t in titled)


def test_an_employer_summary_that_inherited_its_employer_is_still_dropped():
    """Pins the #1703 keep to a header that names its own employer.

    A bare "07/90 - present" line inherits the row above's employer; its
    extra span would render as a wrong "Employer | 07/90-Present" row.
    """
    titled = _position_entry(1, "Professor", "Example University", ["Faculty"], "1989-09", "1990-07")
    header = _position_entry(2, "", "Example University", ["Faculty"], "1990-07", "present")
    header[INHERITED_INSTITUTION_KEY] = 1

    merged = WCMTemplateGenerator._merge_grouped_appointments([titled, header])

    assert merged == [titled]
