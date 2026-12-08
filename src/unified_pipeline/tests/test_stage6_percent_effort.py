"""J. PERCENT EFFORT AND INSTITUTIONAL RESPONSIBILITIES (#260).

`_fill_percent_effort` writes parsed source-table rows into the template's
five FIXED rows (Teaching, Clinical, Administrative, Research, Total),
matched by label, never adding or clearing rows. J has no taxonomy code of
its own on the live path, so its source table -- including its own
column-header row and its `Total | 100% |` row -- reaches stage 3b as
ordinary T-coded entries sharing the J hierarchy (confirmed against two real
S3 runs). A coarser "all cells are template labels" filter would drop
`Total | 100% |` (#260's own recorded trap), so the header row is recognized
by a POSITIVE signature instead (an unmapped activity cell plus row text
naming the columns), and everything else is matched by activity synonym.

Most tests here drive the real `generate()` path against the committed WCM
template, the same way test_stage6_passthrough_appendix_exclusion.py does
for E/G (#294) -- so the Appendix-exclusion wiring is under test, not just
the parser. The one exception is the "no J table" case, which needs a
template `generate()` can't produce (the committed template always has one),
so it drives `_fill_percent_effort` directly against a synthetic document,
the same way test_stage6_employment_status_routing.py's stub-generator tests
do for E.

Synthetic entries only, no PII. Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_percent_effort.py -p no:cacheprovider
"""

import json
import logging
import sys
from pathlib import Path

import docx
from docx import Document

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage4.schemas import STAGE4_RECORDS_KEY  # noqa: E402
from unified_pipeline.stage6.normalization import _clean_inline_tabs  # noqa: E402
from unified_pipeline.stage6.sections import passthrough  # noqa: E402
from unified_pipeline.stage6.sections.passthrough import (
    PassthroughSection,  # noqa: E402
)
from unified_pipeline.stage_6_word_template import (  # noqa: E402
    TEMPLATE_PATH,
    WCMTemplateGenerator,
)

_HIERARCHY = ["J. PERCENT EFFORT AND INSTITUTIONAL RESPONSIBILITIES"]
_APPENDIX_HEADER = "T. APPENDIX"

_OWNER_ENTRY = {
    "text": "Name: Jane Q. Public, MD", "taxonomy_code": "A",
    "extracted_fields": {}, "element_idx_start": 0,
}


def _j_entry(text: str, idx: int) -> dict:
    return {
        "text": text, "taxonomy_code": "T", "hierarchy": _HIERARCHY,
        "extracted_fields": {}, "element_idx_start": idx,
    }


def _training_j_entry(text: str, idx: int) -> dict:
    """A J-coded entry under an unrelated hierarchy -- the 9TUVGW shape
    (#260): over-segmentation produced two copies of the source effort
    table, one correctly hierarchied, one filed under 'TRAINING', both
    taxonomy_code 'J'; generate()'s per-code dedup kept the TRAINING copies.
    """
    return {
        "text": text, "taxonomy_code": "J", "hierarchy": ["TRAINING"],
        "extracted_fields": {}, "element_idx_start": idx,
    }


def _full_text(doc) -> str:
    parts = [p.text for p in doc.paragraphs]
    parts += [c.text for tb in doc.tables for row in tb.rows for c in row.cells]
    return "\n".join(parts)


def _appendix_text(doc) -> str:
    """Same exact-paragraph-match approach as
    test_stage6_passthrough_appendix_exclusion.py -- appendix entries are
    always paragraphs, never table cells, so this can't be fooled by the J
    table (which renders earlier in the document than the appendix)."""
    paragraphs = [p.text for p in doc.paragraphs]
    for i, text in enumerate(paragraphs):
        if text.strip() == _APPENDIX_HEADER:
            return "\n".join(paragraphs[i:])
    return ""


def _find_j_table(doc):
    for table in doc.tables:
        if not table.rows:
            continue
        header_cells = [c.text.upper() for c in table.rows[0].cells]
        if any("PERCENT EFFORT" in c for c in header_cells):
            return table
    return None


def _j_rows_by_label(doc) -> dict[str, list[str]]:
    table = _find_j_table(doc)
    assert table is not None, "J table not found in rendered document"
    return {row.cells[0].text.strip(): [c.text for c in row.cells] for row in table.rows}


def _render(tmp_path, entries) -> Document:
    gen = WCMTemplateGenerator(verbose=False)
    # Neutralize the LLM-driven appendix-reconsider pass, same as the E/G
    # and M1 appendix tests: deterministic, credential-free.
    gen._reconsider_appendix_entries = lambda: None
    data = {"document_uid": "TESTJE", "entries": entries}
    input_path = tmp_path / "in.json"
    output_path = tmp_path / "out.docx"
    input_path.write_text(json.dumps(data))
    gen.generate(str(input_path), str(output_path), research_summary_path=None)
    return Document(str(output_path))


