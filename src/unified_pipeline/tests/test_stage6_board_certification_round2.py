"""PR #625 review round 2: board_certification.py, 7 threads (2026-08-25).

The reviewer overruled our earlier "pre-existing, deferred to #663" replies
and asked for each of these fixed in this PR, kept local to
`board_certification.py`. One test class per thread; thread ids are in each
class docstring so a reader can match a test back to the review comment.

`TestBlankRowGuardIsUniformAcrossColumnBranches` (2026-09-01) is a later
addition, not one of the 7 threads: it closes #663 item 8, the one item from
that issue this PR takes -- see that class's docstring.

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_board_certification_round2.py -p no:cacheprovider
"""
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import ClassVar

import pytest
from docx import Document
from docx.oxml.ns import qn

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage6.sections.board_certification import (  # noqa: E402
    _RECERTIFIED_CELL_RE,
    CERTIFICATE_NUMBER_PATTERN,
    LATER_RECERTIFICATIONS_FIELD,
    SKIPPED_ROW_CHECK,
    _attach_bare_years,
    _bare_year,
    _classify_cert_token,
    _format_certification_date_str,
    _is_bare_recertification_line,
    _is_certification_header_line,
    _is_fused_certification,
    _reconstruct_certification_rows,
    _reparse_renders_less_than_structured,
    _split_multi,
    _with_recertification,
)
from unified_pipeline.stage6.fan_out import LAST_STAGE4_RECORD  # noqa: E402
from unified_pipeline.stage_6_word_template import WCMTemplateGenerator  # noqa: E402


def _generator():
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    return gen


def _rows_after_board(gen):
    """Data rows (as text tuples) of the table under the Board Certification header."""
    section_idx = None
    for i, para in enumerate(gen.doc.paragraphs):
        text = para.text.strip()
        if text == "Board Certification" or text.startswith("Board Certification:"):
            section_idx = i
            break
    assert section_idx is not None, "template lost its Board Certification header"
    table = gen._find_table_after_paragraph(section_idx)
    assert table is not None
    return [tuple(cell.text for cell in row.cells) for row in table.rows[1:]]


def _board_table(gen):
    """The table under the Board Certification header, or None."""
    section_idx = None
    for i, para in enumerate(gen.doc.paragraphs):
        text = para.text.strip()
        if text == "Board Certification" or text.startswith("Board Certification:"):
            section_idx = i
            break
    assert section_idx is not None, "template lost its Board Certification header"
    return gen._find_table_after_paragraph(section_idx)


def _cell_wt_texts(row):
    """Each cell's text in `row`, read from the raw `w:t` runs directly
    rather than python-docx's computed `cell.text` (#708: the assertion this
    feeds must hold on the actual XML, not on whatever python-docx happens
    to reconstruct). Paragraphs within a cell are joined with '\\n', same as
    `cell.text` does, since the real template's own header cells carry more
    than one `w:p` (e.g. "Certificate # " / "(indicate if board eligible)")."""
    return [
        '\n'.join(
            ''.join(t.text or '' for t in p.iter(qn('w:t')))
            for p in tc.findall(qn('w:p'))
        )
        for tc in row._tr.findall(qn('w:tc'))
    ]


class TestCertificateNumberPatternRejectsMalformed:
    """Thread 3850174961: '-', '--', '123-', '-123' were accepted as certificate numbers."""

    def test_named_malformed_values_are_rejected(self):
        for bad in ["-", "--", "123-", "-123"]:
            assert not CERTIFICATE_NUMBER_PATTERN.match(bad), bad
            # Not just "not a cert number" -- not misclassified as a
            # specialty either (see _HAS_LETTER); a punctuation-only token
            # carries no real data of any kind.
            assert _classify_cert_token(bad) is None, bad

    def test_realistic_certificate_numbers_still_classify(self):
        # Still-renders proof for the tightened grammar: real WCM certificate
        # numbers (a plain number, or hyphen-joined groups) are unaffected.
        assert CERTIFICATE_NUMBER_PATTERN.match("123456")
        assert CERTIFICATE_NUMBER_PATTERN.match("123-456")
        assert _classify_cert_token("123-456") == "cert_number"


class TestMocTokenIsAnchoredAndCaseInsensitive:
    """Thread 3850184512: unanchored, case-sensitive 'MOC' in token substring check."""

    def test_named_misclassification_examples_are_not_years(self):
        assert _classify_cert_token("NONMOC") != "year"
        assert _classify_cert_token("Board MOC Status") != "year"

    def test_real_moc_tokens_still_classify_as_year(self):
        # Still-renders proof: the documented/tested MOC shape keeps working,
        # including lowercase (the case-sensitivity half of the same defect).
        assert _classify_cert_token("MOC 2015") == "year"
        assert _classify_cert_token("moc 2015") == "year"
        assert _classify_cert_token("MOC") == "year"


class TestHeaderLineFilteringIsExactNotSubstring:
    """Thread 3850468238: substring header-keyword filtering could drop real data."""

    def test_real_header_row_is_still_dropped(self):
        assert _is_certification_header_line(
            "Name of Specialty | Board Certificate # | Date of Certification"
        )

    def test_data_line_merely_mentioning_a_header_phrase_is_kept(self):
        # Old substring check: 'date of certification' in line.lower() was
        # True for this line even though it is real specialty content, not a
        # header -- it would have been silently dropped.
        line = "Sports Medicine, awaiting Date of Certification confirmation | 456-789 | 2021"
        assert not _is_certification_header_line(line)

    def test_still_renders_end_to_end(self):
        gen = _generator()
        entry = {
            "text": "Name of Specialty | Board Certificate # | Date of Certification\n"
                    "Sports Medicine, awaiting Date of Certification confirmation | 456-789 | 2021",
            "extracted_fields": {},
        }
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("Sports Medicine, awaiting Date of Certification confirmation", "456-789", "2021"),
        ]


class TestIsFusedCertificationConsidersFullStructure:
    """Threads 3850165177 / 3850459808: fusion decided by cert-number count alone."""

    def test_predicate_true_from_certifying_board_alone(self):
        # Two boards, but only one certificate number extracted -- the old
        # `len(cert_numbers) > 1` check alone would say "not fused".
        fields = {"certifying_board": "Board A, Board B", "certificate_number": "111"}
        assert _is_fused_certification(fields, ["111"]) is True

    def test_predicate_false_for_a_genuine_single_certification(self):
        fields = {"certifying_board": "American Board of Internal Medicine", "certificate_number": "111"}
        assert _is_fused_certification(fields, ["111"]) is False

    def test_multi_board_single_cert_number_renders_as_two_rows_not_one(self):
        # End-to-end: this is exactly the entry shape the reviewer named --
        # multiple specialties, only one extracted certificate number.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "Board A, Board B",
                "certificate_number": "111",
                "year_certified": "2010",
            },
            "text": "Board A | 111 | 2010\nBoard B | 222 | 2012",
        }
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("Board A", "111", "2010"),
            ("Board B", "222", "2012"),
        ]

    def test_break_predicate_back_to_cert_number_count_only_goes_red(self):
        # Rule 6.2 ablation for the fix above: reverting the dispatch to the
        # old `len(cert_numbers) > 1` behaviour must produce ONE flattened
        # row instead of two.
        import unified_pipeline.stage6.sections.board_certification as bc

        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "Board A, Board B",
                "certificate_number": "111",
                "year_certified": "2010",
            },
            "text": "Board A | 111 | 2010\nBoard B | 222 | 2012",
        }

        original = bc._is_fused_certification
        try:
            bc._is_fused_certification = lambda fields, cert_numbers: len(cert_numbers) > 1
            gen._fill_board_certification([entry])
            rows = _rows_after_board(gen)
            assert rows != [("Board A", "111", "2010"), ("Board B", "222", "2012")], (
                "expected the old cert-number-only dispatch to mis-render this "
                f"as one flattened row, got {rows!r}"
            )
            assert len(rows) == 1
        finally:
            bc._is_fused_certification = original


class TestReconstructionFallsBackWithoutDroppingRows:
    """Thread 3850165177: positional specialties[i]/cert_numbers[i]/years[i] pairing.

    HARD SAFETY GATE: unequal token counts must not drop a row. These pin
    the reconstruction directly (unit level) and through the real fill
    method (wire level), then verify the wire test actually depends on the
    reconstruction still rendering every row.
    """

    def test_unequal_lengths_pair_positionally_without_dropping(self):
        rows = _reconstruct_certification_rows(
            ["Internal Medicine", "Cardiology", "Dermatology"], ["111"], ["2010"],
        )
        assert len(rows) == 3
        assert rows == [
            ("Internal Medicine", "111", "2010"),
            ("Cardiology", "", "2010"),
            ("Dermatology", "", "2010"),
        ]

    def test_orphaned_date_does_not_get_dropped_or_misassigned(self):
        # Two specialties/cert numbers, three years -- one year is orphaned.
        rows = _reconstruct_certification_rows(
            ["Internal Medicine", "Cardiology"], ["111", "222"], ["1999", "2005", "2010"],
        )
        assert len(rows) == 2
        assert rows[0] == ("Internal Medicine", "111", "1999")
        assert rows[1] == ("Cardiology", "222", "2005")

    def test_warns_when_counts_disagree(self, caplog):
        with caplog.at_level(logging.WARNING):
            _reconstruct_certification_rows(["A", "B"], ["1"], [])
        assert any("low confidence" in r.message for r in caplog.records)

    def test_does_not_warn_when_counts_agree(self, caplog):
        with caplog.at_level(logging.WARNING):
            _reconstruct_certification_rows(["A"], ["1"], ["1999"])
        assert not any("low confidence" in r.message for r in caplog.records)

    def test_realistic_fused_certification_with_a_malformed_cert_number_still_renders_every_row(self):
        # Still-renders proof combining threads 3850174961 and 3850165177:
        # a realistic two-row fused certification where the second row's
        # certificate number is one of the now-rejected malformed values.
        # Both specialties must still render a row.
        gen = _generator()
        entry = {
            "extracted_fields": {},
            "text": "Internal Medicine | 123-456 | 1999\nCardiology | - | 2005",
        }
        gen._fill_board_certification([entry])
        rows = _rows_after_board(gen)
        assert len(rows) == 2
        assert rows[0] == ("Internal Medicine", "123-456", "1999")
        # Cardiology's malformed "-" certificate number is dropped, not
        # rendered as data -- but the Cardiology row itself is not dropped.
        assert rows[1] == ("Cardiology", "", "2005")

    def test_break_reconstruction_to_drop_mismatched_rows_goes_red(self):
        # Rule 6.2 ablation: a reconstruction that refuses to render on a
        # count mismatch (instead of falling back) must fail this test.
        import unified_pipeline.stage6.sections.board_certification as bc

        def _dropping_reconstruction(specialties, cert_numbers, years):
            if len(specialties) != len(cert_numbers):
                return []
            return list(zip(specialties, cert_numbers, years or [''] * len(specialties)))

        original = bc._reconstruct_certification_rows
        try:
            bc._reconstruct_certification_rows = _dropping_reconstruction
            gen = _generator()
            entry = {
                "extracted_fields": {},
                "text": "Internal Medicine | 123-456 | 1999\nCardiology | - | 2005",
            }
            gen._fill_board_certification([entry])
            rows = _rows_after_board(gen)
            assert rows == [], f"expected the dropping reconstruction to lose both rows, got {rows!r}"
        finally:
            bc._reconstruct_certification_rows = original


class TestSortingMatchesSiblingSections:
    """Thread 3850478580: board certification did not sort entries before rendering.

    Risk: this changes rendered row order for any entry that carries a
    start_date/end_date (most real F2 entries carry only year_certified /
    recertification_date, which the shared sorter does not read -- see the
    comment at the call site -- so those keep their original relative order;
    this test uses start_date/end_date so the reorder is actually exercised).
    """

    def test_entries_with_dates_render_most_recent_first(self):
        gen = _generator()
        entries = [
            {
                "extracted_fields": {
                    "certifying_board": "Older Board", "certificate_number": "111",
                    "start_date": "2005", "end_date": "2005",
                },
                "text": "",
            },
            {
                "extracted_fields": {
                    "certifying_board": "Newer Board", "certificate_number": "222",
                    "start_date": "2020", "end_date": "2020",
                },
                "text": "",
            },
        ]
        gen._fill_board_certification(entries)
        assert _rows_after_board(gen) == [
            ("Newer Board", "222", "2020"),
            ("Older Board", "111", "2005"),
        ]


