"""Section O (leadership) round-2 review fix: PR #625, thread 3850828607.

`_fill_leadership` used to locate its section with a two-step search:
first the substring "INSTITUTIONAL LEADERSHIP", then -- if that failed --
the bare substring "Leadership". The real WCM template
(key_files/wcm_cv_template_faculty_october_2022_final.docx) has several
other bold headings that contain "Leadership" as a substring and appear
before or after the real O section: "Clinical Leadership" (para 104),
"Leadership and mentoring in programs" (para 138), and "Leadership in
Extramural Organizations" (para 168). If the primary search ever failed to
find the canonical header, the loose fallback could bind Section O's table
to one of those near-miss headings instead, silently writing leadership
rows into the wrong section of the document.

The reviewer asked for an exact canonical-header match that fails closed
(renders nothing) rather than binding to the wrong heading. These tests
pin both halves of that fix:

- the canonical header, taken verbatim from the real template, still binds
  and renders (the HARD SAFETY GATE "still renders" proof); and
- a near-miss heading that the old loose fallback would have matched does
  NOT bind -- the wrong table is left untouched and nothing is inserted.
  (`TestNearMissHeadingDoesNotBind` also stands as the regression pin for
  #664 item 3, "generic 'Leadership' substring fallback can mismatch" --
  that fallback was already removed by this same commit; no new code is
  needed for item 3 in this PR, only this existing coverage.)

This file also carries two later, independent fixes to the same section
writer that landed together in one PR for review efficiency (all three
touch `_fill_leadership`/`_add_leadership_row`, share fixtures, and are
each too small to justify a fourth test file):

- #627: a 1- or 2-line entry whose raw text still carries an unresolved
  pipe-separated date column bypassed the shared #572 line parser the same
  way sibling P's did (`TestUnresolvedPipeRoutesThroughSharedParser`); and
- #664 items 2 and 6: `_find_table_after_paragraph`'s purely positional walk
  is validated at this call site before it is mutated
  (`TestTableShapeValidation`), and `_add_leadership_row` no longer writes
  nothing for a 0-/1-column table (`TestSingleColumnFallback`).

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_leadership_round2.py -p no:cacheprovider
"""

import sys
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage4.schemas import FIELD_SCHEMAS, STAGE4_RECORDS_KEY  # noqa: E402
from unified_pipeline.stage6.fan_out import fan_out_multi_record_entries  # noqa: E402
from unified_pipeline.stage6.formatting import format_date_range  # noqa: E402
from unified_pipeline.stage_6_word_template import WCMTemplateGenerator  # noqa: E402

# The exact string is asserted independently of the leadership module's own
# _LEADERSHIP_SECTION_HEADER constant -- if that constant itself were typo'd,
# comparing against a copy of itself would never catch it. This is a second,
# hand-transcribed copy of the paragraph 156 text in the real template.
CANONICAL_HEADER = "INSTITUTIONAL LEADERSHIP ACTIVITIES"

# A heading the old loose "Leadership" substring fallback would have matched
# (it is bold in the real template, same as the canonical header), but which
# is a completely different section.
NEAR_MISS_HEADING = "Clinical Leadership"