def test_percent_cell_rows_render_by_label_and_synonym_not_duplicated(tmp_path):
    """Confirmed real-run shapes with a '%' cell, one per synonym class."""
    entries = [
        _OWNER_ENTRY,
        _j_entry("Teaching | 10% | Yes", 1),
        _j_entry("Clinical Care | 70% | Yes", 2),          # synonym -> Clinical
        _j_entry("Administration | 5% | No", 3),            # synonym -> Administrative
        _j_entry("Research | 15% | Yes", 4),
    ]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "10%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "70%", "Yes"]
    assert rows["Administrative"] == ["Administrative", "5%", "No"]
    assert rows["Research"] == ["Research", "15%", "Yes"]

    # The Appendix renders pipe-joined cells with " — ", not raw "|"
    # (`_clean_inline_tabs`), so compare against that rendered form -- the
    # raw text is never present either way and would be a vacuous check.
    appendix = _appendix_text(doc)
    for source_text in ("Teaching | 10% | Yes", "Clinical Care | 70% | Yes",
                        "Administration | 5% | No", "Research | 15% | Yes"):
        rendered = _clean_inline_tabs(source_text)
        assert rendered not in appendix, f"{rendered!r} duplicated into the Appendix"


def test_bare_integer_rows_render_with_percent_sign_appended(tmp_path):
    """Confirmed real-run shapes with no '%' cell at all."""
    entries = [
        _OWNER_ENTRY,
        _j_entry("Teaching | 5 | Yes", 1),
        _j_entry("Clinical | 40 | Yes", 2),
        _j_entry("Administrative | 15 | Yes", 3),
        _j_entry("Research | 40 | No", 4),
    ]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "5%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "40%", "Yes"]
    assert rows["Administrative"] == ["Administrative", "15%", "Yes"]
    assert rows["Research"] == ["Research", "40%", "No"]

    appendix = _appendix_text(doc)
    for source_text in ("Teaching | 5 | Yes", "Clinical | 40 | Yes",
                        "Administrative | 15 | Yes", "Research | 40 | No"):
        assert _clean_inline_tabs(source_text) not in appendix


def test_decimal_percent_rows_render_as_written(tmp_path):
    """#2208: a percent with one or two decimals, with or without '%', fills
    its row as the CV writes it (never rounded) and leaves the Appendix."""
    entries = [
        _OWNER_ENTRY,
        _j_entry("Teaching | 2.5% | Yes", 1),
        _j_entry("Clinical | 61.25 | No", 2),
        _j_entry("Administrative | 0.5 % | No", 3),
        _j_entry("Research | 35.75 | Yes", 4),
    ]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "2.5%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "61.25%", "No"]
    assert rows["Administrative"] == ["Administrative", "0.5%", "No"]
    assert rows["Research"] == ["Research", "35.75%", "Yes"]

    appendix = _appendix_text(doc)
    for source_text in ("Teaching | 2.5% | Yes", "Clinical | 61.25 | No",
                        "Administrative | 0.5 % | No", "Research | 35.75 | Yes"):
        assert _clean_inline_tabs(source_text) not in appendix


def test_piped_table_with_bare_decimal_percents_fills_and_is_consumed(tmp_path):
    """#2208's shape: a whole piped table under one entry, its own header row
    first, bare decimal percents, and two blank form rows (activity only).
    The decimal rows fill, the blank rows stay blank, and the entry is
    consumed: a blank row has nothing the template doesn't already print."""
    text = ("Area | Percent Effort (%) | Involves learners? (Yes/No)\n"
            "Teaching | 22.5 |\nClinical | 77.5 |\nAdministrative |  |\n"
            "Research |  |\nTotal | 100% |")
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_entry(text, 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "22.5%", ""]
    assert rows["Clinical"] == ["Clinical", "77.5%", ""]
    assert rows["Administrative"] == ["Administrative", "", ""]
    assert rows["Research"] == ["Research", "", ""]
    appendix = _appendix_text(doc)
    assert "22.5" not in appendix and "Teaching" not in appendix


def test_blank_row_beside_an_unplaced_row_stays_appendix_bound(tmp_path):
    """A blank form row never blocks consumption, but it does not lift the
    rule for any other row: beside a row that can't be placed, the entry
    stays in the Appendix whole, and its placeable row is still written."""
    text = "Teaching | 22.5 |\nResearch |  |\nOther duties | 5% | No"
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_entry(text, 1)])

    assert _clean_inline_tabs(text) in _appendix_text(doc)
    assert _j_rows_by_label(doc)["Teaching"] == ["Teaching", "22.5%", ""]


def test_blank_row_is_a_template_activity_with_every_other_cell_empty():
    """Only a mapped activity with empty cells is blank; a number, a Yes/No,
    an unknown activity or a line with no cell separator is not."""
    blank = passthrough._is_blank_percent_effort_row
    assert blank("Research |  |") and blank("Clinical Care | |  |") and blank("TEACHING |  | ")
    for not_blank in ("Research | 0 |", "Research |  | Yes", "Other duties |  |", "Research", "|  |"):
        assert not blank(not_blank), not_blank


def test_decimal_percent_over_100_not_written_stays_appendix_bound(tmp_path):
    """The 0-100 range applies to a decimal too: 100.5 is refused, its row
    left blank and its entry left in the Appendix."""
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_entry("Teaching | 100.5% | Yes", 1)])

    assert _clean_inline_tabs("Teaching | 100.5% | Yes") in _appendix_text(doc)
    assert _j_rows_by_label(doc)["Teaching"] == ["Teaching", "", ""]