class TestSortingReadsF2DateFields:
    """Follow-up to thread 3850478580: the shared sorter didn't know F2's
    actual date fields (`year_certified` / `recertification_date`), so real
    board-certification entries -- which carry neither `start_date` nor
    `end_date` -- all keyed to (0, 0, 0) and the sort above was decorative on
    real data. See the comment at chronological.py's date_candidates list.
    """

    def test_year_certified_alone_sorts_most_recent_first(self):
        # (a) Two F2 entries with only `year_certified` (no start_date/end_date
        # at all, matching the real F2 schema) must now sort by it.
        gen = _generator()
        entries = [
            {
                "extracted_fields": {
                    "certifying_board": "Older Board", "certificate_number": "111",
                    "year_certified": "2005",
                },
                "text": "",
            },
            {
                "extracted_fields": {
                    "certifying_board": "Newer Board", "certificate_number": "222",
                    "year_certified": "2020",
                },
                "text": "",
            },
        ]
        gen._fill_board_certification(entries)
        assert _rows_after_board(gen) == [
            ("Newer Board", "222", "2020"),
            ("Older Board", "111", "2005"),
        ]

    def test_year_certified_ablation_goes_red_without_the_field(self):
        # Rule 6.2 ablation for (a): with `year_certified` removed from the
        # candidate list, both entries above key to (0, 0, 0) and Python's
        # stable sort preserves input order -- "Older Board" first, not
        # "Newer Board" -- so this must fail without the fix.
        import unified_pipeline.stage6.sorting.chronological as chrono

        original = chrono.extract_sort_date

        def _without_year_certified(entry):
            fields = entry.get('extracted_fields') or {}
            fields = dict(fields)
            fields.pop('year_certified', None)
            stripped = dict(entry)
            stripped['extracted_fields'] = fields
            return original(stripped)

        chrono.extract_sort_date = _without_year_certified
        try:
            gen = _generator()
            entries = [
                {
                    "extracted_fields": {
                        "certifying_board": "Older Board", "certificate_number": "111",
                        "year_certified": "2005",
                    },
                    "text": "",
                },
                {
                    "extracted_fields": {
                        "certifying_board": "Newer Board", "certificate_number": "222",
                        "year_certified": "2020",
                    },
                    "text": "",
                },
            ]
            gen._fill_board_certification(entries)
            rows = _rows_after_board(gen)
            assert rows != [
                ("Newer Board", "222", "2020"),
                ("Older Board", "111", "2005"),
            ], f"expected stripped year_certified to keep input order, got {rows!r}"
        finally:
            chrono.extract_sort_date = original

    def test_recertification_date_dominates_year_certified(self):
        # (b) An entry with both fields present sorts by whichever we decided
        # dominates: `recertification_date` (the more recent event -- a
        # certification issued in 2005 and recertified in 2020 should sort as
        # a 2020 entry, not a 2005 one) beats a same-entry-shape competitor
        # whose only date is a later `year_certified`.
        gen = _generator()
        entries = [
            {
                # Issued 2005, recertified 2020 -- should sort as "2020".
                "extracted_fields": {
                    "certifying_board": "Recertified Board", "certificate_number": "111",
                    "year_certified": "2005", "recertification_date": "2020",
                },
                "text": "",
            },
            {
                # A plain, never-recertified entry from 2012 -- should sort
                # between the two: after the recertified board's effective
                # 2020, before nothing here, so we only need it to land
                # *after* the recertified board to prove recertification_date
                # (2020) beat year_certified (2005) rather than the reverse.
                "extracted_fields": {
                    "certifying_board": "Plain Board", "certificate_number": "222",
                    "year_certified": "2012",
                },
                "text": "",
            },
        ]
        gen._fill_board_certification(entries)
        rows = _rows_after_board(gen)
        board_names = [row[0] for row in rows]
        assert board_names == ["Recertified Board", "Plain Board"], (
            "recertification_date (2020) should dominate year_certified (2005) "
            f"and outrank the plain 2012 entry, got {board_names!r}"
        )


class TestSortingRegressionGuardOtherSections:
    """(c) Regression guard: an entry shaped like a DIFFERENT section (using
    start_date/end_date, the fields those 15 sibling writers actually rely
    on) must sort exactly as it did before this change -- the two new F2
    candidates must not shift the existing candidates' precedence, since
    every non-F2 section's entries never carry `year_certified` or
    `recertification_date` (F2-only ownership, verified against
    field_schemas_v1.json and field_schemas_v1.1.json: neither field is
    declared under any other taxonomy code).
    """

    def test_non_f2_entries_sort_unchanged_by_start_end_date(self):
        from unified_pipeline.stage6.sorting.chronological import (
            sort_entries_reverse_chronological,
        )

        entries = [
            {"extracted_fields": {"label": "old", "start_date": "2001", "end_date": "2005"}},
            {"extracted_fields": {"label": "new", "start_date": "2015", "end_date": "2020"}},
            {"extracted_fields": {"label": "current", "start_date": "2021", "end_date": "Present"}},
        ]
        ordered = [e["extracted_fields"]["label"] for e in sort_entries_reverse_chronological(entries)]
        assert ordered == ["current", "new", "old"]


class TestNarrowTableSkipsRowInsteadOfBlankOrRaise:
    """Thread 3850492866: missing 1-column/0-column branch in _add_board_cert_row."""

    def test_one_column_table_skips_row_with_warning_not_blank_row(self, caplog):
        gen = _generator()
        narrow_doc = Document()
        table = narrow_doc.add_table(rows=1, cols=1)
        rows_before = len(table.rows)
        entries_before = gen.stats['entries_inserted']

        with caplog.at_level(logging.WARNING):
            gen._add_board_cert_row(table, "Internal Medicine", "123-456", "2020")

        assert len(table.rows) == rows_before, "the just-added blank row must be removed, not left behind"
        assert gen.stats['entries_inserted'] == entries_before
        assert any("too narrow" in r.message for r in caplog.records)

    def test_does_not_raise(self):
        gen = _generator()
        narrow_doc = Document()
        table = narrow_doc.add_table(rows=1, cols=0)
        # Must not raise -- a raise here would abort the rest of the document.
        gen._add_board_cert_row(table, "Internal Medicine", "123-456", "2020")


class TestFusedCertificationPredicateIgnoresBoardNameCommas:
    """DATA-LOSS GATE (2026-08-25): `_is_fused_certification` used to split
    `certifying_board` on commas to detect fusion. Real ABMS board names
    routinely contain a comma of their own ("American Board of Psychiatry
    and Neurology, Inc.", "American Board of Internal Medicine,
    Cardiovascular Disease"), so a genuine single-board entry with a comma
    in its name was misread as fusion and routed to the destructive
    text-reparse path, discarding its structured certificate_number and
    year_certified.
    """

    def test_comma_and_inc_suffix_board_name_keeps_cert_number_and_year(self):
        # The exact regressed case the gate reproduced against HEAD~1 vs
        # HEAD: HEAD~1 rendered ('American Board of Psychiatry and
        # Neurology, Inc.', '54321', '2010'); HEAD rendered ('Diplomate,
        # American Board of Psychiatry and Neurology, Inc.', '', '') -- the
        # certificate number and year were gone.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "American Board of Psychiatry and Neurology, Inc.",
                "certificate_number": "54321",
                "year_certified": "2010",
            },
            "text": "Diplomate, American Board of Psychiatry and Neurology, Inc.",
        }
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("American Board of Psychiatry and Neurology, Inc.", "54321", "2010"),
        ]

    def test_same_entry_with_empty_text_still_renders_its_row(self):
        # Same entry, `text` empty. HEAD silently omitted the entire row --
        # `_parse_and_add_multiple_certifications` returned early on empty
        # text with no log at all.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "American Board of Psychiatry and Neurology, Inc.",
                "certificate_number": "54321",
                "year_certified": "2010",
            },
            "text": "",
        }
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("American Board of Psychiatry and Neurology, Inc.", "54321", "2010"),
        ]

    def test_subspecialty_comma_renders_as_one_row_not_two(self):
        # A comma that separates a board name from its subspecialty, not a
        # second board, must not be misread as fusion either.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "American Board of Internal Medicine, Cardiovascular Disease",
                "certificate_number": "98765",
                "year_certified": "2015",
            },
            "text": "American Board of Internal Medicine, Cardiovascular Disease | 98765 | 2015",
        }
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("American Board of Internal Medicine, Cardiovascular Disease", "98765", "2015"),
        ]

    @pytest.mark.parametrize("sub_board", ["Sub-board", "Sub board"])
    def test_sub_board_is_not_a_second_board(self, sub_board):
        # #2157 item 28: a sub-board of the board already named counted as a
        # second "board", so the entry went to the text reparse and the
        # whole line, years included, landed in the Full Name of Board cell.
        gen = _generator()
        board = f"American Board of Example Medicine, {sub_board} of Invented Care"
        entry = {
            "extracted_fields": {
                "certifying_board": board,
                "certificate_number": None,
                "year_certified": "2003",
                "recertification_date": "2013",
                "specialty": "Invented Care",
            },
            "text": f"{board}, 2003; renewed 2013",
        }
        gen._fill_board_certification([entry], current_year=2026)
        assert _rows_after_board(gen) == [(board, "", "2003 (recertified 2013)")]

    def test_two_boards_with_a_sub_board_are_still_fused(self):
        # The lookbehind skips only the sub-board: a second real board in
        # the same field is still fusion evidence.
        assert _is_fused_certification(
            {"certifying_board": "American Board of Example Medicine, "
                                 "Sub-board of Invented Care, American Board of Other Care"},
            [],
        )

    def test_genuinely_fused_entry_still_takes_the_multi_cert_path(self):
        # Proof the fix did not just disable the fused-certification
        # feature: more than one certificate number/year is still real
        # fusion evidence and still renders every row it did before the fix.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "American Board of Psychiatry and Neurology, Inc.",
                "certificate_number": "111, 222",
                "year_certified": "2010, 2012",
            },
            "text": "American Board of Psychiatry and Neurology, Inc. | 111 | 2010\n"
                    "American Board of Pediatrics | 222 | 2012",
        }
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("American Board of Psychiatry and Neurology, Inc.", "111", "2010"),
            ("American Board of Pediatrics", "222", "2012"),
        ]


class TestRealTemplateHeaderCellsAreFilteredWithoutRejectingData:
    """Defect 3 (accuracy gate, 2026-08-25): `_CERTIFICATION_HEADER_CELLS`
    matched none of the WCM template's own F2 header cells (verified via
    python-docx against
    key_files/wcm_cv_template_faculty_october_2022_final.docx). Widening the
    set must filter the real header row while still keeping a genuine data
    line -- including one that legitimately contains "board", the same word
    the real header cells contain.
    """

    def test_real_template_header_row_is_filtered(self):
        from unified_pipeline.stage6.sections.board_certification import (
            _is_certification_header_line,
        )
        assert _is_certification_header_line(
            "Full Name of Board | Certificate # \n(indicate if board eligible) "
            "| Dates of Certification \n(yyyy–yyyy)"
        )

    def test_genuine_data_line_is_still_kept(self):
        # `entry_lines` (used upstream of this filter) splits strictly on
        # "\n", so a header cell's OWN embedded line break (present in the
        # template's raw cells) already separates it into more than one
        # physical line before this function ever sees a whole row -- that
        # is a pre-existing, out-of-scope limitation of entry_lines, not
        # something this defect touches. This models the realistic case a
        # per-cell filter CAN act on: the header row flattened to one
        # physical line per cell (its own internal whitespace collapsed),
        # which `_normalize_header_cell` folds and matches.
        gen = _generator()
        entry = {
            "text": "Full Name of Board | Certificate # (indicate if board eligible) "
                    "| Dates of Certification (yyyy–yyyy)\n"
                    "American Board of Surgery | 13579 | 2018",
            "extracted_fields": {},
        }
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("American Board of Surgery", "13579", "2018"),
        ]