def _real_template_generator():
    """A generator loaded against the actual WCM template, verbose off."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    return gen


def _fake_doc_generator(heading_text: str):
    """A generator over a minimal hand-built doc: one bold heading paragraph
    followed by a 3-column table that already has a sentinel data row.

    Deliberately does NOT contain the canonical header anywhere -- this
    stands in for the "primary search failed" case where the old code fell
    through to its loose substring fallback.
    """
    gen = WCMTemplateGenerator(verbose=False)
    doc = Document()
    heading = doc.add_paragraph()
    run = heading.add_run(heading_text)
    run.bold = True
    table = doc.add_table(rows=1, cols=3)
    table.rows[0].cells[0].text = "Role(s)/Position"
    table.rows[0].cells[1].text = "Institution/Location"
    table.rows[0].cells[2].text = "Dates"
    sentinel = table.add_row()
    sentinel.cells[0].text = "SENTINEL-DO-NOT-TOUCH"
    gen.doc = doc
    return gen, table


def _leadership_entry():
    return {
        "text": "Chair, Faculty Council, Weill Cornell Medicine, 2018-2022",
        "extracted_fields": {
            "leadership_role": "Chair, Faculty Council",
            "institution": "Weill Cornell Medicine",
            "start_date": "2018",
            "end_date": "2022",
        },
        "taxonomy_code": "O",
    }


class TestExactCanonicalHeaderStillRenders:
    """HARD SAFETY GATE: a realistic valid input (the real template's exact
    canonical header) must still render after the fix."""

    def test_canonical_header_binds_and_entry_renders(self):
        gen = _real_template_generator()
        entry = _leadership_entry()

        gen._fill_leadership([entry])

        section_idx = gen._find_paragraph_exact(CANONICAL_HEADER)
        assert section_idx is not None, (
            "canonical header missing from the real template -- test setup is stale"
        )
        table = gen._find_table_after_paragraph(section_idx)
        assert table is not None

        data_rows = [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]
        expected_dates = format_date_range("2018", "2022", "O")
        assert data_rows == [("Chair, Faculty Council", "Weill Cornell Medicine", expected_dates)]

        # And the render actually happened, not merely "a row exists somewhere".
        assert gen.stats["tables_populated"] == 1
        assert gen.stats["entries_inserted"] == 1


class TestNearMissHeadingDoesNotBind:
    """Regression pin for thread 3850828607: a heading that only loosely
    contains "Leadership" must not capture Section O's table."""

    def test_near_miss_heading_is_not_bound(self):
        gen, wrong_table = _fake_doc_generator(NEAR_MISS_HEADING)
        entry = _leadership_entry()

        gen._fill_leadership([entry])

        # The wrong table was never touched: still exactly the header row
        # plus the untouched sentinel row.
        rows = [tuple(cell.text for cell in row.cells) for row in wrong_table.rows]
        assert rows == [
            ("Role(s)/Position", "Institution/Location", "Dates"),
            ("SENTINEL-DO-NOT-TOUCH", "", ""),
        ]

        # Fail closed, not fail open: nothing was rendered anywhere.
        assert gen.stats["tables_populated"] == 0
        assert gen.stats["entries_inserted"] == 0

    def test_exact_match_helper_rejects_the_near_miss(self):
        # Narrower unit-level pin on the same fix: _find_paragraph_exact
        # (what _fill_leadership now calls) must not treat the near-miss
        # heading as the canonical header, even though the old substring
        # search would have.
        gen, _ = _fake_doc_generator(NEAR_MISS_HEADING)
        assert gen._find_paragraph_exact(CANONICAL_HEADER) is None
        assert gen._find_paragraph_with_text("Leadership") is not None, (
            "test setup sanity check: the near-miss heading should still be "
            "findable by the old loose substring search"
        )