def test_percent_cell_number_shapes_parsed_or_refused():
    """Which percent cells parse, and the text each writes: a whole number
    prints without leading zeros (as before #2208), a fraction as written;
    a value over 100, more than two decimals, or not a plain number is
    refused."""
    def percent(cell: str) -> str | None:
        return passthrough._parse_percent_effort_row(f"Teaching | {cell} | Yes").percent

    assert percent("007%") == "7%"
    assert percent("05.50%") == "5.50%"
    assert percent("100.0") == "100.0%"
    assert percent("0.25%") == "0.25%"
    assert percent("1.5") == "1.5%"
    for refused in ("100.01", "101%", "12.345", "12.", ".5", "1.2.3", "12,5%", "twelve"):
        assert percent(refused) is None, refused


def test_bare_fte_fraction_is_not_read_as_a_percent(tmp_path):
    """#2208: a bare decimal of 1 or less is how a full-time-equivalent
    fraction is written (0.6 FTE is 60%). Read as a percent it would print
    "0.6%", so it is refused and its entry stays in the Appendix; the same
    number with a '%' sign is a percent."""
    def percent(cell: str) -> str | None:
        return passthrough._parse_percent_effort_row(f"Research | {cell} | No").percent

    for fraction in ("0.6", "0.05", "1.0", "1.00", "0.0"):
        assert percent(fraction) is None, fraction
    assert percent("0.6%") == "0.6%"
    assert (percent("0"), percent("1")) == ("0%", "1%")  # a whole number reads as before

    doc = _render(tmp_path, [_OWNER_ENTRY, _j_entry("Research | 0.6 | No", 1)])
    assert _clean_inline_tabs("Research | 0.6 | No") in _appendix_text(doc)
    assert _j_rows_by_label(doc)["Research"] == ["Research", "", ""]


def test_total_row_survives_and_is_not_duplicated(tmp_path):
    """#260's own recorded trap: a coarser filter ate this exact row."""
    entries = [_OWNER_ENTRY, _j_entry("Total | 100% |", 1)]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Total"][:2] == ["Total", "100%"]
    assert _clean_inline_tabs("Total | 100% |") not in _appendix_text(doc)


def test_source_column_header_row_consumed_not_written_not_duplicated(tmp_path):
    """Both real-run header wordings: consumed (excluded from the Appendix)
    but nothing is written for them -- they are not CV content."""
    header_a = ("Weill Cornell Activity (Current or Anticipated) | "
                "Percent Effort (%) | Does the activity involve Weill Cornell "
                "students/researchers? (Yes/No)")
    header_b = ("Current percent effort | Percent effort % | Does the "
                "activity involve WMC students/researchers? (Yes/No)")
    entries = [_OWNER_ENTRY, _j_entry(header_a, 1), _j_entry(header_b, 2)]
    doc = _render(tmp_path, entries)

    appendix = _appendix_text(doc)
    assert _clean_inline_tabs(header_a) not in appendix, "header row duplicated into the Appendix"
    assert _clean_inline_tabs(header_b) not in appendix, "header row duplicated into the Appendix"

    # Nothing was written FOR the header rows: the table's own header cells
    # are exactly the template's original text, never overwritten.
    table = _find_j_table(doc)
    assert [c.text for c in table.rows[0].cells] == [
        "Weill Cornell Activity (Current or Anticipated)",
        "Percent Effort (%)",
        "Does the activity involve Weill Cornell students/research trainees? (Yes/No)",
    ]


def test_unknown_activity_row_not_written_stays_appendix_bound(tmp_path):
    entries = [_OWNER_ENTRY, _j_entry("Volunteer Work | 25% | No", 1)]
    doc = _render(tmp_path, entries)

    assert _clean_inline_tabs("Volunteer Work | 25% | No") in _appendix_text(doc)
    table = _find_j_table(doc)
    # No row was touched: every non-Total percent cell is still blank.
    for row in table.rows[1:]:
        if row.cells[0].text.strip() != "Total":
            assert row.cells[1].text == ""


def test_j_coded_rows_under_foreign_hierarchy_render_and_leave_appendix(tmp_path):
    """9TUVGW (#260): dedup can leave only the mis-hierarchied 'TRAINING'
    copies of an over-segmented source table. taxonomy_code == 'J' alone
    must be enough to reach the writer."""
    entries = [
        _OWNER_ENTRY,
        _training_j_entry("Teaching | 5 | Yes", 1),
        _training_j_entry("Clinical | 40 | Yes", 2),
        _training_j_entry("Administrative | 15 | Yes", 3),
        _training_j_entry("Research | 40 | No", 4),
        _training_j_entry("Total | 100% |", 5),
    ]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "5%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "40%", "Yes"]
    assert rows["Administrative"] == ["Administrative", "15%", "Yes"]
    assert rows["Research"] == ["Research", "40%", "No"]
    assert rows["Total"][:2] == ["Total", "100%"]

    appendix = _appendix_text(doc)
    assert 'From "TRAINING"' not in appendix, "TRAINING heading survived -- nothing was consumed"
    for source_text in ("Teaching | 5 | Yes", "Clinical | 40 | Yes",
                        "Administrative | 15 | Yes", "Research | 40 | No", "Total | 100% |"):
        assert _clean_inline_tabs(source_text) not in appendix