class TestTheSourceTablesOwnHeaderRowIsNotACertification:
    """#829 (A5IZ6Q): an older template revision's header row "Full Name of
    Board | Certificate # | Dates of Certification" reached stage 4, which
    returned certifying_board="Full Name of Board", and the
    single-certification path rendered it as the faculty member's
    certification."""

    HEADER = "Full Name of Board | Certificate # | Dates of Certification"

    def test_a_header_row_extracted_as_fields_renders_no_row(self):
        gen = _generator()
        gen._fill_board_certification([{
            "text": self.HEADER,
            "extracted_fields": {"certifying_board": "Full Name of Board",
                                 "certificate_number": "Certificate #"},
        }])
        assert _rows_after_board(gen) == []

    def test_a_real_certification_beside_it_still_renders(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": self.HEADER,
             "extracted_fields": {"certifying_board": "Full Name of Board",
                                  "certificate_number": "Certificate #"}},
            {"text": "American Board of Fictional Medicine | 24680 | 2015",
             "extracted_fields": {"certifying_board": "American Board of Fictional Medicine",
                                  "certificate_number": "24680", "year_certified": "2015"}},
        ])
        assert [row[:2] for row in _rows_after_board(gen)] == [
            ("American Board of Fictional Medicine", "24680")]

    def test_header_fields_with_a_real_line_in_the_text_are_kept(self):
        """Header-only fields are not enough: a text line that is real data
        means stage 4 read the wrong line, not that the entry is a header."""
        from unified_pipeline.stage6.sections.board_certification import (
            _is_header_record,
        )
        fields = {"certifying_board": "Full Name of Board", "certificate_number": "Certificate #"}
        assert not _is_header_record(
            fields, self.HEADER + "\nAmerican Board of Fictional Medicine | 24680 | 2015")
        assert _is_header_record(fields, self.HEADER)
        # stage 4 can return certificate_number as a list
        assert _is_header_record(
            {"certifying_board": "Full Name of Board", "certificate_number": ["Certificate #"]},
            self.HEADER)

    def test_older_revision_header_cells_are_header_cells(self):
        assert _is_certification_header_line(self.HEADER)
        assert not _is_certification_header_line("Certificate # 24680")

    ALL_NULL: ClassVar[dict[str, None]] = {
        "certifying_board": None, "certificate_number": None, "year_certified": None,
        "recertification_date": None, "specialty": None}

    def test_an_all_null_header_row_not_spelled_exactly_renders_no_row(self):
        """#1254 (held-out ZXVGAC entry 79.0): a header row whose date column
        reads "Date" matched no exact header cell, stage 4 extracted nothing
        from it, and the text reparse wrote each cell as a certification: 3
        junk rows. It now writes none and is set aside on the receipt."""
        header = {"taxonomy_code": "F2", "element_idx_start": "30.0",
                  "text": "Full Name of Board | Certificate # | Date",
                  "extracted_fields": dict(self.ALL_NULL)}
        real = {"taxonomy_code": "F2", "element_idx_start": "30.1",
                "text": "American Board of Fictional Medicine |  | 11/2011",
                "extracted_fields": {**self.ALL_NULL,
                                     "certifying_board": "American Board of Fictional Medicine",
                                     "year_certified": "2011"}}
        gen = _generator()
        gen._row_receipts.begin_section("board_certification")
        gen._fill_board_certification([header, real])
        gen._row_receipts.end_section()
        assert [row[0] for row in _rows_after_board(gen)] == ["American Board of Fictional Medicine"]
        receipt, = gen._row_receipts.receipts({"board_certification": [header, real]})
        assert (receipt.given, receipt.written, receipt.elsewhere, receipt.lost) == (2, 1, 1, ())

    START_END_HEADER = ("Full Name of Board | Certificate # | "
                        "Dates of Certification (mm/dd/yyyy) – \nStart and End Dates")

    def test_an_all_null_start_and_end_dates_header_renders_no_row(self):
        """#1365 (ZHEUZD-12, JWVTMA-09a): a header row whose date column reads
        "Dates of Certification (mm/dd/yyyy) - Start and End Dates" wrote
        each of its 4 lines as a certification row. It now writes none."""
        header = {"taxonomy_code": "F2", "element_idx_start": "30.0",
                  "text": self.START_END_HEADER,
                  "extracted_fields": dict(self.ALL_NULL)}
        real = {"taxonomy_code": "F2", "element_idx_start": "30.1",
                "text": "American Board of Fictional Medicine | 13579 | 01/01/2012 - 01/01/2022",
                "extracted_fields": {**self.ALL_NULL,
                                     "certifying_board": "American Board of Fictional Medicine",
                                     "certificate_number": "13579"}}
        gen = _generator()
        gen._fill_board_certification([header, real])
        assert [row[0] for row in _rows_after_board(gen)] == ["American Board of Fictional Medicine"]

    def test_a_start_and_end_dates_header_with_a_value_still_renders(self):
        """The new label words do not relax the all-null condition: one
        extracted value keeps the entry."""
        entry = {"taxonomy_code": "F2", "element_idx_start": "30.0",
                 "text": self.START_END_HEADER,
                 "extracted_fields": {**self.ALL_NULL, "year_certified": "2012"}}
        gen = _generator()
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) != []

    def test_an_all_null_record_with_real_text_still_renders(self):
        """All-null fields alone are not a header: a one-line credential
        stage 4 extracted nothing from renders from its text, as before."""
        entry = {"taxonomy_code": "F2", "element_idx_start": 31,
                 "text": "Fictional Surgery - Certified",
                 "extracted_fields": dict(self.ALL_NULL)}
        gen = _generator()
        gen._fill_board_certification([entry])
        assert [row[0] for row in _rows_after_board(gen)] == ["Fictional Surgery - Certified"]


class TestAWholeTableEntryWhoseRowsAreEntriesWritesNoRow:
    """#1254 (held-out MKEQKW entry 73): stage 2 emitted the board table both
    as one entry holding every line, header lines included, and as one entry
    per data row naming it by `parent_idx`. Stage 4 kept the whole-table
    entry's certifications as a records list, the text reparse wrote its
    header lines and both data rows again: 5 junk rows under the 2 real ones."""

    TABLE_TEXT = ("Full Name of Board\tCertificate # \n(indicate if board eligible)\t"
                  "Dates of Certification \n(yyyy\u2013yyyy)\nABFM\t\t2004\nABFM\t\t2014")

    @staticmethod
    def _record(year):
        return {"certifying_board": "ABFM", "certificate_number": None,
                "year_certified": year, "recertification_date": None}

    def _parent(self, records):
        return {"taxonomy_code": "F2", "element_idx_start": 40, "text": self.TABLE_TEXT,
                "extracted_fields": {"records": records}}

    def _row(self, n, year):
        return {"taxonomy_code": "F2", "element_idx_start": f"40.{n}", "parent_idx": 40,
                "text": f"ABFM |  | {year}", "extracted_fields": self._record(int(year))}

    def test_the_whole_table_entry_writes_no_row_and_is_set_aside(self):
        entries = [self._parent([self._record("2004"), self._record("2014")]),
                   self._row(1, "2004"), self._row(2, "2014")]
        gen = _generator()
        gen._row_receipts.begin_section("board_certification")
        gen._fill_board_certification(entries)
        gen._row_receipts.end_section()
        assert _rows_after_board(gen) == [("ABFM", "", "2014"), ("ABFM", "", "2004")]
        receipt, = gen._row_receipts.receipts({"board_certification": entries})
        assert (receipt.given, receipt.written, receipt.elsewhere, receipt.lost) == (3, 2, 1, ())

    def test_a_record_no_row_holds_keeps_the_whole_table_entry(self):
        """One certification only the whole-table entry holds is not
        redundant: the entry still renders, so that certification is not lost."""
        parent = self._parent([self._record("2004"), self._record("2014"),
                               {"certifying_board": "ABEM", "certificate_number": None,
                                "year_certified": "2019", "recertification_date": None}])
        parent["text"] += "\nABEM\t\t2019"
        gen = _generator()
        gen._fill_board_certification([parent, self._row(1, "2004"), self._row(2, "2014")])
        assert any("ABEM" in row[0] for row in _rows_after_board(gen))

    def test_rows_of_another_table_do_not_set_the_entry_aside(self):
        """`parent_idx` must name this entry: rows whose parent is another
        element leave it rendering as before."""
        parent = self._parent([self._record("2004"), self._record("2014")])
        rows = [{**self._row(1, "2004"), "parent_idx": 41}, {**self._row(2, "2014"), "parent_idx": 41}]
        gen = _generator()
        gen._fill_board_certification([parent, *rows])
        assert len(_rows_after_board(gen)) > 2


class TestRejectedTokenIsLogged:
    """Defect 4 (accuracy gate, 2026-08-25): a token like '123-' or '-'
    classifies to None with no log anywhere (§5.3/§5.10)."""

    def test_rejected_token_is_named_in_a_debug_log(self, caplog):
        with caplog.at_level(logging.DEBUG):
            assert _classify_cert_token("123-") is None
        assert any("123-" in r.message for r in caplog.records)

    def test_empty_token_is_not_logged(self, caplog):
        with caplog.at_level(logging.DEBUG):
            assert _classify_cert_token("") is None
        assert not caplog.records


class TestPerRowBackfillFromStructuredFields:
    """Adversarial re-gate follow-up (2026-08-25): `_is_fused_certification`'s
    "more than one occurrence of 'board'" signal fires on real single
    certifications ("Sub-board of the American Board of Psychiatry and
    Neurology"; "American Board of X, Board Eligible" -- the template's own
    certificate column literally reads "Certificate # (indicate if board
    eligible)"). Routed to the free-text reparse, when it recovers a year
    but no certificate number the old whole-entry safety net
    (`not any(cert_num or year for _, cert_num, year in rows)`) does not
    fire, because a year WAS recovered -- so the row rendered with its
    certificate number blanked even though the entry's own structured
    fields had it.

    The fix is per-FIELD, per-ROW backfill, not a smarter predicate: a
    single reparsed row missing a certificate number or date takes it from
    the entry's structured fields when those fields supply exactly one
    unambiguous candidate. It deliberately does NOT apply across multiple
    reparsed rows -- a single structured `certificate_number` cannot be
    attributed to one row out of several without inventing which row it
    belongs to, so that case is left blank and logged instead (§5.3/§5.10).
    """

    def test_sub_board_phrase_backfills_certificate_number_from_structured_fields(self):
        # (a) Real ABPN subspecialty phrasing containing "board" twice. Since
        # #2157 item 28 a sub-board is not fusion evidence, so this now takes
        # the structured row directly; the outcome asserted is unchanged.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "Sub-board of the American Board of Psychiatry and Neurology",
                "certificate_number": "67890",
                "year_certified": "2015",
            },
            "text": "Child and Adolescent Psychiatry, Sub-board of the American Board "
                    "of Psychiatry and Neurology\n2015",
        }
        gen._fill_board_certification([entry])
        rows = _rows_after_board(gen)
        assert len(rows) == 1
        assert rows[0][1] == "67890", f"certificate number was blanked, got {rows[0]!r}"
        assert rows[0][2] == "2015"

    def test_board_eligible_phrase_backfills_certificate_number_from_structured_fields(self):
        # (b) The template's own certificate column reads "Certificate #
        # (indicate if board eligible)" -- extraction plausibly emits this.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "American Board of Surgery, Board Eligible",
                "certificate_number": "11223",
                "year_certified": "2018",
            },
            "text": "American Board of Surgery, Board Eligible\n2018",
        }
        gen._fill_board_certification([entry])
        rows = _rows_after_board(gen)
        assert len(rows) == 1
        assert rows[0][1] == "11223", f"certificate number was blanked, got {rows[0]!r}"
        assert rows[0][2] == "2018"

    def test_genuinely_fused_multi_row_entry_does_not_duplicate_certificate_number(self):
        # (c) A real fusion with its OWN multiple structured certificate
        # numbers/years reparses into two full rows, unchanged from before
        # this fix. The structured `certificate_number` is itself a
        # comma-separated pair here, so it is already ambiguous -- backfill
        # must not pick one of the two and copy it into the row that is
        # missing a token, nor drop that row.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "Board A, Board B",
                "certificate_number": "111, 222",
                "year_certified": "2010, 2012",
            },
            "text": "Board A | 111 | 2010\nBoard B | 2012",
        }
        gen._fill_board_certification([entry])
        rows = _rows_after_board(gen)
        assert rows == [
            ("Board A", "111", "2010"),
            ("Board B", "", "2012"),
        ]
        assert rows[0][1] != rows[1][1], "the two rows must not share one certificate number"

    def test_single_structured_cert_number_not_attributable_across_multiple_rows_is_logged(self, caplog):
        # (d) The structured `certificate_number` here IS a single,
        # unambiguous candidate ("111") -- but the reparse produced two
        # rows, and it cannot be pinned to "Board A" (which already has its
        # own "111") vs "Board B" (which has none) without guessing. Backfill
        # must decline, leave Board B's certificate number blank, and log
        # that it declined rather than doing nothing visibly.
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "Board A, Board B",
                "certificate_number": "111",
                "year_certified": "2010",
            },
            "text": "Board A | 111 | 2010\nBoard B | | 2012",
        }
        with caplog.at_level(logging.WARNING):
            gen._fill_board_certification([entry])
        rows = _rows_after_board(gen)
        assert rows == [
            ("Board A", "111", "2010"),
            ("Board B", "", "2012"),
        ]
        assert any(
            "cannot be attributed to a single row" in r.message for r in caplog.records
        ), [r.message for r in caplog.records]