class TestUnresolvedPipeRoutesThroughSharedParser:
    """#627: a single-line pipe entry used to keep '| date' in the role text
    and take the (wrong) paren date, because only 3+-line entries (or 2-line
    entries with nothing extracted) were routed through the shared #572 line
    parser. A 1-line entry never was, even though it can carry the same
    pipe-separated-date-column shape a flattened source table leaves behind.
    """

    def test_single_line_pipe_entry_uses_shared_parser(self):
        gen = _real_template_generator()
        entry = {
            "text": "Pediatric Education Committee (Chair 2002-present) | 1996-Present",
            "extracted_fields": {},
            "taxonomy_code": "O",
        }

        gen._fill_leadership([entry])

        section_idx = gen._find_paragraph_exact(CANONICAL_HEADER)
        table = gen._find_table_after_paragraph(section_idx)
        data_rows = [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]

        # Mirrors what the shared parser resolves this shape to on sibling P
        # (test_stage6_administrative_activities.py): the pipe date wins, the
        # activity is clean, and the parenthetical role is folded back into
        # it (O's table has no separate Role column).
        assert data_rows == [("Pediatric Education Committee (Chair)", "", "1996-Present")]

    def test_complete_extraction_with_a_pipe_is_not_rerouted(self):
        # Regression guard on the fix above: when extraction already gave a
        # complete role+dates record, a `|` elsewhere in the raw text must
        # NOT send the entry through the multiline reparse -- that path
        # cannot carry institution (#664 item 1, out of scope), so rerouting
        # an already-complete record would silently drop real institution
        # data that was never broken to begin with.
        gen = _real_template_generator()
        entry = {
            "text": "Chair, Faculty Council | Weill Cornell Medicine | 2018-2022",
            "extracted_fields": {
                "leadership_role": "Chair, Faculty Council",
                "institution": "Weill Cornell Medicine",
                "start_date": "2018",
                "end_date": "2022",
            },
            "taxonomy_code": "O",
        }

        gen._fill_leadership([entry])

        section_idx = gen._find_paragraph_exact(CANONICAL_HEADER)
        table = gen._find_table_after_paragraph(section_idx)
        data_rows = [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]

        assert data_rows == [("Chair, Faculty Council", "Weill Cornell Medicine", "2018-2022")]

    def test_two_line_pipe_entry_uses_shared_parser(self):
        # Review round 1 (PR #714, thread 3915867445): the implementation
        # comment above (#627) explicitly claims coverage for both 1- and
        # 2-line unresolved-pipe entries, but until now only the 1-line
        # form was pinned here. Mirrors sibling P's own two-line pipe test
        # (test_stage6_administrative_activities.py) shape-for-shape.
        #
        # Round 2 (PR #714, verifier mutant M4): extraction is fully empty
        # here (`role` is ''), so this entry is actually routed by the
        # OLDER `elif len(lines) > 1 and not role` branch at
        # leadership.py:142, which runs before the `#627` unresolved-pipe
        # branch at :145 ever gets a chance -- deleting :145 does not fail
        # this test. It still stands as the two-line pipe-shape pin for
        # the shared parser's output; the #627 branch at :145 itself is
        # pinned by test_two_line_pipe_entry_with_role_extracted_but_no_dates_uses_shared_parser
        # below, whose shape (role extracted, no dates) is the one that
        # actually reaches :145.
        gen = _real_template_generator()
        entry = {
            "text": "Curriculum Committee (Chair 2005-2010) | 2004-2011\nSecond unrelated line",
            "extracted_fields": {},
            "taxonomy_code": "O",
        }

        gen._fill_leadership([entry])

        section_idx = gen._find_paragraph_exact(CANONICAL_HEADER)
        table = gen._find_table_after_paragraph(section_idx)
        data_rows = [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]

        expected_dates = format_date_range("2004", "2011", "O")
        assert data_rows == [
            ("Curriculum Committee (Chair)", "", expected_dates),
            ("Second unrelated line", "", ""),
        ]

    def test_two_line_pipe_entry_with_role_extracted_but_no_dates_uses_shared_parser(self):
        # Round 2 (PR #714, verifier mutant M4): the shape that actually
        # reaches the #627 branch at leadership.py:145 -- extraction gave
        # a role (so the older `elif len(lines) > 1 and not role` branch
        # at :142 does not fire first) but no dates, and the raw text
        # still carries an unresolved pipe-separated date column.
        gen = _real_template_generator()
        entry = {
            "text": "Chair, Faculty Council | 2004-2011\nSecond unrelated line",
            "extracted_fields": {"leadership_role": "Chair, Faculty Council"},
            "taxonomy_code": "O",
        }

        gen._fill_leadership([entry])

        section_idx = gen._find_paragraph_exact(CANONICAL_HEADER)
        table = gen._find_table_after_paragraph(section_idx)
        data_rows = [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]

        expected_dates = format_date_range("2004", "2011", "O")
        assert data_rows == [
            ("Chair, Faculty Council", "", expected_dates),
            ("Second unrelated line", "", ""),
        ]


class TestFanOutBuiltTextIsNotReparsedAsAPipe:
    """#1556 e: mirrors sibling P. A fan-out child's built line ("Chair |
    Ashby University") is not a source pipe column, so the role and the
    institution render in their own cells from the child's fields."""

    def test_undated_child_renders_role_and_institution_from_its_fields(self):
        records = [{"leadership_role": "Chair", "institution": "Ashby University"},
                   {"leadership_role": "Dean", "institution": "Varnor College"}]
        parent = {"taxonomy_code": "O", "element_idx_start": 3,
                  "text": "Chair at Ashby University, later Dean at Varnor College",
                  "extracted_fields": {**records[-1], STAGE4_RECORDS_KEY: records}}
        children = fan_out_multi_record_entries(
            [parent], FIELD_SCHEMAS, records_key=STAGE4_RECORDS_KEY)
        assert children[0]["text"] == "Chair | Ashby University"

        assert _o_rows(children[0]) == [("Chair", "Ashby University", "")]