def test_j_coded_prose_without_pipes_not_written_stays_appendix_bound(tmp_path):
    """A J-coded prose paragraph that merely mentions "percent effort" is
    not a table row and must not be swallowed by the header-row signature."""
    prose = ("Percent effort is allocated across clinical, teaching and "
              "research responsibilities as described above.")
    entries = [_OWNER_ENTRY, _training_j_entry(prose, 1)]
    doc = _render(tmp_path, entries)

    assert prose.count('|') == 0
    assert prose in _appendix_text(doc), "J-coded prose vanished instead of reaching the Appendix"
    table = _find_j_table(doc)
    for row in table.rows[1:]:
        if row.cells[0].text.strip() != "Total":
            assert row.cells[1].text == ""


def test_j_coded_header_row_under_foreign_hierarchy_consumed(tmp_path):
    header = ("Weill Cornell Activity (Current or Anticipated) | "
              "Percent Effort (%) | Does the activity involve Weill Cornell "
              "students/researchers? (Yes/No)")
    entries = [_OWNER_ENTRY, _training_j_entry(header, 1)]
    doc = _render(tmp_path, entries)

    assert _clean_inline_tabs(header) not in _appendix_text(doc)
    table = _find_j_table(doc)
    assert [c.text for c in table.rows[0].cells] == [
        "Weill Cornell Activity (Current or Anticipated)",
        "Percent Effort (%)",
        "Does the activity involve Weill Cornell students/research trainees? (Yes/No)",
    ]


def test_third_cell_non_yes_no_text_is_kept_verbatim(tmp_path):
    """Live corpus uid PNLRAA (#260): 'Teaching | 3 | X' was consumed and the
    'X' silently dropped -- column 3 stayed blank. The third cell's own
    trimmed text must survive when it isn't exactly yes/no."""
    entries = [_OWNER_ENTRY, _j_entry("Teaching | 3 | X", 1)]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "3%", "X"]
    assert _clean_inline_tabs("Teaching | 3 | X") not in _appendix_text(doc)


def test_second_row_for_written_activity_conflicts_stays_appendix_bound(tmp_path):
    """Two DIFFERENT candidates mapping to the same activity: the first
    write wins, and the second (a real conflict, not a duplicate copy) is
    left unwritten and reaches the Appendix instead of silently overwriting
    the first."""
    entries = [
        _OWNER_ENTRY,
        _j_entry("Teaching | 10% | Yes", 1),
        _j_entry("Teaching | 30% | No", 2),
    ]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "10%", "Yes"], "first write must win"
    assert _clean_inline_tabs("Teaching | 30% | No") in _appendix_text(doc), (
        "conflicting second row must stay Appendix-bound, not vanish or overwrite")


def test_second_row_for_written_activity_true_duplicate_both_consumed(tmp_path):
    """9TUVGW's own shape: the T-coded and J-coded copies of 'Total | 100% |'
    are identical in every parsed field -- both must be consumed and neither
    left behind in the Appendix."""
    entries = [
        _OWNER_ENTRY,
        _j_entry("Total | 100% |", 1),
        _j_entry("Total | 100% |", 2),
    ]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Total"][:2] == ["Total", "100%"]
    assert _clean_inline_tabs("Total | 100% |") not in _appendix_text(doc)


def test_prose_with_percent_and_yes_no_keywords_not_a_header_stays_appendix_bound(tmp_path):
    """'Other duties | 5% | Yes/No unclear' contains the header substring
    'YES/NO' and has 2 pipes, but carries a real percent cell -- a genuine
    header row never does. Must not be swallowed as a false header."""
    entries = [_OWNER_ENTRY, _j_entry("Other duties | 5% | Yes/No unclear", 1)]
    doc = _render(tmp_path, entries)

    assert _clean_inline_tabs("Other duties | 5% | Yes/No unclear") in _appendix_text(doc)
    table = _find_j_table(doc)
    for row in table.rows[1:]:
        if row.cells[0].text.strip() != "Total":
            assert row.cells[1].text == ""


def test_multiline_candidate_is_split_into_its_rows(tmp_path):
    """N1 / #2028: a multi-line candidate -- here a whole source table, header
    row included, under one entry -- is placed row by row, never parsed as
    one row with a corrupted third cell, and is consumed when every row is."""
    text = ("Current percent effort Percent effort | % | students | researchers\n"
            "Teaching | 10% | Yes\nClinical Care | 20% | No\n\nTotal | 100% |")
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_entry(text, 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "10%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "20%", "No"]
    assert "Teaching" not in _appendix_text(doc)


def test_whole_effort_table_from_the_reader_fills_and_is_consumed(tmp_path):
    """#2265: stage 1a now keeps an effort table's all-caps activity rows as
    one table_content block under its header, blank rows included, instead
    of promoting them to sub-headers. That block, as one J entry, fills
    every stated row and leaves nothing for the Appendix."""
    text = ("CURRENT % EFFORT | (%) | Does the activity involve trainees? (Yes/No)\n"
            "TEACHING |  |\nCLINICAL | 90% | no\nADMINISTRATIVE | 10% | no\nRESEARCH |  |\nTOTAL | 100% |")
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_entry(text, 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Clinical"] == ["Clinical", "90%", "No"]
    assert rows["Administrative"] == ["Administrative", "10%", "No"]
    assert rows["Total"] == ["Total", "100%", ""]
    assert rows["Teaching"] == ["Teaching", "", ""]
    assert "CLINICAL" not in _appendix_text(doc)


def test_multiline_candidate_with_an_unplaced_row_stays_appendix_bound(tmp_path):
    """N1: a row that can't be placed keeps the whole candidate Appendix-bound,
    so that row is never dropped; the rows that can be placed are still written."""
    text = "Teaching | 10% | Yes\nOther duties | 5% | No"
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_entry(text, 1)])

    assert _clean_inline_tabs(text) in _appendix_text(doc)
    assert _j_rows_by_label(doc)["Teaching"] == ["Teaching", "10%", "Yes"]