class TestSingleRowBackfillIsLogged:
    """#696 item 2: the single-row branch of the backfill logs a substitution
    and a skip, with field name and counts but never the CV's values."""

    _SECRET_NUM = "ZQ-90417"

    def _run(self, caplog, fields, text):
        gen = self._gen = _generator()
        with caplog.at_level(logging.INFO):
            gen._fill_board_certification(
                [{"extracted_fields": fields, "text": text}]
            )
        return [r for r in caplog.records if "single reparsed row" in r.message]

    def test_substitution_is_logged_without_the_value(self, caplog):
        records = self._run(
            caplog,
            {
                "certifying_board": "American Board of Zed, Board Eligible",
                "certificate_number": self._SECRET_NUM,
                "year_certified": "2015",
            },
            "Zed Medicine, American Board of Zed, Board Eligible\n2015",
        )
        assert [r.levelno for r in records] == [logging.INFO]
        assert "certificate_number" in records[0].getMessage()
        assert "backfilled" in records[0].getMessage()
        assert self._SECRET_NUM not in records[0].getMessage()

    def test_skip_of_multi_value_structured_field_is_logged(self, caplog):
        records = self._run(
            caplog,
            {
                "certifying_board": "American Board of Zed, Board Eligible",
                "certificate_number": "ZQ-1, ZQ-2",
                "year_certified": "2015",
            },
            "Zed Medicine, American Board of Zed, Board Eligible\n2015",
        )
        assert [r.levelno for r in records] == [logging.WARNING]
        assert "certificate_number" in records[0].getMessage()
        assert "2 values" in records[0].getMessage()
        assert "ZQ-1" not in records[0].getMessage()

    def test_year_substitution_is_logged(self, caplog):
        records = self._run(
            caplog,
            {
                "certifying_board": "American Board of Zed, Board Eligible",
                "certificate_number": "555",
                "year_certified": "2015",
            },
            "Zed Medicine, American Board of Zed, Board Eligible | 555",
        )
        assert [r.levelno for r in records] == [logging.INFO]
        assert "year_certified" in records[0].getMessage()
        # The log claims a backfill: the rendered row must actually carry it.
        assert _rows_after_board(self._gen)[0][2] == "2015"

    def test_year_skip_of_multi_value_structured_field_is_logged(self, caplog):
        records = self._run(
            caplog,
            {
                "certifying_board": "American Board of Zed, Board Eligible",
                "certificate_number": "555",
                "year_certified": "2015, 2016",
            },
            "Zed Medicine, American Board of Zed, Board Eligible | 555",
        )
        assert [r.levelno for r in records] == [logging.WARNING]
        assert "year_certified" in records[0].getMessage()
        assert "2 values" in records[0].getMessage()

    def test_nothing_logged_when_structured_field_is_absent(self, caplog):
        # No candidate at all is not a skip: there is nothing to attribute.
        records = self._run(
            caplog,
            {
                "certifying_board": "American Board of Zed, Board Eligible",
                "year_certified": "2015",
            },
            "Zed Medicine, American Board of Zed, Board Eligible\n2015",
        )
        assert records == []

    def test_nothing_logged_when_structured_year_is_absent(self, caplog):
        records = self._run(
            caplog,
            {
                "certifying_board": "American Board of Zed, Board Eligible",
                "certificate_number": "555",
            },
            "Zed Medicine, American Board of Zed, Board Eligible | 555",
        )
        assert records == []

    def test_nothing_logged_when_row_needs_no_backfill(self, caplog):
        records = self._run(
            caplog,
            {
                "certifying_board": "American Board of Zed, Board Eligible",
                "certificate_number": "555",
                "year_certified": "2015",
            },
            "Zed Medicine | 555 | 2015",
        )
        assert records == []


class TestBlankRowGuardIsUniformAcrossColumnBranches:
    """#663 item 8: the too-narrow (<2 column) branch already dropped a row

    left with nothing written into it (see
    TestNarrowTableSkipsRowInsteadOfBlankOrRaise above, from #625), but that
    guard lived only in the `else` branch. The `>= 3` and `>= 2` branches had
    no equivalent check: given a specialty, certificate number, and dates
    that are all empty or falsy, they wrote every cell as `''` and still
    incremented `entries_inserted` for a row with literally nothing on it.
    The fix moves the check ahead of the column-count branching so it
    applies once, to every branch, instead of needing a copy per branch.
    """

    def test_three_column_table_skips_a_fully_blank_row(self, caplog):
        gen = _generator()
        wide_doc = Document()
        table = wide_doc.add_table(rows=1, cols=3)
        rows_before = len(table.rows)
        entries_before = gen.stats['entries_inserted']

        with caplog.at_level(logging.WARNING):
            gen._add_board_cert_row(table, "", "", "")

        assert len(table.rows) == rows_before, "the blank row must be removed, not left behind"
        assert gen.stats['entries_inserted'] == entries_before
        assert any("skipping blank row" in r.message for r in caplog.records)

    def test_two_column_table_skips_a_fully_blank_row(self, caplog):
        gen = _generator()
        two_col_doc = Document()
        table = two_col_doc.add_table(rows=1, cols=2)
        rows_before = len(table.rows)
        entries_before = gen.stats['entries_inserted']

        with caplog.at_level(logging.WARNING):
            gen._add_board_cert_row(table, "", "", "")

        assert len(table.rows) == rows_before, "the blank row must be removed, not left behind"
        assert gen.stats['entries_inserted'] == entries_before
        assert any("skipping blank row" in r.message for r in caplog.records)

    def test_falsy_but_non_blank_inputs_are_not_treated_as_blank(self):
        # None and "0" style falsy-but-meaningful-if-present inputs aside,
        # this pins that a row with just ONE real value (dates only, as in
        # a certification with no recovered specialty or cert number) still
        # renders -- the guard is "all three empty", not "any one empty".
        gen = _generator()
        doc = Document()
        table = doc.add_table(rows=1, cols=3)
        entries_before = gen.stats['entries_inserted']

        gen._add_board_cert_row(table, "", "", "2020")

        assert len(table.rows) == 2, "a row with a real date must still be written"
        assert table.rows[1].cells[2].text == "2020"
        assert gen.stats['entries_inserted'] == entries_before + 1

    def test_three_and_two_column_tables_still_render_real_content(self):
        # Still-renders proof: the new guard must not touch the ordinary,
        # non-blank path either branch already handled correctly.
        gen = _generator()

        wide_doc = Document()
        wide_table = wide_doc.add_table(rows=1, cols=3)
        gen._add_board_cert_row(wide_table, "Internal Medicine", "123-456", "2020")
        assert tuple(c.text for c in wide_table.rows[1].cells) == (
            "Internal Medicine", "123-456", "2020",
        )

        two_col_doc = Document()
        two_col_table = two_col_doc.add_table(rows=1, cols=2)
        gen._add_board_cert_row(two_col_table, "Internal Medicine", "123-456", "2020")
        assert tuple(c.text for c in two_col_table.rows[1].cells) == (
            "Internal Medicine", "123-456 (2020)",
        )

    def test_whitespace_only_inputs_are_treated_as_blank(self):
        # #663 item 8 follow-up: the date fields cannot deliver this case
        # (format_date_for_section strips first and returns '' for
        # whitespace), but `certifying_board` is read unstripped in
        # _fill_board_certification, so a whitespace-only board makes
        # has_structured_data true and reaches this function as
        # specialty='  '. Truthiness alone ("if not (specialty or
        # cert_number or dates)") does not catch that -- '  ' is truthy --
        # so the guard must strip before testing.
        gen = _generator()
        doc = Document()
        table = doc.add_table(rows=1, cols=3)
        rows_before = len(table.rows)
        entries_before = gen.stats['entries_inserted']

        gen._add_board_cert_row(table, "  ", "\t", " ")

        assert len(table.rows) == rows_before, "a whitespace-only row must be removed, not left behind"
        assert gen.stats['entries_inserted'] == entries_before


class TestEmptyEntriesClearsTemplatePlaceholderRow:
    """#708: `_fill_board_certification([])` used to return before
    `_clear_table_data` ever ran, so the WCM template's own shipped blank
    placeholder data row (real template table 10, row 1) survived into the
    delivered document on every CV with zero F2 entries -- 23 of 66 corpus
    CVs. The clear now always runs once the section header and table are
    located; the row-writing loop is simply a no-op on an empty `entries`
    (round 2: the separate early return after the clear was dead code and
    has been removed). `tables_populated` is gated on `entries` -- a
    cleared placeholder is not a populated table.
    """

    def test_real_template_no_entries_leaves_no_blank_data_row(self):
        gen = _generator()
        table = _board_table(gen)
        assert table is not None
        # Fixture guard: fail loudly, not silently-vacuous, if the shipped
        # template ever stops carrying the placeholder row this test targets.
        assert len(table.rows) == 2, (
            "template fixture drifted: expected header + one placeholder "
            "data row before the fill call"
        )

        gen._fill_board_certification([])

        assert table.rows[1:] == [], (
            "no data row of any kind -- blank or otherwise -- should remain "
            "with zero F2 entries"
        )
        # Header row is untouched -- read via raw w:t so this cannot be
        # satisfied by a header cell python-docx merely reports as non-empty.
        assert _cell_wt_texts(table.rows[0]) == [
            "Full Name of Board",
            "Certificate # \n(indicate if board eligible)",
            "Dates of Certification \n(yyyy–yyyy)",
        ]
        # round 2: a cleared placeholder is not a "populated" table.
        assert gen.stats['tables_populated'] == 0

    def test_one_synthetic_f2_entry_renders_exactly_one_row_no_blank_row(self):
        # Regression guard for the non-empty path: the clear now always
        # runs, so this also proves it doesn't leave a SECOND (blank) row
        # behind alongside the real one.
        gen = _generator()
        entry = {
            "text": "",
            "extracted_fields": {
                "certifying_board": "American Board of Synthetic Medicine",
                "certificate_number": "999999",
                "year_certified": "2019",
            },
        }

        gen._fill_board_certification([entry])

        table = _board_table(gen)
        assert len(table.rows) == 2, "exactly one data row, no blank row alongside it"
        assert _cell_wt_texts(table.rows[1]) == [
            "American Board of Synthetic Medicine", "999999", "2019",
        ]
        assert gen.stats['tables_populated'] == 1