class TestTableShapeValidation:
    """#664 item 2: `_find_table_after_paragraph` is a purely positional
    "next <w:tbl> after this paragraph" walk with no check that the table it
    returns actually looks like Section O's own (Role(s)/Position |
    Institution/Location | Dates). Validate at this call site before
    `_clear_table_data` mutates whatever table was found.
    """

    def test_wrong_shaped_table_after_the_real_header_is_not_touched(self):
        # The canonical header is present (so the header-match half of this
        # file's earlier fix succeeds), but the table right after it is
        # shaped like a DIFFERENT section (e.g. Activity/Committee/Role/
        # Dates), not Section O's Role(s)/Position/Institution/Dates.
        gen = WCMTemplateGenerator(verbose=False)
        doc = Document()
        heading = doc.add_paragraph()
        run = heading.add_run(CANONICAL_HEADER)
        run.bold = True
        wrong_table = doc.add_table(rows=1, cols=3)
        wrong_table.rows[0].cells[0].text = "Activity/Committee"
        wrong_table.rows[0].cells[1].text = "Role"
        wrong_table.rows[0].cells[2].text = "Dates"
        sentinel = wrong_table.add_row()
        sentinel.cells[0].text = "SENTINEL-DO-NOT-TOUCH"
        gen.doc = doc

        gen._fill_leadership([_leadership_entry()])

        rows = [tuple(cell.text for cell in row.cells) for row in wrong_table.rows]
        assert rows == [
            ("Activity/Committee", "Role", "Dates"),
            ("SENTINEL-DO-NOT-TOUCH", "", ""),
        ]
        assert gen.stats["tables_populated"] == 0
        assert gen.stats["entries_inserted"] == 0

    def test_correctly_shaped_table_still_renders(self):
        # HARD SAFETY GATE for the same fix: the real template's table
        # (which the exact-header test above already proves renders) must
        # still pass this new validation, not just the near-miss guard.
        gen, table = _fake_doc_generator(CANONICAL_HEADER)

        gen._fill_leadership([_leadership_entry()])

        data_rows = [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]
        assert data_rows == [("Chair, Faculty Council", "Weill Cornell Medicine", "2018-2022")]
        assert gen.stats["tables_populated"] == 1
        assert gen.stats["entries_inserted"] == 1


class TestSingleColumnFallback:
    """#664 item 6: `_add_leadership_row` only handled `num_cols >= 3` and
    `num_cols >= 2` -- a 0- or 1-column table hit neither branch, wrote
    nothing, and `entries_inserted` still incremented. Sibling P's
    `_add_committee_row` already has a single-column fallback; this mirrors
    it.
    """

    def test_one_column_table_folds_role_institution_and_dates_together(self):
        gen = WCMTemplateGenerator(verbose=False)
        doc = Document()
        table = doc.add_table(rows=1, cols=1)
        table.rows[0].cells[0].text = "Role(s)/Position"
        gen.doc = doc

        gen._add_leadership_row(table, "Chair, Faculty Council", "Weill Cornell Medicine", "2018-2022")

        assert table.rows[-1].cells[0].text == "Chair, Faculty Council, Weill Cornell Medicine - 2018-2022"
        assert gen.stats["entries_inserted"] == 1

    def test_zero_column_table_writes_nothing_and_does_not_raise(self):
        gen = WCMTemplateGenerator(verbose=False)
        doc = Document()
        table = doc.add_table(rows=1, cols=1)
        # python-docx's Table.add_row() sizes the new row's cells off
        # tblGrid's gridCol entries, not off any existing row -- stripping
        # them is the only way to make add_row() itself produce a
        # zero-column row, which is what `_add_leadership_row` actually
        # calls.
        grid = table._tbl.tblGrid
        for grid_col in list(grid.gridCol_lst):
            grid.remove(grid_col)
        gen.doc = doc

        # Must not raise, and must not overcount: no cell exists to write
        # into, so `entries_inserted` must not tick either (#664 item 6).
        gen._add_leadership_row(table, "Chair", "WCM", "2018-2022")
        assert len(table.rows[-1].cells) == 0
        assert gen.stats["entries_inserted"] == 0