def test_extra_cell_candidate_not_written_stays_appendix_bound(tmp_path):
    """N2: F1's class one column over -- a non-empty 4th+ cell
    ("Teaching | 10% | Yes | extra") must not be silently dropped by
    writing only the first three cells."""
    text = "Teaching | 10% | Yes | extra"
    entries = [_OWNER_ENTRY, _j_entry(text, 1)]
    doc = _render(tmp_path, entries)

    assert _clean_inline_tabs(text) in _appendix_text(doc)
    table = _find_j_table(doc)
    for row in table.rows[1:]:
        if row.cells[0].text.strip() != "Total":
            assert row.cells[1].text == ""


def test_trailing_empty_fourth_cell_still_written_and_consumed(tmp_path):
    """The real PNLRAA shape: an EMPTY trailing 4th cell is not 'extra
    content' and must still render and be consumed normally."""
    text = "Teaching | 10% | Yes |"
    entries = [_OWNER_ENTRY, _j_entry(text, 1)]
    doc = _render(tmp_path, entries)
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "10%", "Yes"]
    assert _clean_inline_tabs(text) not in _appendix_text(doc)


def test_real_four_cell_header_row_consumed_regardless_of_cell_count(tmp_path):
    """13 older-template corpus CVs (uid 1FRABQ's stage-6 input, taxonomy_code
    J, table_row, no newline): the real source header row has FOUR cells.
    Commit 6's single-row guard ran before the header-row check and refused
    it, putting it back in the Appendix on all 13 CVs (corpus attribution:
    20 header-row removals -> 1). The header-row check must run regardless
    of cell count -- #260's acceptance says the column-header row must never
    appear as content."""
    text = "Current percent effort\t\t\t\t Percent effort | % | students | researchers"
    entries = [_OWNER_ENTRY, {
        "text": text, "taxonomy_code": "J", "hierarchy": _HIERARCHY,
        "extracted_fields": {}, "element_idx_start": 1,
    }]
    doc = _render(tmp_path, entries)

    assert _clean_inline_tabs(text) not in _appendix_text(doc), (
        "real 4-cell header row duplicated into the Appendix -- #260 regression")
    table = _find_j_table(doc)
    assert [c.text for c in table.rows[0].cells] == [
        "Weill Cornell Activity (Current or Anticipated)",
        "Percent Effort (%)",
        "Does the activity involve Weill Cornell students/research trainees? (Yes/No)",
    ]
    for row in table.rows[1:]:
        if row.cells[0].text.strip() != "Total":
            assert row.cells[1].text == ""


def _j_table_entry(text: str, records: list, idx: int) -> dict:
    """A whole source table under one J entry, as stage 4 leaves it: the
    text stage 2 joined, and the records stage 4 split it into (#2192)."""
    return {
        "text": text, "taxonomy_code": "J", "hierarchy": _HIERARCHY,
        "extracted_fields": {**records[-1], STAGE4_RECORDS_KEY: records},
        "element_idx_start": idx,
    }


def _j_record(activity: str, percent, trainees) -> dict:
    return {"activity": activity, "percent_effort": percent, "involves_trainees": trainees}


def test_records_key_spelling_matches_stage4():
    """`passthrough` spells stage 4's records key out (no stage4 import under
    stage6/); the two spellings must not drift."""
    assert passthrough._STAGE4_RECORDS_KEY == STAGE4_RECORDS_KEY