class TestBoardCellCarriesTheSpecialty:
    """#897 item 4: two certifications from one board rendered as identical
    "American Board of Pediatrics" rows. The "Full Name of Board" cell is
    now board + specialty, through the structured path and through
    `_parse_and_add_multiple_certifications`'s structured fallback alike."""

    def test_two_certifications_from_one_board_stay_distinct(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "American Board of Pediatrics, \nCertification in General Pediatrics | 109949 | 10/09/2014",
             "extracted_fields": {"certifying_board": "American Board of Pediatrics",
                                  "specialty": "General Pediatrics",
                                  "certificate_number": "109949", "year_certified": "2014-10-09"}},
            {"text": "American Board of Pediatrics, \nCertification in Pediatric Emergency Medicine | 2611 | 5/21/2019",
             "extracted_fields": {"certifying_board": "American Board of Pediatrics",
                                  "specialty": "Pediatric Emergency Medicine",
                                  "certificate_number": "2611", "year_certified": "2019-05-21"}},
        ])
        assert _rows_after_board(gen) == [
            ("American Board of Pediatrics, Pediatric Emergency Medicine", "2611", "2019"),
            ("American Board of Pediatrics, General Pediatrics", "109949", "2014"),
        ]

    def test_a_specialty_already_in_the_board_name_is_not_repeated(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "American Board of Internal Medicine (Cardiovascular Disease) | 98765 | 2015",
             "extracted_fields": {"certifying_board": "American Board of Internal Medicine (Cardiovascular Disease)",
                                  "specialty": "Cardiovascular Disease",
                                  "certificate_number": "98765", "year_certified": "2015"}},
        ])
        assert _rows_after_board(gen) == [
            ("American Board of Internal Medicine (Cardiovascular Disease)", "98765", "2015"),
        ]

    # #2194 item 46: the board's own name holds the specialty word, so the
    # specialty the CV writes beside the board was taken for a repeat.
    @pytest.mark.parametrize("text", [
        "American Board of Pediatrics \u2013 Pediatrics 11111 03/02/2016",
        "Pediatrics, American Board\tof Pediatrics 11111 03/02/2016",
    ])
    def test_a_specialty_the_line_writes_beside_the_board_is_kept(self, text):
        gen = _generator()
        gen._fill_board_certification([
            {"text": text,
             "extracted_fields": {"certifying_board": "American Board of Pediatrics",
                                  "specialty": "Pediatrics",
                                  "certificate_number": "11111", "year_certified": "2016-03-02"}},
        ])
        assert _rows_after_board(gen) == [("American Board of Pediatrics, Pediatrics", "11111", "2016")]

    @pytest.mark.parametrize(("board", "specialty", "text"), [
        # stage 4 read the specialty off the board's name
        ("American Board of Pediatrics", "Pediatrics", "American Board of Pediatrics 11111 2017"),
        # another certification's line names it
        ("American Board of Pediatrics", "Pediatrics",
         "American Board of Pediatrics 11111 2017\nSample College of Physicians, Pediatrics"),
        # the specialty only inside a longer word
        ("American Board of Surgery", "Surgery", "American Board of Surgery 11111 2017, Neurosurgery unit"),
        # the board string already carries it after its name
        ("American Board of Pediatrics, Pediatrics", "Pediatrics",
         "Pediatrics: American Board of Pediatrics, Pediatrics 11111 2017"),
        ("American Board of Pediatrics - Pediatrics", "Pediatrics",
         "Pediatrics: American Board of Pediatrics - Pediatrics 11111 2017"),
    ])
    def test_a_specialty_the_cell_already_prints_is_not_printed_twice(self, board, specialty, text):
        gen = _generator()
        gen._fill_board_certification([
            {"text": text,
             "extracted_fields": {"certifying_board": board, "specialty": specialty,
                                  "certificate_number": "11111", "year_certified": "2017"}},
        ])
        assert _rows_after_board(gen) == [(board, "11111", "2017")]

    @pytest.mark.parametrize("marker", ["fanned_out_from", "last_stage4_record"])
    def test_a_split_records_text_is_no_evidence_of_a_second_specialty(self, marker):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "American Board of Pediatrics | Pediatrics | 11111 | 2017",
             marker: {"key": "certifications", "index": 0, "count": 2},
             "extracted_fields": {"certifying_board": "American Board of Pediatrics",
                                  "specialty": "Pediatrics",
                                  "certificate_number": "11111", "year_certified": "2017"}},
        ])
        assert _rows_after_board(gen) == [("American Board of Pediatrics", "11111", "2017")]

    @pytest.mark.parametrize(("marker", "cell"), [
        ({}, "American Board of Pediatrics, Pediatrics"),
        # a split record's text is no evidence here either
        ({"last_stage4_record": {"key": "certifications", "index": 1, "count": 2}},
         "American Board of Pediatrics"),
    ])
    def test_the_structured_fallback_keeps_a_specialty_beside_the_board(self, marker, cell):
        gen = _generator()
        gen._fill_board_certification([
            {**marker,
             "text": "2017-2019: American Board of Pediatrics, Pediatrics, Board Eligible",
             "extracted_fields": {"certifying_board": "American Board of Pediatrics",
                                  "specialty": "Pediatrics", "year_certified": "2017, 2019"}},
        ])
        assert [row[0] for row in _rows_after_board(gen)] == [cell]

    def test_no_specialty_renders_the_board_alone(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "American Board of Internal Medicine | 123456 | 2010",
             "extracted_fields": {"certifying_board": "American Board of Internal Medicine",
                                  "specialty": None,
                                  "certificate_number": "123456", "year_certified": "2010"}},
        ])
        assert _rows_after_board(gen) == [("American Board of Internal Medicine", "123456", "2010")]

    # #1245 (pilot WIANVH 103/106): stage 4 kept each exam part and its date
    # under the off-schema `notes`, and the two rows rendered as the same
    # board with a blank date. Invented values.
    def test_off_schema_notes_follow_the_board_in_parentheses(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "American Board of Sample Surgery - Part 1- Pass    7/1998",
             "extracted_fields": {"certifying_board": "American Board of Sample Surgery",
                                  "specialty": "Sample Surgery", "year_certified": None,
                                  "notes": "Part 1 - Pass, 1998-07"}},
            {"text": "American Board of Sample Surgery - Part 2- Pass    7/2002",
             "extracted_fields": {"certifying_board": "American Board of Sample Surgery",
                                  "specialty": "Sample Surgery", "year_certified": None,
                                  "notes": "Part 2 - Pass, 2002-07"}},
        ])
        assert sorted(_rows_after_board(gen)) == [
            ("American Board of Sample Surgery (Part 1 - Pass, 1998-07)", "", ""),
            ("American Board of Sample Surgery (Part 2 - Pass, 2002-07)", "", ""),
        ]

    def test_notes_the_cell_already_holds_are_not_repeated(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "American Board of Sample Medicine (Sample Subspecialty) | 123456 | 2010",
             "extracted_fields": {"certifying_board": "American Board of Sample Medicine (Sample Subspecialty)",
                                  "certificate_number": "123456", "year_certified": "2010",
                                  "notes": "sample subspecialty"}},
        ])
        assert _rows_after_board(gen) == [
            ("American Board of Sample Medicine (Sample Subspecialty)", "123456", "2010")]

    def test_notes_fill_a_board_cell_stage_4_left_blank(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Sample Exam Part 1 | 123456 | 2010",
             "extracted_fields": {"certificate_number": "123456", "year_certified": "2010",
                                  "notes": "Sample Exam Part 1"}},
        ])
        assert _rows_after_board(gen) == [("Sample Exam Part 1", "123456", "2010")]

    @pytest.mark.parametrize("notes", [None, "", "   ", ["Part 1"], {"part": "1"}])
    def test_blank_or_non_text_notes_change_nothing(self, notes):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "American Board of Sample Medicine | 123456 | 2010",
             "extracted_fields": {"certifying_board": "American Board of Sample Medicine",
                                  "certificate_number": "123456", "year_certified": "2010",
                                  "notes": notes}},
        ])
        assert _rows_after_board(gen) == [("American Board of Sample Medicine", "123456", "2010")]


class TestCertificateNumberSeparatorHeuristic:
    """#569: the comma/semicolon split that decides whether an entry is fused.

    `_split_multi` treats `,` and `;` as the same separator, so a mixed
    "111, 222; 333" counts three certifications, exactly like the pure-comma
    and pure-semicolon neighbours. `_is_fused_certification` then fires on
    more than one part.
    """

    def test_pure_comma_splits_into_parts(self):
        assert _split_multi("111, 222, 333") == ["111", "222", "333"]

    def test_pure_semicolon_splits_into_parts(self):
        assert _split_multi("111; 222; 333") == ["111", "222", "333"]

    def test_mixed_comma_and_semicolon_splits_into_the_same_parts(self):
        assert _split_multi("111, 222; 333") == ["111", "222", "333"]

    def test_mixed_separators_drop_empty_parts_and_whitespace(self):
        assert _split_multi(" 111 ,; 222 ;, ") == ["111", "222"]

    def test_single_number_and_blank_are_not_split(self):
        assert _split_multi("111") == ["111"]
        assert _split_multi("") == []
        assert _split_multi(None) == []

    def test_list_input_is_not_resplit_on_separators(self):
        assert _split_multi(["111", " 222 ", ""]) == ["111", "222"]

    def test_fusion_detected_for_pure_comma_pure_semicolon_and_mixed(self):
        for raw in ("111, 222", "111; 222", "111, 222; 333"):
            parts = _split_multi(raw)
            assert _is_fused_certification({"certificate_number": raw}, parts) is True, raw

    def test_single_number_is_not_fused(self):
        assert _is_fused_certification({"certificate_number": "111"}, _split_multi("111")) is False

    def test_mixed_separator_entry_takes_the_multi_cert_path_end_to_end(self):
        gen = _generator()
        entry = {
            "extracted_fields": {
                "certifying_board": "Board A",
                "certificate_number": "111, 222; 333",
                "year_certified": "2010",
            },
            "text": "Board A | 111 | 2010\nBoard B | 222 | 2012\nBoard C | 333 | 2014",
        }
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("Board A", "111", "2010"),
            ("Board B", "222", "2012"),
            ("Board C", "333", "2014"),
        ]


class TestSpecialtyOnlyRecordTakesTheStructuredPath:
    """#1234: a record with a specialty and dates but no board name or number
    used to fall to the raw-text reparse, which put the whole source line in
    the name cell. A year-only line was then skipped without any record."""

    def test_specialty_and_dates_render_as_clean_cells(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Certification in Example Medicine 2010 - 2020",
             "extracted_fields": {"specialty": "Example Medicine",
                                  "start_date": "2010", "end_date": "2020"}},
        ])
        assert _rows_after_board(gen) == [("Example Medicine", "", "2010-2020")]

    def test_specialty_without_dates_renders_the_specialty_alone(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Medicine: Board Certified",
             "extracted_fields": {"specialty": "Example Medicine"}},
        ])
        assert _rows_after_board(gen) == [("Example Medicine", "", "")]

    def test_year_only_line_is_skipped_with_a_render_warning(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "1977", "extracted_fields": {}},
        ])
        assert _rows_after_board(gen) == []
        assert [w["check"] for w in gen._section_failures] == [SKIPPED_ROW_CHECK]
        assert gen._section_failures[0]["severity"] == "WARN"
        assert gen._section_failures[0]["evidence"] == ["year=1977"]

    def test_a_rendered_row_records_no_warning(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Medicine 2012",
             "extracted_fields": {"specialty": "Example Medicine", "year_certified": "2012"}},
        ])
        assert gen._section_failures == []

    def test_a_reparsed_row_that_renders_records_no_warning(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Medicine 2012", "extracted_fields": {}},
        ])
        assert len(_rows_after_board(gen)) == 1
        assert gen._section_failures == []

    def test_multi_line_specialty_only_text_keeps_every_line(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Medicine 2010\nSample Surgery 2012",
             "extracted_fields": {"specialty": "Example Medicine"}},
        ])
        names = [r[0] for r in _rows_after_board(gen)]
        assert len(names) == 2
        assert "Sample Surgery" in names[1]

    def test_multi_line_specialty_with_a_date_keeps_every_line(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Medicine 2010\nSample Surgery 2012",
             "extracted_fields": {"specialty": "Example Medicine",
                                  "start_date": "2010"}},
        ])
        assert len(_rows_after_board(gen)) == 2

    def test_list_specialty_never_renders_a_python_repr(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Medicine 2010\nSample Surgery 2012",
             "extracted_fields": {"specialty": ["Example Medicine", "Sample Surgery"]}},
        ])
        rows = _rows_after_board(gen)
        assert rows and not any("[" in r[0] or "'" in r[0] for r in rows)

    def test_blank_specialty_keeps_the_source_line(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Medicine 2010",
             "extracted_fields": {"specialty": "   ", "start_date": "2010"}},
        ])
        assert [r[0] for r in _rows_after_board(gen)] == ["Example Medicine 2010"]


_RECERT_RANGE = {"start_date": "2008", "end_date": "2018"}


class TestDictValuedCertificationDates:
    """#1233: stage 4 sometimes returns `recertification_date` as a
    `{start_date, end_date}` dict. `_format_certification_date_str` wrapped it
    in `str()` first, no year is findable in the repr, and the Dates cell
    printed the repr. It now reads as the range, the same text the equivalent
    "2008-2018" string has always produced."""

    def test_a_dict_recertification_date_reads_as_the_range(self):
        fields = {"year_certified": "2001", "recertification_date": _RECERT_RANGE}
        assert _format_certification_date_str(fields) == "2001 (recertified 2008-2018)"

    def test_the_dict_renders_the_same_as_the_equivalent_string(self):
        as_dict = {"year_certified": "2001", "recertification_date": _RECERT_RANGE}
        as_text = {"year_certified": "2001", "recertification_date": "2008-2018"}
        assert _format_certification_date_str(as_dict) == _format_certification_date_str(as_text)

    def test_a_dict_with_no_year_certified_is_just_the_range(self):
        assert _format_certification_date_str({"recertification_date": _RECERT_RANGE}) == "2008-2018"

    def test_a_string_recertification_date_is_named_as_a_recertification(self):
        fields = {"year_certified": "2001", "recertification_date": "2008"}
        assert _format_certification_date_str(fields) == "2001 (recertified 2008)"

    def test_a_dict_year_certified_never_renders_as_its_repr(self):
        fields = {"year_certified": {"start_date": "2001", "end_date": "2003"},
                  "recertification_date": "2008"}
        assert _format_certification_date_str(fields) == "2001-2003 (recertified 2008)"

    def test_the_dates_cell_never_holds_a_python_repr(self):
        gen = _generator()
        gen._fill_board_certification([{
            "extracted_fields": {
                "certifying_board": "Example Board of Testing",
                "certificate_number": "A12345",
                "year_certified": "2001",
                "recertification_date": _RECERT_RANGE,
            },
            "text": "Example Board of Testing",
        }])
        assert _rows_after_board(gen) == [
            ("Example Board of Testing", "A12345", "2001 (recertified 2008-2018)"),
        ]


def _certification(label, certified, recertified):
    return {
        "extracted_fields": {
            "certifying_board": label,
            "certificate_number": "A12345",
            "year_certified": certified,
            "recertification_date": recertified,
        },
        "text": label,
    }


def _board_order(entries):
    gen = _generator()
    gen._fill_board_certification(entries)
    return [row[0] for row in _rows_after_board(gen)]


_SHARED_RANGE = {"start_date": "2009", "end_date": "2019"}


class TestRangeValuedRecertificationDoesNotReorderRows:
    """#1233: a `{start_date, end_date}` recertification_date is left out of the
    F2 sort key, as it was while its repr held no year and as the string form of
    a range still is. Two rows sharing one range therefore order by
    `year_certified`, newest first, whatever order stage 4 listed them in."""

    def test_rows_sharing_a_range_read_newest_certified_first(self):
        entries = [
            _certification("Example Older Board", "1994", _SHARED_RANGE),
            _certification("Example Newer Board", "1999", _SHARED_RANGE),
        ]
        assert _board_order(entries) == ["Example Newer Board", "Example Older Board"]

    def test_the_order_does_not_depend_on_the_input_order(self):
        entries = [
            _certification("Example Newer Board", "1999", _SHARED_RANGE),
            _certification("Example Older Board", "1994", _SHARED_RANGE),
        ]
        assert _board_order(entries) == ["Example Newer Board", "Example Older Board"]

    def test_the_dict_range_orders_the_rows_as_the_equivalent_string_does(self):
        text_entries = [
            _certification("Example Older Board", "1994", "2009-2019"),
            _certification("Example Newer Board", "1999", "2009-2019"),
        ]
        dict_entries = [
            _certification("Example Older Board", "1994", _SHARED_RANGE),
            _certification("Example Newer Board", "1999", _SHARED_RANGE),
        ]
        assert _board_order(dict_entries) == _board_order(text_entries)

    def test_a_later_range_does_not_lift_an_earlier_certification(self):
        later_range = {"start_date": "2014", "end_date": "2024"}
        entries = [
            _certification("Example Older Board", "1994", later_range),
            _certification("Example Newer Board", "1999", _SHARED_RANGE),
        ]
        assert _board_order(entries) == ["Example Newer Board", "Example Older Board"]