def test_raw_text_fallback_role_is_not_cut_at_100_characters():
    """#983: a one-line entry with neither role nor institution renders as its
    own text; `original_text[:100]` cut it mid-word."""
    text = ("Chair of the Zorblax Standing Committee on Ferrous Metallurgy and its "
            "Subcommittee on Ceremonial Bunting Standards and Historical Pennant Practice")
    assert len(text) > 100
    gen = _real_template_generator()
    gen._fill_leadership([{"text": text, "extracted_fields": {}, "taxonomy_code": "O"}])
    table = gen._find_table_after_paragraph(gen._find_paragraph_exact(CANONICAL_HEADER))
    assert [row.cells[0].text for row in table.rows[1:]] == [text]


def _o_rows(entry):
    gen = _real_template_generator()
    gen._fill_leadership([entry])
    table = gen._find_table_after_paragraph(gen._find_paragraph_exact(CANONICAL_HEADER))
    return [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]


def _table_row_entry(text, **fields):
    return {"text": text, "extracted_fields": fields, "taxonomy_code": "O",
            "element_type": "table_row", "element_idx_start": 7, "element_idx_end": 7}


class TestWrappedRowRendersAsOneRecord:
    """#987: one table row whose institution cell wraps is one role."""

    WRAPPED = ("Director, Zorblax Studies | Quuxville General Hospital\n"
               "Quuxville, Ohio | Sept. 1999 -\nJune 2010")

    def test_wrapped_row_is_one_row_with_every_token(self):
        rows = _o_rows(_table_row_entry(self.WRAPPED))
        assert len(rows) == 1
        text = " ".join(rows[0])
        for token in self.WRAPPED.replace("|", " ").split():
            assert token in text

    def test_stacked_row_still_splits(self):
        # two records stacked in each cell: equal line counts, not wrapped
        stacked = ("Chair, Alpha Board\nChair, Beta Board | 2001-2003\n2004-2006")
        rows = _o_rows(_table_row_entry(stacked))
        assert len(rows) == 2

    def test_long_stacked_list_with_unequal_columns_still_splits(self):
        names = "\n".join(f"Committee {i}" for i in range(6))
        rows = _o_rows(_table_row_entry(f"{names} | 2001\n2002"))
        assert len(rows) > 1

    def test_two_line_wrapped_row_with_complete_fields_keeps_field_columns(self):
        # would_split is False here (2 lines, role and dates resolved), so the
        # rejoin must NOT fire: the row stays in its 3 field columns.
        text = ("Site Chief, Zorblax Studies | Quuxville General Hospital\n"
                "Quuxville, Ohio | July 2014-June 2017")
        rows = _o_rows(_table_row_entry(
            text, leadership_role="Site Chief, Zorblax Studies",
            institution="Quuxville General Hospital",
            start_date="2014-07", end_date="2017-06"))
        assert rows == [("Site Chief, Zorblax Studies", "Quuxville General Hospital",
                         format_date_range("2014-07", "2017-06", "O"))]
        assert "|" not in rows[0][0]

    def test_entry_without_table_row_element_is_unchanged(self):
        entry = _table_row_entry(self.WRAPPED)
        entry["element_type"] = "paragraph"
        assert len(_o_rows(entry)) > 1