def test_pipe_free_tab_joined_table_fills_from_its_stage4_records(tmp_path):
    """#2192 shape 1: rows tab-joined, cells space-joined, no pipe anywhere --
    no row the text parser reads. The stage-4 records (integer percents,
    boolean trainees) fill every row, and the entry leaves the Appendix."""
    text = ("AREA SHARE LEARNERS? (Yes/No)\tTEACHING 15 Yes\tCLINICAL 60 No"
            "\tADMINISTRATIVE 5 No\tRESEARCH 20 Yes\tTOTAL 100%")
    records = [_j_record("TEACHING", 15, True), _j_record("CLINICAL", 60, False),
               _j_record("ADMINISTRATIVE", 5, False), _j_record("RESEARCH", 20, True),
               _j_record("TOTAL", 100, None)]
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_table_entry(text, records, 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "15%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "60%", "No"]
    assert rows["Administrative"] == ["Administrative", "5%", "No"]
    assert rows["Research"] == ["Research", "20%", "Yes"]
    assert rows["Total"] == ["Total", "100%", ""]
    assert "CLINICAL 60 No" not in _appendix_text(doc)


def test_pipe_free_table_led_by_its_header_row_fills_from_its_stage4_records(tmp_path):
    """#2192 shape 2: the text opens with the table's own column-header row
    (split across a tab) and its percents are strings, "0" among them."""
    text = ("Area (now or Share (%) Has\tplanned) learners? (Yes/No)"
            "\tTeaching 30% Yes\tClinical 0 No\tAdministrative 0 No\tResearch 70% Yes\tTotal 100%")
    records = [_j_record("Teaching", "30%", "Yes"), _j_record("Clinical", "0", "No"),
               _j_record("Administrative", "0", "No"), _j_record("Research", "70%", "Yes"),
               _j_record("Total", "100%", None)]
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_table_entry(text, records, 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "30%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "0%", "No"]
    assert rows["Administrative"] == ["Administrative", "0%", "No"]
    assert rows["Research"] == ["Research", "70%", "Yes"]
    assert "Research 70% Yes" not in _appendix_text(doc)


def test_pipe_free_table_with_decimal_record_percents_fills_as_written(tmp_path):
    """#2208 on the records path: a decimal percent, a float or a string
    with '%', fills its row as written and the entry leaves the Appendix."""
    text = "AREA SHARE LEARNERS?\tTEACHING 17.5 Yes\tRESEARCH 82.5% No\tTOTAL 100%"
    records = [_j_record("TEACHING", 17.5, True), _j_record("RESEARCH", "82.5%", False),
               _j_record("TOTAL", 100, None)]
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_table_entry(text, records, 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "17.5%", "Yes"]
    assert rows["Research"] == ["Research", "82.5%", "No"]
    assert "TOTAL 100%" not in _appendix_text(doc)


def test_pipe_free_table_with_blank_records_fills_the_rest_and_is_consumed(tmp_path):
    """#2208: a record with no percent and no Yes/No (a blank form row) is
    skipped, not refused, so the entry is consumed once its other records
    are placed. A record with no percent but a Yes/No is not blank: it is
    not placed, and its entry stays in the Appendix whole."""
    text = "AREA SHARE TEACHING CLINICAL\tTOTAL 100%"
    records = [_j_record("TEACHING", None, None), _j_record("CLINICAL", None, None),
               _j_record("TOTAL", 100, None)]
    kept_text = "AREA SHARE RESEARCH\tRESEARCH Yes"
    kept = [_j_record("RESEARCH", None, True)]
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_table_entry(text, records, 1),
                             _j_table_entry(kept_text, kept, 2)])
    rows = _j_rows_by_label(doc)
    appendix = _appendix_text(doc)

    assert "TOTAL 100%" not in appendix
    assert rows["Teaching"] == ["Teaching", "", ""]
    assert rows["Clinical"] == ["Clinical", "", ""]
    assert rows["Total"] == ["Total", "100%", ""]
    assert "RESEARCH Yes" in appendix
    assert rows["Research"] == ["Research", "", ""]


def test_piped_text_is_read_from_its_text_not_its_records(tmp_path):
    """A text the parser reads keeps being read from its text: records that
    disagree with it are not consulted (entries that render today are
    unchanged)."""
    text = "Teaching | 10% | Yes\nResearch | 85% | No"
    records = [_j_record("Teaching", "40%", "No"), _j_record("Research", "60%", "Yes")]
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_table_entry(text, records, 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "10%", "Yes"]
    assert rows["Research"] == ["Research", "85%", "No"]


def test_records_that_are_not_all_records_fall_back_to_the_text():
    """A records list holding a non-dict is not read; the pipe-free text's
    one line is, which the writer never places."""
    entry = _j_table_entry("Teaching 10 Yes", [_j_record("Teaching", 10, True)], 1)
    entry["extracted_fields"][STAGE4_RECORDS_KEY] = [_j_record("Teaching", 10, True), "Teaching 10 Yes"]

    assert passthrough._percent_effort_rows(entry) == ["Teaching 10 Yes"]


def test_pipe_free_text_without_a_records_list_falls_back_to_the_text():
    """No records list (absent, or not a list) reads the text's own lines,
    as before #2192, rather than failing the whole section."""
    absent = {"text": "Teaching 10 Yes", "extracted_fields": {}}
    not_a_list = {"text": "Teaching 10 Yes",
                  "extracted_fields": {STAGE4_RECORDS_KEY: _j_record("Teaching", 10, True)}}

    assert passthrough._percent_effort_rows(absent) == ["Teaching 10 Yes"]
    assert passthrough._percent_effort_rows(not_a_list) == ["Teaching 10 Yes"]


def test_pipe_free_text_without_extracted_fields_falls_back_to_the_text():
    """`extracted_fields` missing or None reads the text's own lines. Stage 6
    normalises the field before the J fill, so only a direct caller meets
    either shape; it gets the text path, not an AttributeError."""
    no_key = {"text": "Teaching 10 Yes"}
    none = {"text": "Teaching 10 Yes", "extracted_fields": None}

    assert passthrough._percent_effort_rows(no_key) == ["Teaching 10 Yes"]
    assert passthrough._percent_effort_rows(none) == ["Teaching 10 Yes"]