class TestRecertificationIsNeverTheRangeEnd:
    """EBYSBC E33 (#1245): "certified 2005, recertified 2015" rendered
    "2005-2015", which reads as a certification that lapsed in 2015. The
    recertification year is named as an event; only "Present" and a year
    after the current one (an expiry) still end a range."""

    def _dates(self, **fields):
        return _format_certification_date_str(fields)

    def test_a_past_recertification_year_is_not_the_range_end(self):
        assert self._dates(year_certified="2005", recertification_date="2015") == "2005 (recertified 2015)"

    def test_a_full_date_recertification_reads_as_its_year(self):
        assert self._dates(year_certified="2007-08-21", recertification_date="2017") == "2007 (recertified 2017)"

    def test_present_still_ends_the_range(self):
        assert self._dates(year_certified="2003", recertification_date="present") == "2003-Present"

    def test_a_future_year_is_an_expiry_and_ends_the_range(self):
        future = str(datetime.now().year + 4)
        assert self._dates(year_certified="2008", recertification_date=future) == f"2008-{future}"

    def test_the_expiry_boundary_is_the_year_after_the_current_one(self):
        assert _with_recertification("2008", "2027", current_year=2026) == "2008-2027"
        assert _with_recertification("2008", "2026", current_year=2026) == "2008 (recertified 2026)"

    def test_a_stated_expiry_ends_the_range_over_an_end_date_of_present(self):
        # TXTATQ 364/365 (#1245): end_date "present" returned "2008-Present"
        # before recertification_date was read, losing the 2028 expiry.
        fields = {"year_certified": "2008", "end_date": "present", "recertification_date": "2028"}
        assert _format_certification_date_str(fields, current_year=2026) == "2008-2028"

    def test_a_past_recertification_year_leaves_an_end_date_of_present(self):
        for recert in ("2026", "2015", "not required", ""):
            fields = {"year_certified": "2008", "end_date": "present", "recertification_date": recert}
            assert _format_certification_date_str(fields, current_year=2026) == "2008-Present", recert

    def test_the_current_year_is_a_recertification_not_an_expiry(self):
        this_year = str(datetime.now().year)
        assert self._dates(year_certified="2008", recertification_date=this_year) == f"2008 (recertified {this_year})"

    def test_several_recertification_years_are_listed_not_ranged(self):
        assert self._dates(year_certified="1990", recertification_date="2000, 2010") == "1990 (recertified 2000, 2010)"

    def test_free_text_is_labelled_not_glued_on_as_an_end(self):
        assert self._dates(year_certified="1980", recertification_date="not required") == "1980 (recertification: not required)"

    def test_a_recertification_equal_to_the_certification_year_is_dropped(self):
        assert self._dates(year_certified="2011", recertification_date="2011") == "2011"

    def test_a_recertification_alone_still_renders(self):
        assert self._dates(recertification_date="2009") == "2009"

    def test_a_stated_end_date_still_wins(self):
        assert self._dates(start_date="2011", end_date="present", year_certified="2011",
                           recertification_date="2021") == "2011-Present"

    def test_a_range_the_source_line_writes_itself_is_kept(self):
        fields = {"year_certified": "2013", "recertification_date": "2023"}
        assert _format_certification_date_str(fields, "Example Board 2013 - 2023") == "2013-2023"

    def test_a_slash_pair_in_the_source_line_is_kept_as_written(self):
        fields = {"year_certified": "2000", "recertification_date": "2003"}
        assert _format_certification_date_str(fields, "Example Course 2000/2003") == "2000-2003"

    def test_a_source_line_naming_the_recertification_is_not_a_range(self):
        fields = {"year_certified": "2005", "recertification_date": "2015"}
        assert (_format_certification_date_str(fields, "Example Board, 2005, recertified 2015")
                == "2005 (recertified 2015)")

    def test_a_stated_range_with_a_month_before_each_year_is_kept(self):
        # #2207: the month in front of the end year hid the stated range, so
        # a validity period printed as a recertification once its end passed.
        fields = {"year_certified": "2014-06", "recertification_date": "2024-06"}
        for dates in ("06/2014 – 06/2024", "6/2014-6/2024", "06/15/2014 - 06/15/2024",
                      "Jun 2014 - Jun 2024", "June 2014 — June 2024",
                      "Sept. 2014 - Sept. 2024", "June 15, 2014 - June 15, 2024",
                      "(06/15/2014) – (06/14/2024)"):
            source = f"Example Board of Testing\tA12345\t{dates}"
            assert _format_certification_date_str(fields, source, current_year=2026) == "2014-2024", dates

    def test_a_month_dated_recertification_is_still_named(self):
        fields = {"year_certified": "2014-06", "recertification_date": "2024-06"}
        for source in ("Example Board, 06/2014, recertified 06/2024",
                       "Example Board 06/2014 - renewed 06/2024",
                       "Example Board Jun 2014; recert Jun 2024",
                       "Example Board (06/2014) - (recertified 06/2024)"):
            assert (_format_certification_date_str(fields, source, current_year=2026)
                    == "2014 (recertified 2024)"), source

    def test_the_rendered_row_keeps_a_month_dated_range_its_source_line_states(self):
        gen = _generator()
        entry = _certification("Example Board of Testing", "2014-06", "2024-06")
        entry["text"] = "Example Board of Testing\tA12345\t06/2014 – 06/2024"
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [("Example Board of Testing", "A12345", "2014-2024")]

    def test_the_rendered_row_keeps_a_range_its_source_line_states(self):
        gen = _generator()
        entry = _certification("Example Board of Testing", "2013", "2023")
        entry["text"] = "Example Board of Testing 2013-2023"
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [("Example Board of Testing", "A12345", "2013-2023")]

    def _fused_row(self, text):
        # Two "board"s in the name route the entry to the text reparse.
        gen = _generator()
        gen._fill_board_certification([{"text": text, "extracted_fields": {
            "certifying_board": "Board of Example and Board of Sample",
            "certificate_number": "A12345",
            "year_certified": "2013", "recertification_date": "2023"}}])
        return _rows_after_board(gen)

    def test_the_reparse_backfill_reads_the_source_line(self):
        # One reparsed row with no date: filled from the structured fields.
        assert self._fused_row("Example Specialty 2013-2023")[0][2] == "2013-2023"

    def test_the_structured_fallback_reads_the_source_line(self):
        # Reparse recovers nothing: the whole entry renders from its fields.
        assert self._fused_row("Example Specialty 2013-2023 | Example Note") == [
            ("Board of Example and Board of Sample", "A12345", "2013-2023")]

    def test_the_dates_cell_names_the_recertification(self):
        gen = _generator()
        gen._fill_board_certification([_certification("Example Board of Testing", "2005", "2015")])
        assert _rows_after_board(gen) == [("Example Board of Testing", "A12345", "2005 (recertified 2015)")]


class TestEveryRecertificationYearOnTheLine:
    """#1245 (X6 UXBHHF 123): `recertification_date` holds one value, so a
    line naming two recertifications kept the last and lost the other.
    Invented values."""

    _LINE = "Example Board 2012-current\tBoard certified 2012\tRecertification 2015\tRecertification 2018"

    def _dates(self, recertified, text, own_line=True):
        fields = {"year_certified": "2012", "recertification_date": recertified}
        return _format_certification_date_str(fields, text, own_line=own_line)

    def test_each_recertification_the_line_names_is_listed(self):
        assert self._dates("2018", self._LINE) == "2012 (recertified 2015, 2018)"

    def test_a_listed_run_after_one_recertification_word_is_read(self):
        assert self._dates("2016", "Example Board 2012 (recertified 2014 and 2016)") \
            == "2012 (recertified 2014, 2016)"

    def test_the_years_are_listed_oldest_first(self):
        assert self._dates("2015", "Example Board 2012; Recertified 2018; Recertified 2015") \
            == "2012 (recertified 2015, 2018)"

    def test_a_year_after_another_word_is_not_a_recertification(self):
        assert self._dates("2017", "Example Board 2012\tRecertification: 2017 (Expires 2027)") \
            == "2012 (recertified 2017)"

    def test_a_line_that_does_not_name_stage_4s_year_is_not_read(self):
        assert self._dates("2019", self._LINE) == "2012 (recertified 2019)"

    def test_another_certifications_line_in_the_text_is_not_read(self):
        # PR #1847 review: one unfanned record whose text names two
        # certifications; the first line's 2015 is the other one's.
        fields = {"certifying_board": "Example Board of Sample", "year_certified": "2008",
                  "recertification_date": "2018"}
        text = ("Example Board of Testing, 2005, recertified 2015\n"
                "Example Board of Sample, 2008, recertified 2018")
        assert _format_certification_date_str(fields, text, own_line=True) \
            == "2008 (recertified 2018)"

    def test_two_lines_naming_stage_4s_year_read_neither(self):
        text = ("Example Board of Testing, 2005, recertified 2015, 2018\n"
                "Example Board of Sample, 2008, recertified 2012, 2018")
        assert self._dates("2018", text) == "2012 (recertified 2018)"

    def test_the_rendered_row_ignores_another_certifications_line(self):
        gen = _generator()
        entry = _certification("Example Board of Sample", "2008", "2018")
        entry["text"] = ("Example Board of Testing, 2005, recertified 2015\n"
                         "Example Board of Sample, 2008, recertified 2018")
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("Example Board of Sample", "A12345", "2008 (recertified 2018)")]

    _BARE_LINES = ("Example Board of Testing, 2005\n"
                   "Recertified 2015\n"
                   "Recertified 2025")

    def _bare_dates(self, recertified, text):
        fields = {"year_certified": "2005", "recertification_date": recertified}
        return _format_certification_date_str(fields, text, own_line=True)

    def test_bare_recertification_lines_under_one_certification_are_read(self):
        # PR #1847 review: one certification whose recertifications are
        # each a line of their own.
        assert self._bare_dates("2025", self._BARE_LINES) == "2005 (recertified 2015, 2025)"

    def test_an_earlier_bare_line_reads_the_later_ones(self):
        assert self._bare_dates("2015", self._BARE_LINES) == "2005 (recertified 2015, 2025)"

    def test_the_certification_line_above_bare_lines_is_read(self):
        text = "Example Board of Testing, 2005, recertified 2010\nRecertified 2015"
        assert self._bare_dates("2015", text) == "2005 (recertified 2010, 2015)"

    def test_a_future_bare_line_year_is_not_a_recertification(self):
        # PR #1847 review round 4: a future year reads as an expiry.
        text = "Example Board of Testing, 2005\nRecertified 2015\nRecertified 2030"
        fields = {"year_certified": "2005", "recertification_date": "2015"}
        assert (_format_certification_date_str(fields, text, own_line=True, current_year=2026)
                == "2005 (recertified 2015)")

    def test_bare_lines_under_another_certification_are_not_read(self):
        text = ("Example Board of Testing, 2001\nRecertified 2011\n"
                "Example Board of Sample, 2005\nRecertified 2015\nRecertified 2025")
        assert self._bare_dates("2025", text) == "2005 (recertified 2015, 2025)"
        text = ("Example Board of Sample, 2005\nRecertified 2015\n"
                "Example Board of Testing, 2001\nRecertified 2011")
        assert self._bare_dates("2015", text) == "2005 (recertified 2015)"

    def test_a_recertification_line_naming_its_own_specialty_ends_the_run(self):
        # PR #1847 review round 3: the second line starts "Recertified" but
        # is another certification; the first line's 2011 is not this one's.
        text = ("Example Board of Testing Internal Medicine, 2001, recertified 2011\n"
                "Recertified in Sample Disease (EBT), 2005; recertified 2015")
        assert self._bare_dates("2015", text) == "2005 (recertified 2015)"

    @pytest.mark.parametrize("second_line", [
        "Recertified in Sample Disease, 2010; recertified 2020",
        "Recertified (EBT) 2010; recertified 2020",
    ])
    def test_a_following_line_naming_a_specialty_or_board_is_not_read(self, second_line):
        text = "Example Board of Testing, 2005, recertified 2015\n" + second_line
        assert self._bare_dates("2015", text) == "2005 (recertified 2015)"

    @pytest.mark.parametrize("second_line", [
        "Recertified Sleep Medicine 2005, recertified 2015",
        "Recertified in Sleep Medicine 2005, recertified 2015",
        "Recertified Sleep Medicine, 2005; recertified 2015",
        "Recertified ABSM 2005, recertified 2015",
    ])
    def test_a_recertification_line_naming_any_specialty_is_its_own_certification(
            self, second_line):
        # PR #1847 review round 4: with or without "in", a specialty after
        # the recertification word is another certification, so the first
        # line's 2011 stays out, as on dev.
        text = "Internal Medicine, 2001, Recertified 2011\n" + second_line
        assert self._bare_dates("2015", text) == "2005 (recertified 2015)"

    def test_the_rendered_row_ignores_a_recertification_line_naming_a_specialty(self):
        gen = _generator()
        entry = _certification("Example Board of Testing", "2005", "2015")
        entry["text"] = ("Internal Medicine, 2001, Recertified 2011\n"
                         "Recertified Sleep Medicine 2005, recertified 2015")
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("Example Board of Testing", "A12345", "2005 (recertified 2015)")]

    @pytest.mark.parametrize("line", [
        "Recertified 2015",
        "recertified 2015.",
        "Re-certified 2015",
        "Recertification: 2015",
        "Recertification 2015, 2018",
        "Recertified 2015; 2018 & 2021",
        "Recertified 2015 and 2025",
        "  Recertified 2015  ",
    ])
    def test_a_recertification_word_and_years_alone_is_a_bare_line(self, line):
        assert _is_bare_recertification_line(line)

    @pytest.mark.parametrize("line", [
        "Recertified in 2025",
        "Recertified Sleep Medicine 2015",
        "Recertified 2015 Sleep Medicine",
        "Recertified (ABIM) 2015",
        "Recertified 2015 (expires 2025)",
        "Recertified",
        "Board certified 2015",
        "Recertified 1815",
        "Example Board, 2005",
    ])
    def test_any_other_word_on_the_line_is_not_a_bare_line(self, line):
        assert not _is_bare_recertification_line(line)

    def test_recertified_in_a_year_ends_the_run(self):
        # Round 4 allow-list: "in" is a word the allow-list does not name.
        text = "Example Board of Testing, 2005\nRecertified 2015\nRecertified in 2025"
        assert self._bare_dates("2015", text) == "2005 (recertified 2015)"

    def test_an_indented_bare_recertification_line_is_read(self):
        text = "Example Board of Testing, 2005\nRecertified 2015\n  Recertified 2025"
        assert self._bare_dates("2015", text) == "2005 (recertified 2015, 2025)"

    def test_a_line_that_is_not_the_records_own_is_not_read(self):
        assert self._dates("2018", self._LINE, own_line=False) == "2012 (recertified 2018)"

    def test_the_rendered_row_lists_both_recertifications(self):
        gen = _generator()
        entry = _certification("Example Board of Testing", "2012", "2018")
        entry["text"] = self._LINE
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("Example Board of Testing", "A12345", "2012 (recertified 2015, 2018)")]

    def test_a_fanned_record_does_not_take_its_siblings_years(self):
        # XAYKXA 124: the last of stage 4's records carries the parent's
        # whole line, whose other year is the sibling record's.
        gen = _generator()
        entry = _certification("Example Board of Testing", "2012", "2018")
        entry["text"] = self._LINE
        entry[LAST_STAGE4_RECORD] = {}
        gen._fill_board_certification([entry])
        assert _rows_after_board(gen) == [
            ("Example Board of Testing", "A12345", "2012 (recertified 2018)")]