class TestInstitutionReachesTheMultilineRows:
    """#664 item 1: the multiline path used to hardcode institution to ''."""

    def test_pipe_rows_keep_their_institution_column(self):
        text = ("Chair, Alpha Board | Quuxville General Hospital | 2001-2003\n"
                "Director, Beta Center | Frobnitz Institute | 2004-2006\n"
                "Member, Gamma Panel | Wibble College | 2007-2009")
        rows = _o_rows({"text": text, "extracted_fields": {}, "taxonomy_code": "O"})
        assert rows == [
            ("Chair, Alpha Board", "Quuxville General Hospital", "2001-2003"),
            ("Director, Beta Center", "Frobnitz Institute", "2004-2006"),
            ("Member, Gamma Panel", "Wibble College", "2007-2009"),
        ]

    def test_three_line_entry_with_complete_fields_is_still_reparsed(self):
        # O's routing is unchanged by #664: 3+ raw lines re-parse even when the
        # fields are complete, so no line of the text (location, department)
        # is dropped by a three-field row.
        text = ("Director, Zorblax Studies\nQuuxville General Hospital\n"
                "Quuxville, Ohio | Sept. 1999 - 2010")
        entry = {"text": text, "taxonomy_code": "O", "extracted_fields": {
            "leadership_role": "Director, Zorblax Studies",
            "institution": "Quuxville General Hospital",
            "start_date": "1999-09", "end_date": "2010-06"}}
        rendered = " ".join(" ".join(r) for r in _o_rows(entry))
        assert "Quuxville, Ohio" in rendered

    def test_merged_block_with_complete_fields_is_still_split(self):
        # Fields describe the first record only; two dated lines mean the text
        # holds more, so the multiline parser must still see every one.
        text = ("Chair, Alpha Board (Chair 2001-2003)\n"
                "Director, Beta Center (Director 2004-2006)\n"
                "Member, Gamma Panel (Member 2007-2009)")
        rows = _o_rows({"text": text, "taxonomy_code": "O", "extracted_fields": {
            "leadership_role": "Chair, Alpha Board", "institution": "Quuxville General Hospital",
            "start_date": "2001", "end_date": "2003"}})
        assert [r[0] for r in rows] == [
            "Chair, Alpha Board (Chair)", "Director, Beta Center (Director)",
            "Member, Gamma Panel (Member)"]



def _o_entry(**fields):
    return {"text": fields.get("leadership_role", ""), "taxonomy_code": "O",
            "extracted_fields": {"start_date": "2012", "end_date": "2018", **fields}}


_O_DATES = format_date_range("2012", "2018", "O")


class TestDivisionDepartmentReachesTheInstitutionCell:
    """Stage 4 fills `division_department` on O entries, and the writer read it
    only when the institution was empty, so the program or division that told
    one leadership row from the next was dropped in the normal case."""

    def test_division_is_written_before_the_institution(self):
        rows = _o_rows(_o_entry(leadership_role="Program Director",
                                division_department="Zorblax Outcomes Program",
                                institution="Quuxville General Hospital"))
        assert rows == [("Program Director", "Zorblax Outcomes Program, Quuxville General Hospital",
                         _O_DATES)]

    def test_division_alone_still_fills_an_empty_institution(self):
        rows = _o_rows(_o_entry(leadership_role="Program Director",
                                division_department="Zorblax Outcomes Program"))
        assert rows == [("Program Director", "Zorblax Outcomes Program", _O_DATES)]

    def test_division_the_role_already_names_is_not_repeated(self):
        rows = _o_rows(_o_entry(leadership_role="Director, Zorblax Outcomes Program",
                                division_department="Zorblax Outcomes Program",
                                institution="Quuxville General Hospital"))
        assert rows == [("Director, Zorblax Outcomes Program", "Quuxville General Hospital", _O_DATES)]

    def test_division_the_institution_already_names_is_not_repeated(self):
        rows = _o_rows(_o_entry(leadership_role="Chief",
                                division_department="Zorblax Division",
                                institution="Zorblax Division, Quuxville General Hospital"))
        assert rows == [("Chief", "Zorblax Division, Quuxville General Hospital", _O_DATES)]

    def test_a_division_differing_only_in_case_is_not_repeated(self):
        rows = _o_rows(_o_entry(leadership_role="Chief, Zorblax Division",
                                division_department="zorblax division",
                                institution="Quuxville General Hospital"))
        assert rows == [("Chief, Zorblax Division", "Quuxville General Hospital", _O_DATES)]

    def test_function_words_do_not_make_a_division_new(self):
        # "Division of Zorblax" says nothing "Chief, Zorblax Division" does not.
        rows = _o_rows(_o_entry(leadership_role="Chief, Zorblax Division",
                                division_department="Division of Zorblax",
                                institution="Quuxville General Hospital"))
        assert rows == [("Chief, Zorblax Division", "Quuxville General Hospital", _O_DATES)]

    def test_one_new_word_keeps_the_division(self):
        rows = _o_rows(_o_entry(leadership_role="Chief, Zorblax Division",
                                division_department="Pediatric Zorblax Division",
                                institution="Quuxville General Hospital"))
        assert rows == [("Chief, Zorblax Division",
                         "Pediatric Zorblax Division, Quuxville General Hospital", _O_DATES)]

    def test_structured_institution_is_written_as_text_not_a_repr(self):
        rows = _o_rows(_o_entry(leadership_role="Program Director",
                                division_department="Zorblax Outcomes Program",
                                institution={"name": "Quuxville General Hospital"}))
        assert rows == [("Program Director", "Zorblax Outcomes Program, Quuxville General Hospital",
                         _O_DATES)]