# #2218: one piped table flattened into one line -- rows tab-joined, each
# data row after a bare copy of its label, led by a header row whose
# '100%' total cell parses as a percent.
_TAB_JOINED_PIPED_TABLE = (
    "SHARE NOW | Pct share | Has learners? (Yes/No)\tTEACHING\tTEACHING | 35 | Yes"
    "\tCLINICAL\tCLINICAL | 45 | No\tADMINISTRATIVE\tADMINISTRATIVE | 10 | No"
    "\tRESEARCH\tRESEARCH | 10 | Yes\tTOTAL\tTOTAL | 100% |")
_TAB_JOINED_PIPED_RECORDS = [
    _j_record("TEACHING", 35, True), _j_record("CLINICAL", 45, False),
    _j_record("ADMINISTRATIVE", 10, False), _j_record("RESEARCH", 10, True),
    _j_record("TOTAL", 100, None)]


def test_tab_joined_piped_table_fills_from_its_own_text(tmp_path):
    """#2218: the piped one-line table maps to no activity and is not the
    header row (its '100%' cell), so read whole it writes nothing. Its tab
    segments are its rows: every row fills with the text's own values and
    the entry leaves the Appendix."""
    entry = _j_table_entry(_TAB_JOINED_PIPED_TABLE, _TAB_JOINED_PIPED_RECORDS, 1)
    doc = _render(tmp_path, [_OWNER_ENTRY, entry])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "35%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "45%", "No"]
    assert rows["Administrative"] == ["Administrative", "10%", "No"]
    assert rows["Research"] == ["Research", "10%", "Yes"]
    assert rows["Total"] == ["Total", "100%", ""]
    assert "SHARE NOW" not in _appendix_text(doc)


def test_tab_joined_piped_table_ignores_records_that_disagree_with_its_text(tmp_path):
    """The rows come from the text, never the records: records that leave a
    text row out, or hold another percent or Yes/No, change nothing that is
    written -- the CV's values as written fill the table."""
    records = [_j_record("TEACHING", 53, False), _j_record("CLINICAL", 45, False)]
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_table_entry(_TAB_JOINED_PIPED_TABLE, records, 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "35%", "Yes"]
    assert rows["Research"] == ["Research", "10%", "Yes"]
    assert "SHARE NOW" not in _appendix_text(doc)


def test_tab_joined_piped_table_refuses_out_of_range_and_non_number_rows(tmp_path):
    """Each tab segment meets every guard a source row meets: a percent over
    100, a word, an FTE fraction or a negative is not written, and the
    entry stays in the Appendix whole."""
    text = (_TAB_JOINED_PIPED_TABLE.replace("TEACHING | 35", "TEACHING | 150")
            .replace("CLINICAL | 45", "CLINICAL | half")
            .replace("ADMINISTRATIVE | 10", "ADMINISTRATIVE | 0.6")
            .replace("RESEARCH | 10", "RESEARCH | -5"))
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_table_entry(text, _TAB_JOINED_PIPED_RECORDS, 1)])
    rows = _j_rows_by_label(doc)

    for label in ("Teaching", "Clinical", "Administrative", "Research"):
        assert rows[label] == [label, "", ""], label
    assert "SHARE NOW" in _appendix_text(doc)