class TestYearLedFusedRowRendersItsStructuredFields:
    """#1270: a fused entry (its certificate number "1,234" splits in two)
    whose single text line starts with a year recovers no token, the date
    backfill then supplies a year, and the row used to be skipped although
    stage 4 had the board, specialty and number."""

    def test_the_structured_fields_render_instead_of_a_skip(self):
        gen = _generator()
        gen._fill_board_certification([{
            "text": "2010-2021: Example Board of Testing, Sample Medicine (#1,234)",
            "extracted_fields": {
                "certifying_board": "Example Board of Testing",
                "specialty": "Sample Medicine",
                "certificate_number": "1,234",
                "year_certified": "2010", "start_date": "2010", "end_date": "2021",
            },
        }])
        assert _rows_after_board(gen) == [
            ("Example Board of Testing, Sample Medicine", "1,234", "2010-2021")]
        assert gen._section_failures == []

    def test_a_row_with_only_a_date_does_not_beat_the_structured_fields(self):
        assert _reparse_renders_less_than_structured([("", "", "2010")])
        assert not _reparse_renders_less_than_structured([("Sample Medicine", "", "2010")])
        assert not _reparse_renders_less_than_structured([("", "1234", "")])

    def test_one_renderable_row_keeps_the_reparse(self):
        # Only when NO row renders does the structured fallback take over.
        assert not _reparse_renders_less_than_structured(
            [("Sample Medicine", "1234", "2010"), ("", "", "2012")])


class TestBareYearEntryAttachesToTheEntryAbove:
    """#1271 (folded into #1270): an entry whose text is only a year, with
    every stage-4 field empty, becomes the date of the undated entry above it
    in source order; when that entry already has a date it stays a skipped
    row with a render warning, unless the year continues the entry's
    recertification list (#1270, the class below)."""

    def test_the_year_becomes_the_undated_previous_rows_date(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Board of Testing",
             "extracted_fields": {"certifying_board": "Example Board of Testing"}},
            {"text": "2004", "extracted_fields": {}},
        ])
        assert _rows_after_board(gen) == [("Example Board of Testing", "", "2004")]
        assert gen._section_failures == []

    def test_a_text_only_previous_entry_takes_the_year_too(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Sample Medicine", "extracted_fields": {}},
            {"text": "2004", "extracted_fields": {"specialty": ""}},
        ])
        assert _rows_after_board(gen) == [("Sample Medicine", "", "2004")]
        assert gen._section_failures == []

    def test_a_dated_previous_row_keeps_its_date_and_the_year_is_warned(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Board of Testing 2001",
             "extracted_fields": {"certifying_board": "Example Board of Testing",
                                  "year_certified": "2001"}},
            {"text": "2004", "extracted_fields": {}},
        ])
        assert _rows_after_board(gen) == [("Example Board of Testing", "", "2001")]
        assert [w["evidence"] for w in gen._section_failures] == [["year=2004"]]

    def test_a_year_in_the_previous_text_counts_as_a_date(self):
        entries = [{"text": "Sample Medicine 2001", "extracted_fields": {}},
                   {"text": "2004", "extracted_fields": {}}]
        assert _attach_bare_years(entries) == (entries[:1], ["2004"])

    def test_the_previous_entry_is_the_source_order_one_and_is_not_mutated(self):
        first = {"text": "Sample Medicine", "extracted_fields": {"specialty": "Sample Medicine"}}
        second = {"text": "Example Medicine", "extracted_fields": {"specialty": "Example Medicine"}}
        kept, unattached = _attach_bare_years([first, second, {"text": "2004", "extracted_fields": {}}])
        assert unattached == []
        assert kept[0] is first
        assert kept[1]["extracted_fields"] == {"specialty": "Example Medicine", "year_certified": "2004"}
        assert "year_certified" not in second["extracted_fields"]

    def test_a_second_bare_year_does_not_overwrite_the_first(self):
        kept, unattached = _attach_bare_years([
            {"text": "Sample Medicine", "extracted_fields": {}},
            {"text": "2004", "extracted_fields": {}},
            {"text": "2009", "extracted_fields": {}},
        ])
        assert kept[0]["extracted_fields"] == {"year_certified": "2004"}
        assert unattached == ["2009"]

    def test_an_entry_with_any_field_or_more_text_is_not_a_bare_year(self):
        assert _bare_year({"text": "2004", "extracted_fields": {"specialty": "Sample"}}) == ''
        assert _bare_year({"text": "2004 Sample Medicine", "extracted_fields": {}}) == ''
        assert _bare_year({"text": "2004\n2005", "extracted_fields": {}}) == ''
        assert _bare_year({"text": " 2004 ", "extracted_fields": {"specialty": " "}}) == '2004'
        # The source table's own header line above the year is not data.
        assert _bare_year({"text": "Dates of Certification\n2004", "extracted_fields": {}}) == '2004'

    def test_a_bare_year_reaches_the_reparse_no_more(self, caplog):
        # The "counts disagree" line FOKNKW still emitted came from the reparse.
        gen = _generator()
        with caplog.at_level(logging.WARNING):
            gen._fill_board_certification([{"text": "1977", "extracted_fields": {}}])
        assert "counts disagree" not in caplog.text


def _recertified_entry(recertification_date: str | dict = "2005") -> dict:
    """FOKNKW's shape (#1270): a specialty with a certification year and a
    recertification year, both from stage 4, and no board or number."""
    return {"text": "Sample Medicine, October 1998\tRecertification 2005",
            "extracted_fields": {"specialty": "Sample Medicine", "year_certified": "1998",
                                 "recertification_date": recertification_date}}