if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])


class TestStartOnlyLeadershipDatesReadTheSource:
    """Class 13 (2026-10-02): a one-year chair rendered "<year>-Present"
    because the O table's dates never read the entry's own text."""

    @pytest.mark.parametrize("text, expected", [
        ("2008 Chair, Fictional Search Committee", "2008"),
        ("2008- Chair, Fictional Search Committee", "2008-Present"),
    ])
    def test_start_only_row_reads_its_own_source_text(self, text, expected):
        gen = _real_template_generator()
        entry = {
            "text": text,
            "extracted_fields": {"leadership_role": "Chair",
                                 "organization": "Fictional Search Committee",
                                 "start_date": "2008"},
            "taxonomy_code": "O",
        }

        gen._fill_leadership([entry])

        section_idx = gen._find_paragraph_exact(CANONICAL_HEADER)
        table = gen._find_table_after_paragraph(section_idx)
        data_rows = [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]
        assert [row[-1] for row in data_rows] == [expected]


class TestFurtherSpansReachTheDateCell:
    """EBYSBC E22 (#1245): a second term stage 4 filed under
    `additional_dates` rendered nowhere; the date cell now lists it."""

    def test_a_second_term_follows_the_first(self):
        rows = _o_rows(_o_entry(leadership_role="Interim Chair",
                                institution="Quuxville General Hospital",
                                additional_dates=[{"start_date": "2020", "end_date": "2021"}]))
        assert rows == [("Interim Chair", "Quuxville General Hospital",
                         f"{_O_DATES}, 2020-2021")]


class TestEveryRowIsRecordedAgainstItsEntry:
    """#534 / #1205: every row the writer adds, by any branch, is recorded in
    the row-receipt ledger against the entry it renders, so the receipt says
    the entry was written and the sub-point pass can anchor a role's prose
    only under its own row. A row written after the entry loop is no
    entry's."""

    @pytest.mark.parametrize("entry, rows", [
        # One row from the fields.
        (_leadership_entry(), 1),
        # No role and no institution: one row of the entry's text.
        ({"text": "Chair of the Zorblax Standing Committee", "extracted_fields": {},
          "taxonomy_code": "O"}, 1),
        # One source row whose cells wrap (#987): one rejoined row.
        (_table_row_entry(TestWrappedRowRendersAsOneRecord.WRAPPED), 1),
        # A flattened table (#572, #664): a row per line.
        ({"text": "Chair, Alpha Board | Quuxville General Hospital | 2001-2003\n"
                  "Director, Beta Center | Frobnitz Institute | 2004-2006\n"
                  "Member, Gamma Panel | Wibble College | 2007-2009",
          "extracted_fields": {}, "taxonomy_code": "O"}, 3),
    ])
    def test_each_branch_records_its_rows(self, entry, rows):
        gen = _real_template_generator()
        other = _o_entry(leadership_role="Interim Chair", institution="Wibble College")
        gen._row_receipts.begin_section("leadership")
        gen._fill_leadership([entry, other])
        table = gen._find_table_after_paragraph(gen._find_paragraph_exact(CANONICAL_HEADER))
        stray = table.add_row()
        gen._row_receipts.wrote(stray._tr)

        mine = gen._row_receipts.elements_for(entry)
        assert len(mine) == rows
        recorded = mine + gen._row_receipts.elements_for(other)
        written = [row._tr for row in table.rows[1:-1]]  # not the header, nor the stray row
        assert len(recorded) == len(written)
        assert all(any(element is row for row in written) for element in recorded)
        receipt, = gen._row_receipts.receipts({"leadership": [entry, other]})
        assert (receipt.given, receipt.written, receipt.lost) == (2, 2, ())