def test_tab_joined_line_without_its_header_first_writes_nothing(tmp_path):
    """The shape is led by the column-header row. A tab-joined line whose
    first row is an unmapped data row keeps origin/dev's text path, which
    reads the line as one unread row: nothing written, the entry stays in
    the Appendix whole, its unmapped row included."""
    text = "Other duties | 5% | No\tTEACHING | 30 | Yes"
    doc = _render(tmp_path, [_OWNER_ENTRY, _j_table_entry(text, [_j_record("TEACHING", 30, True)], 1)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "", ""]
    assert "Other duties" in _appendix_text(doc)


def test_second_tab_joined_table_with_blank_yes_no_is_a_duplicate(tmp_path):
    """#2218: a second copy of the table (an anticipated-effort table, say)
    with the same percents and every Yes/No cell blank holds nothing the
    written rows lack: it is consumed with no second write."""
    blank_yes_no = [_j_record(r["activity"], r["percent_effort"], None) for r in _TAB_JOINED_PIPED_RECORDS]
    second_text = (_TAB_JOINED_PIPED_TABLE.replace("SHARE NOW", "SHARE PLANNED")
                   .replace(" | Yes", " |").replace(" | No", " |"))
    doc = _render(tmp_path, [_OWNER_ENTRY,
                             _j_table_entry(_TAB_JOINED_PIPED_TABLE, _TAB_JOINED_PIPED_RECORDS, 1),
                             _j_table_entry(second_text, blank_yes_no, 2)])
    rows = _j_rows_by_label(doc)

    assert rows["Teaching"] == ["Teaching", "35%", "Yes"]
    assert rows["Clinical"] == ["Clinical", "45%", "No"]
    assert "SHARE NOW" not in _appendix_text(doc)
    assert "SHARE PLANNED" not in _appendix_text(doc)


def test_blank_yes_no_copy_is_a_duplicate_but_a_new_yes_no_still_conflicts():
    """A row with the written percent and a blank Yes/No is a duplicate,
    consumed with no second write. A row adding a Yes/No the written row
    lacks, or with another percent, is still a conflict: not written, not
    consumed. Driven on the J fill directly, so stage 6's own dedup cannot
    drop a copy first."""
    generator = _StubGenerator(Document(str(TEMPLATE_PATH)))
    entries = [_j_entry("Teaching | 10% | Yes", 1), _j_entry("Teaching | 10% |", 2),
               _j_entry("Research | 30% |", 3), _j_entry("Research | 30% | No", 4),
               _j_entry("Clinical | 40% | No", 5), _j_entry("Clinical | 45% |", 6)]
    consumed = generator._fill_percent_effort(entries)
    rows = _j_rows_by_label(generator.doc)

    assert [entry["element_idx_start"] for entry in consumed] == [1, 2, 3, 5]
    assert rows["Teaching"] == ["Teaching", "10%", "Yes"]
    assert rows["Research"] == ["Research", "30%", ""]
    assert rows["Clinical"] == ["Clinical", "40%", "No"]


def test_piped_text_near_the_tab_joined_shape_is_read_from_its_text_lines():
    """Only the one shape is split on its tabs. Each near miss keeps
    origin/dev's text lines: no tab; a line that maps to an activity; the
    header row itself; two lines; an empty first cell; a tab segment of
    other text; an empty tab segment; no header row first; the header row
    after a data row; a header row read whole (no percent anywhere); a
    first row that names Yes/No but maps to an activity."""
    records = [_j_record("Teaching", 40, False)]
    near_misses = [
        "SHARE NOW | Pct share | Has learners? (Yes/No) TEACHING | 35 | Yes TOTAL | 100% |",
        "TEACHING | 35 | Yes\tCLINICAL | 45 | No",
        "Share now | Percent effort % | Has learners? (Yes/No)\tplanned",
        "SHARE NOW | Pct share | Has learners? (Yes/No)\tTOTAL | 100% |\nOther duties | 5% | No",
        "| Pct share | Has learners? (Yes/No)\tTEACHING | 35 | Yes\tTOTAL | 100% |",
        "SHARE NOW | Pct share | Has learners? (Yes/No)\tsee note\tTEACHING | 35 | Yes\tTOTAL | 100% |",
        "SHARE NOW | Pct share | Has learners? (Yes/No)\t\tTEACHING | 35 | Yes\tTOTAL | 100% |",
        "Other duties | 5% | No\tTEACHING | 30 | Yes",
        "Other duties | 5% | No\tSHARE NOW | Pct share | Has learners? (Yes/No)\tTEACHING | 30 | Yes",
        "SHARE NOW | Pct share | Has learners? (Yes/No)\tTEACHING | some | Yes",
        "TEACHING | | Has learners? (Yes/No)\tTEACHING | 35 | Yes\tTOTAL | 100% |",
    ]
    for text in near_misses:
        entry = _j_table_entry(text, records, 1)
        assert passthrough._tab_joined_table_rows(passthrough._percent_effort_lines(text)) is None, text
        assert passthrough._percent_effort_rows(entry) == passthrough._percent_effort_lines(text), text
    # Bare labels only, no piped row: not the shape (a pipe-free text keeps #2192's records path).
    assert passthrough._tab_joined_table_rows(["TEACHING\tCLINICAL"]) is None


def test_pipe_free_text_without_a_tab_is_still_read_from_its_records():
    """#2192's records path is unchanged for a pipe-free text: a tab is
    required only of the piped shape #2218 adds."""
    entry = _j_table_entry("Teaching 40 No", [_j_record("Teaching", 40, False)], 1)

    assert passthrough._percent_effort_rows(entry) == ["Teaching | 40 | No"]


class _StubGenerator(PassthroughSection):
    """Just enough of WCMTemplateGenerator to drive `_fill_percent_effort`
    directly, for the one case `generate()` can't produce: no J table at
    all (the committed template always has one)."""

    def __init__(self, doc):
        self.doc = doc
        self.verbose = False
        self.stats = {"entries_inserted": 0, "tables_populated": 0}

    def _find_paragraph_with_text(self, search_text):
        for i, para in enumerate(self.doc.paragraphs):
            if search_text.lower() in para.text.lower():
                return i
        return None

    def _find_header_paragraph(self, search_text):
        search = search_text.lower()
        for i, para in enumerate(self.doc.paragraphs):
            text = para.text.strip()
            if len(text) < 3 or search not in text.lower():
                continue
            if text.isupper() or (para.runs and para.runs[0].bold):
                return i
        return None

    def _find_table_after_paragraph(self, para_idx):
        from docx.table import Table
        target_elem = self.doc.paragraphs[para_idx]._element
        body_elements = list(self.doc.element.body)
        para_body_idx = body_elements.index(target_elem)
        for i in range(para_body_idx + 1, len(body_elements)):
            if body_elements[i].tag.endswith("tbl"):
                return Table(body_elements[i], self.doc)
        return None


def test_no_j_table_logs_and_skips_without_raising(caplog):
    doc = docx.Document()
    doc.add_paragraph("J. PERCENT EFFORT AND INSTITUTIONAL RESPONSIBILITIES")
    doc.add_paragraph("No table follows this header at all.")
    generator = _StubGenerator(doc)

    with caplog.at_level(logging.WARNING):
        consumed = generator._fill_percent_effort([_j_entry("Teaching | 10% | Yes", 1)])

    assert consumed == []
    assert generator.stats["entries_inserted"] == 0