class TestBareYearUnderARecertifiedEntryIsAFurtherRecertification:
    """#1270 residual (FOKNKW): a bare year under an entry that already names
    a recertification year joins that entry's recertification list instead
    of being skipped with a warning. Every other dated entry still warns."""

    def test_foknkw_renders_the_year_as_a_second_recertification(self):
        gen = _generator()
        gen._fill_board_certification([
            {"text": "Example Medicine, August 1998\tRecertification 2008",
             "extracted_fields": {"specialty": "Example Medicine", "year_certified": "1998",
                                  "recertification_date": "2008"}},
            _recertified_entry(),
            {"text": "\t\t\t       2015", "extracted_fields": {}},
        ])
        rows = _rows_after_board(gen)
        assert ("Sample Medicine", "", "1998 (recertified 2005, 2015)") in rows
        assert ("Example Medicine", "", "1998 (recertified 2008)") in rows
        assert len(rows) == 2
        assert gen._section_failures == []

    def test_two_bare_years_both_join_in_source_order(self):
        kept, unattached = _attach_bare_years(
            [_recertified_entry(), {"text": "2015", "extracted_fields": {}},
             {"text": "2025", "extracted_fields": {}}], current_year=2026)
        assert unattached == []
        assert _format_certification_date_str(kept[0]["extracted_fields"]) == \
            "1998 (recertified 2005, 2015, 2025)"

    def test_the_entry_above_is_not_mutated(self):
        entry = _recertified_entry()
        kept, _ = _attach_bare_years([entry, {"text": "2015", "extracted_fields": {}}],
                                     current_year=2026)
        assert kept[0] is not entry
        assert LATER_RECERTIFICATIONS_FIELD not in entry["extracted_fields"]

    def test_a_year_not_after_the_last_recertification_still_warns(self):
        for year in ("2005", "2001"):
            entries = [_recertified_entry(), {"text": year, "extracted_fields": {}}]
            assert _attach_bare_years(entries, current_year=2026) == (entries[:1], [year])
        # A future recertification (an expiry) can never have a later year
        # that is not itself in the future, so this bound alone rejects it.
        entries = [_recertified_entry(recertification_date="2030"),
                   {"text": "2015", "extracted_fields": {}}]
        assert _attach_bare_years(entries, current_year=2026) == (entries[:1], ["2015"])

    def test_a_year_before_an_already_attached_one_still_warns(self):
        # 2010 is after the stated 2005 but before the 2015 already joined.
        kept, unattached = _attach_bare_years(
            [_recertified_entry(), {"text": "2015", "extracted_fields": {}},
             {"text": "2010", "extracted_fields": {}}], current_year=2026)
        assert unattached == ["2010"]
        assert kept[0]["extracted_fields"][LATER_RECERTIFICATIONS_FIELD] == ("2015",)

    def test_a_range_recertification_still_warns(self):
        # "1998 (recertified 2005-2010)" names a span, not a single latest year.
        for recertification_date in ("2005-2010", {"start_date": "2005", "end_date": "2010"}):
            entries = [_recertified_entry(recertification_date=recertification_date),
                       {"text": "2015", "extracted_fields": {}}]
            assert _attach_bare_years(entries, current_year=2026) == (entries[:1], ["2015"])

    def test_a_future_year_is_an_expiry_and_still_warns(self):
        entries = [_recertified_entry(), {"text": "2030", "extracted_fields": {}}]
        assert _attach_bare_years(entries, current_year=2026) == (entries[:1], ["2030"])
        # The current year itself is a recertification already taken.
        kept, unattached = _attach_bare_years(
            [_recertified_entry(), {"text": "2026", "extracted_fields": {}}], current_year=2026)
        assert unattached == []

    def test_a_recertification_that_reads_as_an_end_still_warns(self):
        # Both pass the year bounds (2005 < 2015 <= 2026); only the Dates
        # cell, which reads as a range rather than an event, rejects them.
        # The source line writes "1998-2005" itself: a range, not an event.
        stated_range = {"text": "Sample Medicine 1998-2005",
                        "extracted_fields": {"specialty": "Sample Medicine", "year_certified": "1998",
                                             "recertification_date": "2005"}}
        # A stated end date wins the cell: "1998-2010", no recertification named.
        stated_end = {"text": "Sample Medicine, October 1998\tRecertification 2005",
                      "extracted_fields": {"specialty": "Sample Medicine", "year_certified": "1998",
                                           "end_date": "2010", "recertification_date": "2005"}}
        for previous in (stated_range, stated_end):
            entries = [previous, {"text": "2015", "extracted_fields": {}}]
            assert _attach_bare_years(entries, current_year=2026) == (entries[:1], ["2015"])

    def test_no_single_year_recertification_still_warns(self):
        # Present, free text, or no certification year to be "recertified" from.
        no_start = {"text": "Sample Medicine Recertification 2005",
                    "extracted_fields": {"specialty": "Sample Medicine",
                                         "recertification_date": "2005"}}
        for previous in (_recertified_entry(recertification_date="Present"),
                         _recertified_entry(recertification_date="not required"),
                         no_start):
            entries = [previous, {"text": "2015", "extracted_fields": {}}]
            assert _attach_bare_years(entries, current_year=2026) == (entries[:1], ["2015"])

    def test_a_cell_naming_the_recertification_matches_the_join_pattern(self):
        assert _RECERTIFIED_CELL_RE.search("1998 (recertified 2005)")
        assert _RECERTIFIED_CELL_RE.search("1998 (recertified 2005, 2015)")
        assert not _RECERTIFIED_CELL_RE.search("1998-2005")
        assert not _RECERTIFIED_CELL_RE.search("1998 (recertification: not required)")

    def test_an_entry_sent_to_the_text_reparse_still_warns(self):
        # A fused entry (two boards) and one with no structured board, number
        # or specialty are both reparsed from text, which recovers its own
        # year and never reads an attached one: the year must stay a warning
        # rather than vanish.
        fused = {"text": "Pediatrics | 12345 | 1998",
                 "extracted_fields": {"certifying_board": "American Board of Pediatrics; Board of X",
                                      "year_certified": "1998", "recertification_date": "2005"}}
        unstructured = {"text": "Pediatrics\n12345\n1998",
                        "extracted_fields": {"year_certified": "1998",
                                             "recertification_date": "2005"}}
        for previous in (fused, unstructured):
            entries = [previous, {"text": "2015", "extracted_fields": {}}]
            assert _attach_bare_years(entries, current_year=2026) == (entries[:1], ["2015"])
            gen = _generator()
            gen._fill_board_certification(entries)
            assert _rows_after_board(gen) == [("Pediatrics", "12345", "1998")]
            assert [f["evidence"] for f in gen._section_failures] == [["year=2015"]]

    def test_the_pinned_year_also_pins_the_date_cell(self):
        # With 2030 pinned, a 2027 recertification is past, so the cell names
        # it as an event and 2029 joins it; the run's own clock is not read.
        entry = _recertified_entry(recertification_date="2027")
        assert _format_certification_date_str(entry["extracted_fields"], current_year=2030) == \
            "1998 (recertified 2027)"
        kept, unattached = _attach_bare_years(
            [entry, {"text": "2029", "extracted_fields": {}}], current_year=2030)
        assert unattached == []
        assert kept[0]["extracted_fields"][LATER_RECERTIFICATIONS_FIELD] == ("2029",)

    def test_a_year_above_an_undated_certification_is_not_attached(self):
        # Year-first layout (review round 2): the bare 2015 sits between a
        # dated, recertified entry and an undated one. It may be the undated
        # Cardiology entry's own year, so it is not read as a further
        # recertification of Internal Medicine: Cardiology stays dateless
        # and the year stays a skipped-row warning, as on base.
        internal_medicine = {
            "text": "Internal Medicine, 1998\tRecertification 2005",
            "extracted_fields": {"specialty": "Internal Medicine", "year_certified": "1998",
                                 "recertification_date": "2005"}}
        cardiology = {"text": "Cardiology", "extracted_fields": {"specialty": "Cardiology"}}
        entries = [internal_medicine, {"text": "2015", "extracted_fields": {}}, cardiology]
        assert _attach_bare_years(entries, current_year=2026) == (
            [internal_medicine, cardiology], ["2015"])
        gen = _generator()
        gen._fill_board_certification(entries, current_year=2026)
        rows = _rows_after_board(gen)
        assert ("Internal Medicine", "", "1998 (recertified 2005)") in rows
        assert ("Cardiology", "", "") in rows
        assert len(rows) == 2
        assert [f["evidence"] for f in gen._section_failures] == [["year=2015"]]

    def test_a_certificate_number_is_not_a_date_of_the_entry_below(self):
        # Review round 3: "Cardiology 4521" carries a certificate number and
        # no date. The number must not make it read as dated, or 2015 would
        # silently join Internal Medicine's recertifications.
        internal_medicine = {
            "text": "Internal Medicine, 1998\tRecertification 2005",
            "extracted_fields": {"specialty": "Internal Medicine", "year_certified": "1998",
                                 "recertification_date": "2005"}}
        for number in ("4521", "2011"):
            # 2011 is year-shaped; it is still the certificate number, not a date.
            cardiology = {"text": f"Cardiology {number}",
                          "extracted_fields": {"specialty": "Cardiology",
                                               "certificate_number": number}}
            entries = [internal_medicine, {"text": "2015", "extracted_fields": {}}, cardiology]
            assert _attach_bare_years(entries, current_year=2026) == (
                [internal_medicine, cardiology], ["2015"])
        # A 4-digit token that cannot be a year is no date either, even when
        # stage 4 did not extract it as the certificate number.
        cardiology = {"text": "Cardiology 4521", "extracted_fields": {"specialty": "Cardiology"}}
        entries = [internal_medicine, {"text": "2015", "extracted_fields": {}}, cardiology]
        assert _attach_bare_years(entries, current_year=2026) == (
            [internal_medicine, cardiology], ["2015"])
        # A year in the text that is not the certificate number, or a
        # structured date field, dates the entry.
        for cardiology in (
                {"text": "Cardiology 4521 2010",
                 "extracted_fields": {"specialty": "Cardiology", "certificate_number": "4521"}},
                {"text": "Cardiology 4521",
                 "extracted_fields": {"specialty": "Cardiology", "certificate_number": "4521",
                                      "year_certified": "2010"}}):
            kept, unattached = _attach_bare_years(
                [internal_medicine, {"text": "2015", "extracted_fields": {}}, cardiology],
                current_year=2026)
            assert unattached == []
            assert kept[0]["extracted_fields"][LATER_RECERTIFICATIONS_FIELD] == ("2015",)

    def test_a_run_of_bare_years_above_an_undated_certification_attaches_none(self):
        # Review round 3: two bare years between a recertified entry and an
        # undated one. Either may be Cardiology's date, so neither joins
        # Internal Medicine: both stay skipped-row warnings, as on base.
        internal_medicine = {
            "text": "Internal Medicine, 1998\tRecertification 2005",
            "extracted_fields": {"specialty": "Internal Medicine", "year_certified": "1998",
                                 "recertification_date": "2005"}}
        cardiology = {"text": "Cardiology", "extracted_fields": {"specialty": "Cardiology"}}
        entries = [internal_medicine, {"text": "2015", "extracted_fields": {}},
                   {"text": "2016", "extracted_fields": {}}, cardiology]
        assert _attach_bare_years(entries, current_year=2026) == (
            [internal_medicine, cardiology], ["2015", "2016"])
        gen = _generator()
        gen._fill_board_certification(entries, current_year=2026)
        rows = _rows_after_board(gen)
        assert ("Internal Medicine", "", "1998 (recertified 2005)") in rows
        assert ("Cardiology", "", "") in rows
        assert len(rows) == 2
        assert [f["evidence"] for f in gen._section_failures] == [["year=2015"], ["year=2016"]]

    def test_a_dated_entry_below_does_not_block_the_attach(self):
        # Only an undated certification below claims the year; a dated one
        # has its own, so the year still joins the recertification list.
        cardiology = {"text": "Cardiology 2010",
                      "extracted_fields": {"specialty": "Cardiology", "year_certified": "2010"}}
        kept, unattached = _attach_bare_years(
            [_recertified_entry(), {"text": "2015", "extracted_fields": {}}, cardiology],
            current_year=2026)
        assert unattached == []
        assert kept[0]["extracted_fields"][LATER_RECERTIFICATIONS_FIELD] == ("2015",)

    def test_the_fill_passes_one_pinned_year_to_the_attach_and_the_cell(self):
        # With 2030 pinned on the fill, the 2027 recertification is past (an
        # event) in the Dates cell and 2029 is not future in the attach; the
        # run's own clock is read by neither.
        gen = _generator()
        gen._fill_board_certification(
            [_recertified_entry(recertification_date="2027"),
             {"text": "2029", "extracted_fields": {}}], current_year=2030)
        assert _rows_after_board(gen) == [
            ("Sample Medicine", "", "1998 (recertified 2027, 2029)")]
        assert gen._section_failures == []
        # And the cell alone: with 2020 pinned, a 2023 recertification is
        # still ahead, so it reads as an expiry ("1998-2023"), not an event.
        gen = _generator()
        gen._fill_board_certification(
            [_recertified_entry(recertification_date="2023")], current_year=2020)
        assert _rows_after_board(gen) == [("Sample Medicine", "", "1998-2023")]

    def test_the_fill_defaults_to_the_run_clocks_year(self, monkeypatch):
        # With no current_year passed, the fill reads the clock once: a bare
        # year equal to the clock's year joins (not future), the next one
        # warns (future, an expiry). Pins the default against an off-by-one.
        class _Clock:
            @staticmethod
            def now():
                return datetime(2026, 6, 1)

        monkeypatch.setattr(
            "unified_pipeline.stage6.sections.board_certification.datetime", _Clock)
        gen = _generator()
        gen._fill_board_certification(
            [_recertified_entry(), {"text": "2026", "extracted_fields": {}}])
        assert _rows_after_board(gen) == [
            ("Sample Medicine", "", "1998 (recertified 2005, 2026)")]
        assert gen._section_failures == []
        gen = _generator()
        gen._fill_board_certification(
            [_recertified_entry(), {"text": "2027", "extracted_fields": {}}])
        assert _rows_after_board(gen) == [("Sample Medicine", "", "1998 (recertified 2005)")]
        assert [f["evidence"] for f in gen._section_failures] == [["year=2027"]]


def test_a_one_item_certificate_number_list_renders_as_its_number():
    # LLM extraction sometimes returns certificate_number as a list; one
    # number is one certification and renders as that number, not "['12345']".
    gen = _generator()
    gen._fill_board_certification([
        {"text": "American Board of Pediatrics 12345 1998",
         "extracted_fields": {"certifying_board": "American Board of Pediatrics",
                              "certificate_number": ["12345"], "year_certified": "1998"}}])
    assert _rows_after_board(gen) == [("American Board of Pediatrics", "12345", "1998")]


def test_534_each_board_row_is_its_entrys_row_receipt():
    """#534: Board Certification wrote its rows without telling the
    row-receipt ledger, so every certification read 'written 0' and lost
    although its row rendered (MIX11: LPPQAJ, MJQYFH, MOCDRL, LQNORX). Each
    row now records the entry it renders, every row of a reparsed fused
    entry included; the source's header row and a bare year folded into the
    row above write no row of their own and are set aside."""
    header = {"taxonomy_code": "F2", "element_idx_start": 20,
              "text": "Full Name of Board | Certificate # | Dates of Certification",
              "extracted_fields": {"certifying_board": "Full Name of Board"}}
    structured = {"taxonomy_code": "F2", "element_idx_start": 21,
                  "text": "Sample Medicine",
                  "extracted_fields": {"specialty": "Sample Medicine"}}
    bare_year = {"taxonomy_code": "F2", "element_idx_start": 22, "text": "1998", "extracted_fields": {}}
    reparsed = {"taxonomy_code": "F2", "element_idx_start": 23,
                "text": "Example Surgery | 11111 | 2001\nExample Pediatrics | 22222 | 2004",
                "extracted_fields": {}}
    entries = [header, structured, bare_year, reparsed]
    gen = _generator()
    gen._row_receipts.begin_section("board_certification")
    gen._fill_board_certification(entries)
    gen._row_receipts.end_section()
    assert len(_rows_after_board(gen)) == 3
    receipt, = gen._row_receipts.receipts({"board_certification": entries})
    assert (receipt.given, receipt.written, receipt.elsewhere, receipt.lost) == (4, 2, 2, ())


def test_534_a_board_row_written_after_the_loop_is_not_the_last_entrys():
    """The board loop ends its receipt cursor: a row added after it is not
    credited to the last entry, so when that entry's own row is removed the
    entry is lost, not vouched for by a row that is not its own."""
    entry = {"taxonomy_code": "F2", "element_idx_start": 5, "text": "Sample Medicine 1998",
             "extracted_fields": {"certifying_board": "Sample Board", "year_certified": "1998"}}
    gen = _generator()
    gen._row_receipts.begin_section("board_certification")
    gen._fill_board_certification([entry])
    table = _board_table(gen)
    gen._add_board_cert_row(table, "Later Row", "", "")
    entry_row = table.rows[1]._tr
    entry_row.getparent().remove(entry_row)
    receipt, = gen._row_receipts.receipts({"board_certification": [entry]})
    assert [lost.element_idx_start for lost in receipt.lost] == [5]