class TestTheSchemaFieldWinsOverItsFallbacks:
    """#1205 review: the role cell reads `leadership_role`, then stage 4's
    off-schema `role`, then `position`; the institution cell reads
    `institution`, then `organization` (`supplementary.LEADERSHIP_ROLE_FIELDS`,
    `LEADERSHIP_INSTITUTION_FIELDS`). The first that holds text wins: an
    empty one is passed over."""

    @pytest.mark.parametrize("fields, role", [
        ({"leadership_role": "Program Director", "role": "Zorblax Chair", "position": "Dean"},
         "Program Director"),
        ({"leadership_role": "", "role": "Zorblax Chair", "position": "Dean"}, "Zorblax Chair"),
        ({"role": "", "position": "Dean"}, "Dean"),
    ])
    def test_the_role_cell_reads_the_first_role_field_holding_text(self, fields, role):
        rows = _o_rows(_o_entry(institution="Quuxville General Hospital", **fields))
        assert rows == [(role, "Quuxville General Hospital", _O_DATES)]

    @pytest.mark.parametrize("fields, institution", [
        ({"institution": "Quuxville General Hospital", "organization": "Frobnitz Society"},
         "Quuxville General Hospital"),
        ({"institution": "", "organization": "Frobnitz Society"}, "Frobnitz Society"),
    ])
    def test_the_institution_cell_reads_the_first_institution_field_holding_text(self, fields,
                                                                                 institution):
        rows = _o_rows(_o_entry(leadership_role="Program Director", **fields))
        assert rows == [("Program Director", institution, _O_DATES)]


def _stacked_roles(second_line="Lead | 2015 - present"):
    """One table row stacking two roles, as stage 4 splits it into records.
    The second committee's name wraps onto a line of its own."""
    records = [{"leadership_role": "Member", "institution": "Zorblax Lantern Committee",
                "start_date": "2012-07", "end_date": "2014"},
               {"leadership_role": "Lead", "institution": "Quuxville Bunting Committee",
                "start_date": "2015", "end_date": "present"}]
    parent = {**_table_row_entry("Member, Zorblax Lantern Committee | Member | 07/2012 - 2014\n"
                                 f"Quuxville Bunting Committee\n| {second_line}"),
              "extracted_fields": {**records[-1], STAGE4_RECORDS_KEY: records}}
    return fan_out_multi_record_entries([parent], FIELD_SCHEMAS, records_key=STAGE4_RECORDS_KEY)


_STACKED_ROWS = [
    ("Lead", "Quuxville Bunting Committee", format_date_range("2015", "present", "O")),
    ("Member", "Zorblax Lantern Committee", format_date_range("2012-07", "2014", "O")),
]


class TestStackedRolesRenderOnceFromTheirFields:
    """The last of stage 4's records keeps the parent's whole text;
    re-parsing it printed every sibling again, cut at its line breaks
    (BKPIOV). Sibling of section P's #2040."""

    def _filled(self, entries, subpoints=False):
        """The table's rows as cell texts, and each struck row's text."""
        gen = _real_template_generator()
        gen.supplementary_subpoints = subpoints
        gen._fill_leadership(entries)
        table = gen._find_table_after_paragraph(gen._find_paragraph_exact(CANONICAL_HEADER))
        struck = ["".join(node.text or "" for node in row._tr.iter(qn("w:delText")))
                  for row in table.rows]
        rows = [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]
        return [row for row in rows if any(row)], [text for text in struck if text]

    def test_each_role_is_one_row_and_a_numeric_month_is_not_kept(self):
        # "07/2012" says only a month more than the row's 2012: nothing is kept.
        assert self._filled(_stacked_roles()) == (_STACKED_ROWS, [])
        assert self._filled(_stacked_roles(), subpoints=True) == (_STACKED_ROWS, [])

    def test_a_line_no_row_prints_is_kept_struck_through(self):
        rows, struck = self._filled(_stacked_roles("Lead, zqword | 2015 - present"), subpoints=True)
        assert rows == _STACKED_ROWS
        assert len(struck) == 1 and "zqword" in struck[0]

    def test_with_subpoints_off_that_line_is_a_plain_row_under_its_role(self):
        rows, struck = self._filled(_stacked_roles("Lead, zqword | 2015 - present"))
        assert [row for row in rows if "zqword" not in " ".join(row)] == _STACKED_ROWS
        assert "zqword" in rows[1][0] and len(rows) == 3
        assert struck == []
