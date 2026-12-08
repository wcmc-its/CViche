"""Behaviour tests for the docx_structure_extractor reader (issue #704 round 2).

Covers the full reader surface *not* already exercised by
test_docx_structure_extractor_tracked_changes.py: get_paragraph_text (plain
multi-run join; a text box's mc:Choice/mc:Fallback copies read once, #1236;
w:noBreakHyphen read as '-', w:softHyphen as ''), get_cell_text (multi-paragraph join), extract_paragraph_metadata
(style/outline, bold-representative, italic/underline/size, alignment, indent,
list numbering), _is_date_column, split_merged_cells_in_row (no-split /
double-newline / aligned-line / date-column-padding branches),
extract_table_metadata (gridSpan/merged-cell repeat behaviour), get_table_first_cell_text,
looks_like_section_header (confidence tiers), flatten_table_to_text (skip_first_row),
extract_unified_elements (document-order interleaving, unified_idx contiguity,
table_header/table_content/table element types), extract_docx_structure
(top-level shape), normalize_style_name, create_simplified_layout_json
(skip_empty on/off), and the body-level content-control unwrap both read
through (`unwrap_body_content_controls` / `open_source_docx`, #1656).

Pure python-docx, no network: this module never calls an LLM, so there is
nothing to stub. All fixture .docx files are built in memory with
Document()/add_paragraph/add_table and saved to tmp_path only where a real
path is required (extract_unified_elements / extract_docx_structure take a
path, not a Document).

Untestable: the
`if __name__ == '__main__'` guard -- no network/corpus fixture is available
and covering it would only re-test print()/json.dump plumbing already
exercised indirectly through extract_docx_structure/create_simplified_layout_json.

    python3 -m pytest src/unified_pipeline/tests/test_docx_structure_extractor_behaviour.py -p no:cacheprovider
"""

import json
import logging
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from docx import Document  # noqa: E402
from docx.enum.style import WD_STYLE_TYPE  # noqa: E402
from docx.enum.text import WD_ALIGN_PARAGRAPH  # noqa: E402
from docx.oxml import parse_xml  # noqa: E402
from docx.oxml.ns import nsdecls, qn  # noqa: E402
from docx.shared import Inches, Pt  # noqa: E402
from docx.text.paragraph import Paragraph  # noqa: E402

from unified_pipeline.core.docx_structure_extractor import (  # noqa: E402
    BOLD_SPANS_KEY,
    TAB_OFFSETS_KEY,
    _fold_orphan_date_tail,
    _is_date_column,
    _is_date_only_text,
    _EFFORT_ACTIVITY_LABEL_RE,
    _is_percent_effort_table,
    _pad_lines_to_slots,
    create_simplified_layout_json,
    extract_docx_structure,
    extract_paragraph_metadata,
    extract_table_metadata,
    extract_unified_elements,
    flatten_table_to_text,
    get_cell_text,
    get_paragraph_text,
    get_table_first_cell_text,
    is_blank_value_field_row,
    looks_like_section_header,
    normalize_style_name,
    open_source_docx,
    score_section_header,
    split_merged_cells_in_row,
    unwrap_body_content_controls,
)

_EXTRACTOR_LOGGER = "unified_pipeline.core.docx_structure_extractor"

# --------------------------------------------------------------------------
# get_paragraph_text / get_cell_text
# --------------------------------------------------------------------------


def test_get_paragraph_text_joins_plain_multi_run():
    doc = Document()
    para = doc.add_paragraph()
    para.add_run("Hello ")
    para.add_run("World")
    para.add_run("!")

    assert get_paragraph_text(para) == "Hello World!"


def test_get_paragraph_text_tab_and_break_together():
    # Covers the w:tab and w:br/w:cr branches in the same walk as a plain
    # run, distinct from the sibling file's tab_char-parameterized test.
    doc = Document()
    para = doc.add_paragraph()
    para.add_run("a")
    para.add_run().add_tab()
    run = para.add_run("b")
    run.add_break()  # <w:br/>
    para.add_run("c")

    assert get_paragraph_text(para) == "a b\nc"


def _add_hyphenated_word(para, head, hyphen_tag, tail):
    """`head`, then a run holding only a `<w:noBreakHyphen/>` or
    `<w:softHyphen/>` element, then `tail` -- the shape Word writes for a
    non-breaking or optional hyphen: no '-' character in any w:t."""
    para.add_run(head)
    para.add_run()._r.append(parse_xml(f'<w:{hyphen_tag} {nsdecls("w")}/>'))
    para.add_run(tail)


def test_get_paragraph_text_reads_a_non_breaking_hyphen_as_a_hyphen():
    doc = Document()
    para = doc.add_paragraph()
    _add_hyphenated_word(para, "PEER", "noBreakHyphen", "REVIEWED")

    assert get_paragraph_text(para) == "PEER-REVIEWED"


def test_get_paragraph_text_reads_a_soft_hyphen_as_nothing():
    doc = Document()
    para = doc.add_paragraph()
    _add_hyphenated_word(para, "Inter", "softHyphen", "disciplinary")

    assert get_paragraph_text(para) == "Interdisciplinary"


def test_extract_unified_elements_keeps_a_non_breaking_hyphen_in_paragraphs_and_cells(tmp_path):
    # The wire: the stage 1a element stream, for a body paragraph and a
    # two-column table cell (read through get_cell_text).
    doc = Document()
    _add_hyphenated_word(doc.add_paragraph(), "Synthetic Testname", "noBreakHyphen", "Example, MD")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "2021"
    table.cell(0, 1).text = "Another Award"
    table.cell(1, 0).text = "2022"
    _add_hyphenated_word(table.cell(1, 1).paragraphs[0], "President", "noBreakHyphen", "Elect")
    path = tmp_path / "no_break_hyphen.docx"
    doc.save(str(path))

    elements = extract_unified_elements(str(path))["elements"]

    assert [e["text"] for e in elements] == [
        "Synthetic Testname-Example, MD",
        "2021 | Another Award\n2022 | President-Elect",
    ]


def test_get_cell_text_joins_multiple_paragraphs():
    doc = Document()
    table = doc.add_table(rows=1, cols=1)
    cell = table.rows[0].cells[0]
    cell.paragraphs[0].add_run("Line one")
    cell.add_paragraph("Line two")

    assert get_cell_text(cell) == "Line one\nLine two"


# --------------------------------------------------------------------------
# get_paragraph_text: a text box is read once (#1236)
# --------------------------------------------------------------------------

_MC_FALLBACK = '{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback'
_TEXT_BOX_NS = (
    f'{nsdecls("w")} '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
    'xmlns:v="urn:schemas-microsoft-com:vml"'
)


def _text_box_run(choice_text, fallback_text):
    """A <w:r> holding a Word text box the way Word stores it: an
    mc:AlternateContent whose mc:Choice is the DrawingML copy and whose
    mc:Fallback is the VML copy. Pass None to leave a branch out."""

    def box_content(text):
        return f'<w:txbxContent><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:txbxContent>'

    choice = fallback = ''
    if choice_text is not None:
        choice = (
            '<mc:Choice Requires="wps"><w:drawing><wps:wsp><wps:txbx>'
            f'{box_content(choice_text)}</wps:txbx></wps:wsp></w:drawing></mc:Choice>'
        )
    if fallback_text is not None:
        fallback = (
            '<mc:Fallback><w:pict><v:shape><v:textbox>'
            f'{box_content(fallback_text)}</v:textbox></v:shape></w:pict></mc:Fallback>'
        )
    return parse_xml(f'<w:r {_TEXT_BOX_NS}><mc:AlternateContent>{choice}{fallback}</mc:AlternateContent></w:r>')


def test_get_paragraph_text_reads_a_text_box_once_not_its_choice_and_fallback_copies():
    doc = Document()
    para = doc.add_paragraph("Name line ")
    para._p.append(_text_box_run("Synthetic summary.", "Synthetic summary."))

    assert get_paragraph_text(para) == "Name line Synthetic summary."


def test_get_paragraph_text_reads_the_choice_branch_when_the_copies_differ():
    doc = Document()
    para = doc.add_paragraph()
    para._p.append(_text_box_run("Choice copy", "Fallback copy"))

    assert get_paragraph_text(para) == "Choice copy"


@pytest.mark.parametrize("choice_text, fallback_text", [(None, "Lone fallback"), ("Lone choice", None)])
def test_get_paragraph_text_reads_the_one_branch_a_text_box_has(choice_text, fallback_text):
    doc = Document()
    para = doc.add_paragraph()
    para._p.append(_text_box_run(choice_text, fallback_text))

    assert get_paragraph_text(para) == (choice_text or fallback_text)


def test_get_paragraph_text_keeps_the_text_around_each_of_several_text_boxes():
    doc = Document()
    para = doc.add_paragraph("A ")
    para._p.append(_text_box_run("one", "one"))
    para.add_run(" B ")
    para._p.append(_text_box_run("two", "two"))
    para.add_run(" C")

    assert get_paragraph_text(para) == "A one B two C"


def test_get_paragraph_text_on_a_paragraph_inside_a_fallback_reads_that_paragraph():
    # The Fallback is skipped only when it lies BELOW the paragraph being
    # read: asked directly for a text box's inner paragraph, the reader still
    # returns that paragraph's own text.
    doc = Document()
    para = doc.add_paragraph()
    para._p.append(_text_box_run("Synthetic summary.", "Synthetic summary."))
    fallback = para._p.find('.//' + _MC_FALLBACK)
    inner = Paragraph(fallback.find('.//' + qn('w:p')), para._parent)

    assert get_paragraph_text(inner) == "Synthetic summary."


def test_extract_unified_elements_emits_a_text_box_paragraph_once(tmp_path):
    # The wire: the stage 1a/1b/2 element stream, not just the helper.
    doc = Document()
    doc.add_paragraph("Synthetic Name, MD")
    anchor = doc.add_paragraph()
    anchor._p.append(_text_box_run("Synthetic summary.", "Synthetic summary."))
    path = tmp_path / "text_box.docx"
    doc.save(str(path))

    elements = extract_unified_elements(str(path))["elements"]

    assert [e["text"] for e in elements] == ["Synthetic Name, MD", "Synthetic summary."]


# --------------------------------------------------------------------------
# extract_paragraph_metadata
# --------------------------------------------------------------------------


def test_extract_paragraph_metadata_heading_style_and_outline_level():
    doc = Document()
    para = doc.add_paragraph("Section Heading", style="Heading 2")

    meta = extract_paragraph_metadata(para, 0)

    assert meta["style"] == "Heading 2"
    assert meta["outline_level"] == 2
    assert meta["text"] == "Section Heading"


def test_extract_paragraph_metadata_bold_all_run():
    doc = Document()
    para = doc.add_paragraph()
    run = para.add_run("Bold text")
    run.bold = True

    meta = extract_paragraph_metadata(para, 0)

    assert meta["bold"] is True


def test_extract_paragraph_metadata_bold_partial_uses_first_run_only():
    # extract_paragraph_metadata's own docstring says font properties come
    # "from first run (representative)" -- a later bold run does not flip
    # the paragraph-level flag. Documented behaviour, not a bug.
    doc = Document()
    para = doc.add_paragraph()
    first = para.add_run("not bold ")
    first.bold = False
    second = para.add_run("bold")
    second.bold = True

    meta = extract_paragraph_metadata(para, 0)

    assert meta["bold"] is False


def test_extract_paragraph_metadata_italic_underline_size():
    doc = Document()
    para = doc.add_paragraph()
    run = para.add_run("styled")
    run.italic = True
    run.underline = True
    run.font.size = Pt(14)

    meta = extract_paragraph_metadata(para, 0)

    assert meta["italic"] is True
    assert meta["underline"] is True
    assert meta["font_size"] == 14.0


def test_extract_paragraph_metadata_alignment():
    doc = Document()
    para = doc.add_paragraph("Centered")
    para.alignment = WD_ALIGN_PARAGRAPH.CENTER

    meta = extract_paragraph_metadata(para, 0)

    assert meta["alignment"] == "center"


def test_extract_paragraph_metadata_unmapped_alignment_falls_back_to_left():
    doc = Document()
    para = doc.add_paragraph("Distributed")
    para.alignment = WD_ALIGN_PARAGRAPH.DISTRIBUTE  # not in the 4-entry map

    meta = extract_paragraph_metadata(para, 0)

    assert meta["alignment"] == "left"


def test_extract_paragraph_metadata_indent():
    doc = Document()
    para = doc.add_paragraph("Indented")
    para.paragraph_format.left_indent = Inches(0.5)
    para.paragraph_format.first_line_indent = Inches(0.25)

    meta = extract_paragraph_metadata(para, 0)

    assert meta["indent_left"] == 0.5
    assert meta["indent_first"] == 0.25


def test_extract_paragraph_metadata_list_numbering():
    doc = Document()
    para = doc.add_paragraph("List item")
    pPr = para._p.get_or_add_pPr()
    num_pr = parse_xml(
        f'<w:numPr {nsdecls("w")}><w:ilvl w:val="1"/><w:numId w:val="5"/></w:numPr>'
    )
    pPr.append(num_pr)

    meta = extract_paragraph_metadata(para, 0)

    assert meta["list_level"] == 1
    assert meta["num_fmt"] == "numbered"


# --------------------------------------------------------------------------
# extract_paragraph_metadata: tab offsets and bold spans for stage 1b's
# run-in split (#1252)
# --------------------------------------------------------------------------


def test_extract_paragraph_metadata_records_tab_offsets_into_the_stripped_text():
    # The text reads each tab as a blank and is stripped; the offsets index
    # the text as stored, so the leading and trailing tabs are not kept.
    doc = Document()
    para = doc.add_paragraph()
    para.add_run("\tEDUCATION\tPh.D., Example University\t")

    meta = extract_paragraph_metadata(para, 0)

    assert meta["text"] == "EDUCATION Ph.D., Example University"
    assert meta[TAB_OFFSETS_KEY] == [9]
    assert meta[BOLD_SPANS_KEY] == []


def test_extract_paragraph_metadata_records_bold_spans_of_runs_inside_a_hyperlink():
    # The same walk as get_paragraph_text: a run inside w:hyperlink counts,
    # which python-docx's Paragraph.runs leaves out.
    doc = Document()
    para = doc.add_paragraph()
    para.add_run("Education:").bold = True
    para.add_run(" Ph.D., ")
    para._p.append(parse_xml(
        f'<w:hyperlink {nsdecls("w")}><w:r><w:rPr><w:b/></w:rPr><w:t>Example</w:t></w:r></w:hyperlink>'))

    meta = extract_paragraph_metadata(para, 0)

    assert meta["text"] == "Education: Ph.D., Example"
    assert meta[BOLD_SPANS_KEY] == [(0, 10), (18, 25)]


def test_extract_paragraph_metadata_reads_bold_from_the_run_then_its_styles():
    # A run's own w:b wins; without one, the character style it names, if
    # that sets bold; without that, the paragraph style, up its basedOn
    # chain, where an explicit "not bold" also counts.
    doc = Document()
    inherits = doc.styles.add_style("Inherits Bold", WD_STYLE_TYPE.PARAGRAPH)
    inherits.base_style = doc.styles["Heading 1"]
    not_bold = doc.styles.add_style("Not Bold", WD_STYLE_TYPE.PARAGRAPH)
    not_bold.base_style = doc.styles["Heading 1"]
    not_bold.font.bold = False
    styled = doc.add_paragraph(style="Inherits Bold")
    styled.add_run("Head ")
    styled.add_run("plain").bold = False
    styled.add_run(" Emph", style="Emphasis")
    plain = doc.add_paragraph()
    plain.add_run("Key", style="Strong")
    plain.add_run(" value")
    unbolded = doc.add_paragraph(style="Not Bold")
    unbolded.add_run("Heading text")

    assert extract_paragraph_metadata(styled, 0)[BOLD_SPANS_KEY] == [(0, 5), (10, 15)]
    assert extract_paragraph_metadata(plain, 1)[BOLD_SPANS_KEY] == [(0, 3)]
    assert extract_paragraph_metadata(unbolded, 2)[BOLD_SPANS_KEY] == []


def test_extract_paragraph_metadata_does_not_read_the_default_character_style():
    # Word applies a character style only where a run names one; the
    # default character style is not looked up for a run that names none.
    doc = Document()
    doc.styles["Default Paragraph Font"].font.bold = True
    para = doc.add_paragraph()
    para.add_run("Plain text")

    assert extract_paragraph_metadata(para, 0)[BOLD_SPANS_KEY] == []


def test_extract_paragraph_metadata_stops_at_a_based_on_loop():
    # A malformed styles part whose basedOn chain loops is read as not bold.
    doc = Document()
    first = doc.styles.add_style("Loop A", WD_STYLE_TYPE.PARAGRAPH)
    second = doc.styles.add_style("Loop B", WD_STYLE_TYPE.PARAGRAPH)
    first.base_style = second
    second.base_style = first
    para = doc.add_paragraph("Plain text", style="Loop A")

    assert extract_paragraph_metadata(para, 0)[BOLD_SPANS_KEY] == []


def test_extract_paragraph_metadata_reads_text_outside_a_run_as_not_bold():
    doc = Document()
    para = doc.add_paragraph()
    para.add_run("Bold").bold = True
    para._p.append(parse_xml(f'<w:t {nsdecls("w")}>Loose</w:t>'))

    meta = extract_paragraph_metadata(para, 0)

    assert meta["text"] == "BoldLoose"
    assert meta[BOLD_SPANS_KEY] == [(0, 4)]


def test_extract_unified_elements_drops_the_offsets_of_a_line_the_pii_scrub_rewrites(tmp_path):
    # The offsets index the text as read; a scrubbed value changes its
    # length, so a rewritten line keeps none. Both scrub paths: the value on
    # the label's own line, and the value on the line after a bare label.
    doc = Document()
    doc.add_paragraph().add_run("Date of Birth:\t01/02/1970")
    doc.add_paragraph("Date of Birth:")
    doc.add_paragraph().add_run("01/02/1970\tExample City")
    doc.add_paragraph().add_run("EDUCATION\tPh.D., Example University")
    path = tmp_path / "scrubbed.docx"
    doc.save(path)

    elements = extract_unified_elements(str(path))["elements"]

    assert [e["text"] for e in elements] == [
        "Date of Birth: [withheld]", "Date of Birth:", "[withheld] Example City",
        "EDUCATION Ph.D., Example University",
    ]
    for rewritten in (elements[0], elements[2]):
        assert TAB_OFFSETS_KEY not in rewritten
        assert BOLD_SPANS_KEY not in rewritten
    assert elements[1][TAB_OFFSETS_KEY] == []
    assert elements[3][TAB_OFFSETS_KEY] == [9]


# --------------------------------------------------------------------------
# _is_date_column
# --------------------------------------------------------------------------


def test_is_date_column_true_at_half_threshold():
    # 2 of 4 lines contain a year == exactly the 0.5 threshold -> True.
    assert _is_date_column(["1999", "2000", "abc", "def"]) is True


def test_is_date_column_false_below_threshold():
    # 1 of 4 lines contains a year, below the 0.5 threshold -> False.
    assert _is_date_column(["1999", "abc", "def", "ghi"]) is False


def test_is_date_column_empty_list():
    assert _is_date_column([]) is False


# --------------------------------------------------------------------------
# split_merged_cells_in_row
# --------------------------------------------------------------------------


def test_split_merged_cells_no_split_needed():
    row = [{"text": "short", "row": 0, "col": 0}]

    assert split_merged_cells_in_row(row) == [row]


def test_split_merged_cells_empty_row_returns_as_is():
    assert split_merged_cells_in_row([]) == [[]]


def test_split_merged_cells_double_newline_substantial():
    long_a = "A" * 60
    long_b = "B" * 60
    row = [{"text": f"{long_a}\n\n{long_b}", "row": 0, "col": 0}]

    out = split_merged_cells_in_row(row, min_chars=50, min_newlines=2)

    assert [r[0]["text"] for r in out] == [long_a, long_b]


def test_split_merged_cells_at_min_chars_boundary_exact_no_split():
    # A segment of exactly min_chars length fails the strict "len(s) >
    # min_chars" has_substantial check, and the second segment is only 1
    # char so has_multiple_items (which requires len(s) >= 2 for every
    # segment) also fails -- neither \n\n branch fires, and the row is too
    # short (2 lines, below the >= 3 aligned-line threshold) to trigger the
    # second pass either, so the row comes back completely unchanged.
    exact = "A" * 50
    row = [{"text": f"{exact}\n\nB", "row": 0, "col": 0}]

    out = split_merged_cells_in_row(row, min_chars=50, min_newlines=2)

    assert out == [row]


def test_split_merged_cells_double_newline_short_multi_item_preserves_row_col():
    row = [{"text": "MBA\n\nBS", "row": 2, "col": 0}]

    out = split_merged_cells_in_row(row)

    assert out == [
        [{"text": "MBA", "row": 2, "col": 0}],
        [{"text": "BS", "row": 2, "col": 0}],
    ]


def test_split_merged_cells_double_newline_below_threshold_no_split():
    # Only one non-empty segment after the \n\n split, and it is short --
    # neither has_substantial nor has_multiple_items fires, so the row is
    # returned unchanged (including the trailing \n\n).
    row = [{"text": "A\n\n", "row": 0, "col": 0}]

    assert split_merged_cells_in_row(row) == [row]


def test_split_merged_cells_aligned_lines_with_date_column_padding():
    # Two cells share a 3-line count (triggers aligned splitting); the third
    # cell has only 2 date-shaped lines and gets padded to match.
    row = [
        {"text": "Role1\nRole2\nRole3", "row": 0, "col": 0},
        {"text": "Site1\nSite2\nSite3", "row": 0, "col": 1},
        {"text": "1998\n2005", "row": 0, "col": 2},
    ]

    out = split_merged_cells_in_row(row, min_chars=50, min_newlines=2)

    assert [c["text"] for c in out[0]] == ["Role1", "Site1", "1998"]
    assert [c["text"] for c in out[1]] == ["Role2", "Site2", "2005"]
    assert [c["text"] for c in out[2]] == ["Role3", "Site3", ""]
    # The padded date column must go through the "splits is not None"
    # branch, which preserves row/col metadata -- not the separate
    # date-distribution fallback for cells with no recorded split (which
    # only ever emits a bare {"text": ...}). Assert the full dict so a
    # mutant that disables the second-pass padding (falling through to that
    # bare-text fallback) is caught even though the text values still match.
    assert out[0][2] == {"text": "1998", "row": 0, "col": 2}
    assert out[1][2] == {"text": "2005", "row": 0, "col": 2}
    assert out[2][2] == {"text": "", "row": 0, "col": 2}


def test_split_merged_cells_newline_count_alone_triggers_split():
    # Segment "a\nb\nc" is only 5 chars (well under min_chars=50) but
    # contains 2 internal newlines (== min_newlines=2), so has_substantial
    # must fire via the "s.count('\n') >= min_newlines" clause alone, not
    # via length. The second segment "X" is 1 char, which fails
    # has_multiple_items's "all segments >= 2 chars" requirement, so that
    # sibling clause cannot be the one causing the split -- isolates the
    # newline-count branch specifically (distinct from the existing
    # min_chars-length fixtures above, none of which have a short,
    # newline-only-qualifying segment).
    row = [{"text": "a\nb\nc\n\nX", "row": 0, "col": 0}]

    out = split_merged_cells_in_row(row, min_chars=50, min_newlines=2)

    assert [r[0]["text"] for r in out] == ["a\nb\nc", "X"]


def test_split_merged_cells_date_distribution_fallback_for_unsplit_cell():
    # Cell 0's "MBA\n\nBS" triggers the double-newline first pass
    # (max_splits=2 from THAT pass); cell 1 ("1998\n2005") has no \n\n at
    # all, so its own cell_splits entry is set to None back on the very
    # first pass (not via the aligned-line second pass, which never runs
    # here because max_splits already came from the first pass -- the
    # `if max_splits == 1:` guard skips it). Cell 1 only ends up split at
    # all through the separate "no split for this cell - try to distribute
    # dates" fallback, a different code path from the aligned-line padding
    # branch already covered above (which requires the second pass to run).
    row = [
        {"text": "MBA\n\nBS", "row": 0, "col": 0},
        {"text": "1998\n2005", "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert out[0][0]["text"] == "MBA"
    assert out[1][0]["text"] == "BS"
    # The date-distribution fallback emits a bare {"text": ...} with no
    # row/col metadata -- unlike the aligned-line padding branch, which
    # explicitly preserves row/col (see the dict-equality assertions above).
    # Assert the full dict so a mutant that disables this fallback (falling
    # through to duplicate the whole original cell at split_idx==0 and blank
    # it elsewhere) is caught even though it would still produce SOME text.
    assert out[0][1] == {"text": "1998"}
    assert out[1][1] == {"text": "2005"}


def test_split_merged_cells_double_newline_uneven_segment_counts():
    # Two cells both split on \n\n but into a DIFFERENT number of
    # substantial segments (3 vs 2) -- max_splits becomes 3 (the larger),
    # and cell 1 (only 2 segments) must hit the "this cell has fewer splits
    # than max - use empty for extras" branch at split_idx=2, not the
    # date-distribution fallback (it was never None -- it has a recorded
    # split list, just a shorter one) and not a duplicated/padded value.
    # No existing fixture has two \n\n-split cells of differing segment
    # counts in the same row.
    seg_a = ["A" * 60, "B" * 60, "C" * 60]
    seg_b = ["X" * 60, "Y" * 60]
    row = [
        {"text": "\n\n".join(seg_a), "row": 0, "col": 0},
        {"text": "\n\n".join(seg_b), "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row, min_chars=50, min_newlines=2)

    assert [c["text"] for c in out[0]] == [seg_a[0], seg_b[0]]
    assert [c["text"] for c in out[1]] == [seg_a[1], seg_b[1]]
    # Row/col metadata is preserved for the still-splitting cell 0, but the
    # exhausted cell 1 gets a bare blank dict with no row/col -- pins the
    # "fewer splits than max" branch's exact shape, not just its text.
    assert out[2][0] == {"text": seg_a[2], "row": 0, "col": 0}
    assert out[2][1] == {"text": ""}


def test_split_merged_cells_aligned_lines_requires_exact_target_count():
    # Two cells share a 3-line count (target_count=3 via the aligned-line
    # pass). A third cell has FOUR lines -- MORE than target_count, not
    # fewer -- and is not a date column, so it must fail the aligned pass's
    # `line_counts[cell_idx] == target_count` membership test and fall
    # through to the "no split for this cell" branch, which uses the whole
    # original (unsplit) cell only at split_idx==0 and blanks it elsewhere.
    # A `==` -> `>=` mutant would instead accept this cell into the aligned
    # split and silently DROP its 4th line ("z"), since the row only emits
    # target_count (3) split rows. No existing fixture has a cell with MORE
    # lines than the aligned target.
    row = [
        {"text": "a\nb\nc", "row": 0, "col": 0},
        {"text": "d\ne\nf", "row": 0, "col": 1},
        {"text": "w\nx\ny\nz", "row": 0, "col": 2},
    ]

    out = split_merged_cells_in_row(row, min_chars=50, min_newlines=2)

    assert [c["text"] for c in out[0]] == ["a", "d", "w\nx\ny\nz"]
    # The unsplit cell is carried over as the ORIGINAL dict (row/col intact),
    # not rebuilt as a bare {"text": ...}.
    assert out[0][2] == {"text": "w\nx\ny\nz", "row": 0, "col": 2}
    assert [c["text"] for c in out[1]] == ["b", "e", ""]
    assert [c["text"] for c in out[2]] == ["c", "f", ""]


def test_split_merged_cells_two_line_aligned_cells_not_split():
    # Two cells share a 2-line count. The source comment is explicit that
    # the aligned-line pass exists to "avoid splitting single-line or
    # 2-line content" -- count_freq only counts line counts >= 3, so a pair
    # of matching 2-line cells must NOT trigger a split even though they
    # satisfy every other condition (2+ cells, equal line counts) that a
    # >= 2 floor would accept. Pins the literal ">= 3" boundary, distinct
    # from the existing 3-line-cell fixture above.
    row = [
        {"text": "a\nb", "row": 0, "col": 0},
        {"text": "c\nd", "row": 0, "col": 1},
    ]

    assert split_merged_cells_in_row(row, min_chars=50, min_newlines=2) == [row]


def _row_texts(rows):
    return [[c["text"] for c in r] for r in rows]


def test_split_merged_cells_whitespace_blank_lines_complete_a_parallel_split():
    # #259, YDSVDB: the title cell's blank paragraphs arrive as " ", so a
    # "\n\n" split left every title in the first sub-row.
    row = [{"text": "Chief\n \n \n Director\n \n Librarian"},
           {"text": "NIH\n\nWRAIR\n\nVA Erie"},
           {"text": "2012-2014\n\n\n2007-2010\n\n\n1985-1991"}]
    assert _row_texts(split_merged_cells_in_row(row)) == [
        ["Chief", "NIH", "2012-2014"],
        ["Director", "WRAIR", "2007-2010"],
        ["Librarian", "VA Erie", "1985-1991"]]


def test_split_merged_cells_whitespace_blank_lines_need_the_same_count():
    # Two whitespace-separated titles against three records: the strict split stands.
    row = [{"text": "Chief\n \n Director"},
           {"text": "NIH\n\nWRAIR\n\nVA Erie"},
           {"text": "2012-2014\n\n2007-2010\n\n1985-1991"}]
    assert _row_texts(split_merged_cells_in_row(row))[1] == ["", "WRAIR", "2007-2010"]
    # Three apiece, but the whitespace split also cuts records the strict split kept whole.
    row = [{"text": "Chief\n \n Director\n \n Librarian"},
           {"text": "NIH\n \nBethesda\n\nWRAIR"},
           {"text": "2012-2014\n \nrenewed\n\n2007-2010"}]
    assert len(split_merged_cells_in_row(row)) == 2


@pytest.mark.parametrize("above_label", ["", "\n"])
def test_split_merged_cells_date_column_label_no_longer_shifts_pairing_259(above_label):
    # #259: the form repeats its "Dates" column label inside the value cell,
    # as its own blank-line segment, so every date paired one record up.
    # A split row drops the label once, so a blank line above it must not hide it.
    row = [{"text": "Workshop lead\n\nIntern supervisor\nCommittee member"},
           {"text": f"{above_label}Dates\n\nMay 2013-present\nFall 2014-present\nSpring 2015"}]
    assert _row_texts(split_merged_cells_in_row(row)) == [
        ["Workshop lead", "May 2013-present"],
        ["Intern supervisor", "Fall 2014-present"],
        ["Committee member", "Spring 2015"]]


@pytest.mark.parametrize("label", ["Dates", "date", "Date(s):", "YEARS", "Year(s)"])
def test_split_merged_cells_date_column_label_dropped_from_an_unsplit_row_259(label):
    row = [{"text": "Workshop lead", "row": 1, "col": 0},
           {"text": f"{label}\nMay 2013-present", "row": 1, "col": 1}]
    assert split_merged_cells_in_row(row) == [[
        {"text": "Workshop lead", "row": 1, "col": 0},
        {"text": "May 2013-present", "row": 1, "col": 1}]]


def test_split_merged_cells_label_row_stacked_over_one_record_loses_only_the_date_label_259():
    # Every cell lines up with its label, so only the no-split pass drops it.
    row = [{"text": "Year\n2019"}, {"text": "Certifying board\nBoard of Examples"}]
    assert _row_texts(split_merged_cells_in_row(row)) == [
        ["2019", "Certifying board\nBoard of Examples"]]


def test_split_merged_cells_column_label_row_stacked_over_records_keeps_its_label_259():
    # Each cell opens with its own column label, so the date cell already
    # lines up line for line; dropping only its label would shift every date.
    # A third cell one line short must not read as the cell it lines up with.
    row = [{"text": "Years\n2019\n2020"}, {"text": "Award\nPrize A\nPrize B"},
           {"text": "Board of Examples\nNew York"}]
    assert _row_texts(split_merged_cells_in_row(row)) == [
        ["Years", "Award", "Board of Examples\nNew York"],
        ["2019", "Prize A", ""], ["2020", "Prize B", ""]]


def test_split_merged_cells_date_label_kept_when_it_does_not_align_a_split_row_259():
    row = [{"text": "Role A\n\nRole B"}, {"text": "Dates\n\n2013\n\n2014\n\n2015"}]
    assert _row_texts(split_merged_cells_in_row(row))[0] == ["Role A", "Dates"]


@pytest.mark.parametrize("cell", [
    "\nDates\nMay 2013-present",  # a blank line above the label
    "Dates\n\nMay 2013-present",  # a blank line between the label and the date
    " \n Dates:\n \nMay 2013-present",  # whitespace-only lines both sides
])
def test_split_merged_cells_date_label_dropped_around_blank_lines_259(cell):
    row = [{"text": "Workshop lead"}, {"text": cell}]
    assert _row_texts(split_merged_cells_in_row(row)) == [["Workshop lead", "May 2013-present"]]


@pytest.mark.parametrize("cell", [
    "Dates",  # a label with no date under it
    "Dates\nMay 2013\nsee note",  # a line that is not a date
    "Updated dates\nMay 2013",  # not a bare label
    "Dates of service\nMay 2013",  # label word followed by more text
])
def test_split_merged_cells_date_label_kept_unless_bare_and_over_dates_only_259(cell):
    row = [{"text": "Workshop lead"}, {"text": cell}]
    assert split_merged_cells_in_row(row) == [row]


def _all_lines(rows):
    return sorted(
        line.strip() for r in rows for c in r for line in c["text"].split("\n") if line.strip()
    )


def test_split_merged_cells_blank_paragraph_does_not_preempt_aligned_lists_612():
    # #612 shape (invented text): cell 0 holds a blank paragraph, so the \n\n
    # pass splits cell 0 alone into 2 segments. The 4-line rank and date cells
    # are stacked parallel lists, so the aligned-line pass must win and pair
    # each rank with its own date. Before the fix, every rank sat on sub-row 0
    # beside the first date only.
    row = [
        {"text": "Alpha unit one\nAlpha unit two\n\nAlpha unit three", "row": 0, "col": 0},
        {"text": "Rank A\nRank B\nRank C\nRank D", "row": 0, "col": 1},
        {"text": "2011 - Present\n2009 - 2011\n2007 - 2009\n2000 - Present", "row": 0, "col": 2},
    ]

    out = split_merged_cells_in_row(row)

    assert _all_lines(out) == _all_lines([row])
    assert [(r[1]["text"], r[2]["text"]) for r in out] == [
        ("Rank A", "2011 - Present"),
        ("Rank B", "2009 - 2011"),
        ("Rank C", "2007 - 2009"),
        ("Rank D", "2000 - Present"),
    ]
    # Cell 0 matches neither list (3 lines), so it stays whole on sub-row 0.
    assert out[0][0] == row[0]
    assert [r[0]["text"] for r in out[1:]] == ["", "", ""]


def test_split_merged_cells_blank_separated_labels_align_with_single_line_list_612():
    # A label column whose paragraphs are separated by blank paragraphs beside
    # an entry column with one entry per line: both hold 3 non-blank lines, so
    # each label pairs with its own entry instead of every entry on sub-row 0.
    row = [
        {"text": "1.\n\n2.\n\n\n3.", "row": 0, "col": 0},
        {"text": "Entry one text\nEntry two text\nEntry three text", "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert [[c["text"] for c in r] for r in out] == [
        ["1.", "Entry one text"],
        ["2.", "Entry two text"],
        ["3.", "Entry three text"],
    ]


def test_split_merged_cells_parallel_blank_line_split_beats_aligned_lines_612():
    # Two cells agree on 2 blank-separated entries of 2 lines each. They also
    # share a 4-line count, but the blank-line split is itself parallel, so it
    # wins and each 2-line entry stays whole.
    row = [
        {"text": "Title one\nPlace one\n\nTitle two\nPlace two", "row": 0, "col": 0},
        {"text": "Note one a\nNote one b\n\nNote two a\nNote two b", "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert [[c["text"] for c in r] for r in out] == [
        ["Title one\nPlace one", "Note one a\nNote one b"],
        ["Title two\nPlace two", "Note two a\nNote two b"],
    ]


def test_split_merged_cells_trailing_blank_paragraph_is_not_a_parallel_split_612():
    # Each cell ends in a blank paragraph, so the \n\n pass yields ONE
    # segment per cell. Two one-segment cells are not parallel entries; the
    # 3-line lists still split by the aligned-line pass.
    row = [
        {"text": "Role one\nRole two\nRole three\n\n", "row": 0, "col": 0},
        {"text": "Place one\nPlace two\nPlace three\n\n", "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert [[c["text"] for c in r] for r in out] == [
        ["Role one", "Place one"],
        ["Role two", "Place two"],
        ["Role three", "Place three"],
    ]


def test_split_merged_cells_lone_blank_line_split_kept_without_aligned_match_612():
    # Only one cell has a blank-line split and no two cells share a 3+ line
    # count: the blank-line split still applies, as before.
    row = [
        {"text": "MBA\n\nBS", "row": 0, "col": 0},
        {"text": "Some school", "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert [[c["text"] for c in r] for r in out] == [["MBA", "Some school"], ["BS", ""]]


def test_split_merged_cells_date_column_never_drops_surplus_lines_612():
    # The \n\n pass splits cell 0 into 2 one-line segments and no two cells
    # share a 3+ line count. The 4-line date cell can't be paired with 2
    # sub-rows (the segments hold 2 lines, not 4), so the row is kept whole:
    # no date dropped (#612) and none folded onto the last sub-row (#2041).
    row = [
        {"text": "Alpha unit one\n\nAlpha unit two", "row": 0, "col": 0},
        {"text": "Rank A\nRank B", "row": 0, "col": 1},
        {"text": "2011 - Present\n2009 - 2011\n2007 - 2009\n2000 - Present", "row": 0, "col": 2},
    ]

    assert split_merged_cells_in_row(row) == [row]


def test_split_merged_cells_aligned_date_column_longer_than_target_keeps_row_whole_612():
    # Aligned-line pass (two 3-line cells => target 3) beside a 4-line date
    # column: truncation dropped line 4 (#612); folding it onto sub-row 3
    # paired "2003" and "2004" with "c" and "f" (#2041). Kept whole instead.
    row = [
        {"text": "a\nb\nc", "row": 0, "col": 0},
        {"text": "d\ne\nf", "row": 0, "col": 1},
        {"text": "2001\n2002\n2003\n2004", "row": 0, "col": 2},
    ]

    assert split_merged_cells_in_row(row) == [row]


def test_split_merged_cells_unreconciled_date_column_keeps_row_whole_2041(caplog):
    # #2041 shape (invented text): a 2-segment entry cell holds 5 lines, the
    # date cell 4. Positionally the counts don't reconcile, so the old fold put
    # 1 date beside segment 1 and 3 beside segment 2 -- one of segment 1's
    # dates moved into segment 2's sub-row. The row stays whole, and says so.
    row = [
        {"text": "Committee one\nCommittee two\n(Chair 2011)\n\nCommittee three\nCommittee four",
         "row": 0, "col": 0},
        {"text": "2003\n2004-2006\n2008\n2010-present", "row": 0, "col": 1},
    ]

    with caplog.at_level(logging.INFO, logger=_EXTRACTOR_LOGGER):
        out = split_merged_cells_in_row(row)

    assert out == [row]
    assert "4 date lines for 2 sub-rows; keeping the row whole" in caplog.text
    assert "folding" not in caplog.text


def test_split_merged_cells_date_lines_follow_each_segments_own_lines_2041():
    # The entry cells' 2 segments hold 3 + 1 = 4 lines, one per date line: each
    # segment takes its own dates. The old fold gave segment 1 one date and
    # moved its other two beside segment 2.
    row = [
        {"text": "Panelist", "row": 0, "col": 0},
        {"text": "Clinic A\nClinic B\nClinic C\n\nSchool D", "row": 0, "col": 1},
        {"text": "Role A\nRole B\nRole C\n\nRole D", "row": 0, "col": 2},
        {"text": "October 2023\n2021-present\n2020-present\n2023", "row": 0, "col": 3},
    ]

    out = split_merged_cells_in_row(row)

    assert _all_lines(out) == _all_lines([row])
    assert [r[3]["text"] for r in out] == ["October 2023\n2021-present\n2020-present", "2023"]
    assert [r[1]["text"] for r in out] == ["Clinic A\nClinic B\nClinic C", "School D"]


def test_split_merged_cells_two_disagreeing_segment_partitions_keep_row_whole_2041():
    # Two split cells both total 4 lines but group them 1+3 and 3+1: which
    # partition the dates follow is a guess, so the row stays whole.
    row = [
        {"text": "A\n\nB\nC\nD", "row": 0, "col": 0},
        {"text": "E\nF\nG\n\nH", "row": 0, "col": 1},
        {"text": "2001\n2002\n2003\n2004", "row": 0, "col": 2},
    ]

    assert split_merged_cells_in_row(row) == [row]


def test_split_merged_cells_short_split_cell_does_not_set_the_date_partition_2041():
    # Cells 0 and 1 set 3 sub-rows; cell 2 split into only 2 segments, padded.
    # Its 2 + 2 lines match the 4 dates, but 2 groups can't fill 3 sub-rows,
    # and the full splits' 1 + 1 + 1 doesn't total 4: the row is kept whole.
    row = [
        {"text": "Alpha\n\nBeta\n\nGamma", "row": 0, "col": 0},
        {"text": "Role a\n\nRole b\n\nRole c", "row": 0, "col": 1},
        {"text": "One\nTwo\n\nThree\nFour", "row": 0, "col": 2},
        {"text": "2001\n2002\n2003\n2004", "row": 0, "col": 3},
    ]

    assert split_merged_cells_in_row(row) == [row]


def test_split_merged_cells_date_column_already_split_is_not_reconciled_2041():
    # The date cell is itself one of the parallel blank-line splits; it keeps
    # its own segments even though the two cells group their lines
    # differently (3 + 1 beside 2 + 2), which would refuse a reconcile.
    row = [
        {"text": "A\nB\nC\n\nD", "row": 0, "col": 0},
        {"text": "2001\n2002\n\n2003\n2004", "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert [[c["text"] for c in r] for r in out] == [
        ["A\nB\nC", "2001\n2002"], ["D", "2003\n2004"]]


def test_pad_lines_to_slots_refuses_more_lines_than_slots_2041():
    # Padding never folds: a longer date column must be reconciled first.
    assert _pad_lines_to_slots(["2001"], 3) == ["2001", "", ""]
    with pytest.raises(ValueError, match="3 lines for 2 slots"):
        _pad_lines_to_slots(["2001", "2002", "2003"], 2)


def test_extract_unified_elements_unreconciled_date_column_row_stays_one_row_2041(tmp_path):
    # The wire: a no-header table row whose date cell can't pair with the
    # entry cell's segments reaches the element as ONE row, both cells whole.
    doc = Document()
    t = doc.add_table(rows=1, cols=2)
    t.cell(0, 0).text = "Board one\nBoard two\n\nBoard three"
    t.cell(0, 1).text = "2001\n2002\n2003\n2004\n2005"
    docx_path = tmp_path / "unreconciled_dates.docx"
    doc.save(str(docx_path))

    element = extract_unified_elements(str(docx_path))["elements"][0]

    assert element["rows"] == 1
    assert [c["text"] for c in element["data"][0]] == [
        "Board one\nBoard two\n\nBoard three", "2001\n2002\n2003\n2004\n2005"]


# --------------------------------------------------------------------------
# extract_table_metadata
# --------------------------------------------------------------------------


def test_extract_table_metadata_basic_shape():
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "R0C0"
    table.cell(0, 1).text = "R0C1"
    table.cell(1, 0).text = "R1C0"
    table.cell(1, 1).text = "R1C1"

    meta = extract_table_metadata(table, idx="table_0")

    assert meta["idx"] == "table_0"
    assert meta["rows"] == 2
    assert meta["cols"] == 2
    assert [c["text"] for c in meta["data"][1]] == ["R1C0", "R1C1"]


def test_extract_table_metadata_gridspan_emits_merged_cell_once():
    # python-docx repeats the merged _Cell at every grid column it spans;
    # the reader emits each distinct <w:tc> once (#1229), with col counting
    # logical cells. `cols` stays the layout-grid width.
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    a = table.cell(0, 0)
    a.text = "Merged Header"
    a.merge(table.cell(0, 1))
    table.cell(1, 0).text = "x"
    table.cell(1, 1).text = "y"
    table.cell(1, 2).text = "z"

    meta = extract_table_metadata(table, idx="table_0")

    assert meta["cols"] == 3
    row0 = meta["data"][0]
    assert [(c["col"], c["text"]) for c in row0] == [(0, "Merged Header"), (1, "")]
    assert [c["text"] for c in meta["data"][1]] == ["x", "y", "z"]


def test_extract_table_metadata_gridspan_stacked_cell_not_split_into_subrows():
    # A merged cell stacking three lines beside a one-line cell used to be
    # counted as two aligned 3-line cells by split_merged_cells_in_row (#612).
    doc = Document()
    table = doc.add_table(rows=1, cols=3)
    merged = table.cell(0, 0).merge(table.cell(0, 1))
    merged.text = "2001 - 2002\nA12345\n(Doe J, Example University)"
    table.cell(0, 2).text = "Example title"

    row = extract_table_metadata(table, idx="table_0")["data"][0]

    assert len(row) == 2
    assert len(split_merged_cells_in_row(row)) == 1


def test_extract_table_metadata_keeps_distinct_cells_with_equal_text():
    # Dedupe is by <w:tc> identity, not text: two separate cells that happen
    # to hold the same text both stay, beside a merged cell.
    doc = Document()
    table = doc.add_table(rows=1, cols=4)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "Merged"
    table.cell(0, 2).text = "2001"
    table.cell(0, 3).text = "2001"

    row = extract_table_metadata(table, idx="table_0")["data"][0]

    assert [c["text"] for c in row] == ["Merged", "2001", "2001"]
    assert [(c["grid_col"], c["grid_span"]) for c in row] == [(0, 2), (2, 1), (3, 1)]


def test_extract_table_metadata_vertical_merge_still_repeats_down_rows():
    # python-docx hands back the top cell's <w:tc> for a continuation row, so
    # it repeats down the rows; only same-row gridSpan repeats are collapsed.
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    top = table.cell(0, 0)
    top.text = "Spans down"
    top.merge(table.cell(1, 0))
    table.cell(0, 1).text = "r0"
    table.cell(1, 1).text = "r1"

    data = extract_table_metadata(table, idx="table_0")["data"]

    assert [c["text"] for c in data[0]] == ["Spans down", "r0"]
    assert [c["text"] for c in data[1]] == ["Spans down", "r1"]


def test_extract_table_metadata_falls_back_to_itertext_and_lets_its_errors_propagate(monkeypatch):
    # Reproduces the "cell.text returns empty for malformed/complex XML"
    # scenario named in the source comment. get_cell_text only walks
    # cell.paragraphs, so text sitting directly under <w:tc> (outside any
    # <w:p>) is invisible to it -- cell_text starts "" and itertext() over
    # the whole cell element recovers it.
    from docx.oxml.table import CT_Tc

    doc = Document()
    table = doc.add_table(rows=1, cols=1)
    cell = table.rows[0].cells[0]
    cell._tc.append(
        parse_xml(f'<w:hiddenMarker {nsdecls("w")}>HIDDEN_TEXT</w:hiddenMarker>')
    )
    assert get_cell_text(cell) == ""  # confirm the primary walk sees nothing

    assert extract_table_metadata(table, idx="table_0")["data"][0][0]["text"] == "HIDDEN_TEXT"

    # #611: a failure inside the fallback is a bug, not an empty cell --
    # it must surface instead of being swallowed by a bare except.
    def boom(self, *args, **kwargs):
        raise RuntimeError("simulated itertext failure")

    monkeypatch.setattr(CT_Tc, "itertext", boom)
    with pytest.raises(RuntimeError, match="simulated itertext failure"):
        extract_table_metadata(table, idx="table_0")


# --------------------------------------------------------------------------
# looks_like_section_header
# --------------------------------------------------------------------------


def test_looks_like_section_header_all_caps_short_line():
    is_header, confidence = looks_like_section_header("PUBLICATIONS")

    assert is_header is True
    assert confidence == 1.0


def test_looks_like_section_header_multi_line_text_is_judged_by_its_first_line():
    # A table cell whose first line is the header and whose later lines are
    # entry text: only the first line is scored, so the citation-shaped
    # remainder (et al., a year in parentheses) must not reject it.
    is_header, confidence = looks_like_section_header("PUBLICATIONS\nSmith J, et al. Paper (2024).")

    assert (is_header, confidence) == (True, 1.0)


def test_looks_like_section_header_title_case_short_line():
    # "Research Interests" stacks five separate bonuses: keyword (+0.4,
    # matches "research"/"research interests"), title-case <=6 words (+0.2),
    # 1-5 word short-text (+0.1), and 1-2 word known-keyword (+0.2) -- pinned
    # to the exact sum (not just ">= the 0.4 threshold") so a mutant that
    # drops or double-counts any one bonus is caught.
    is_header, confidence = looks_like_section_header("Research Interests")

    assert is_header is True
    assert confidence == pytest.approx(0.9)


def test_looks_like_section_header_keyword_only_at_exact_threshold():
    # A CV keyword ("grants"/"funding") inside a long (>6-word), non-title-case,
    # non-all-caps sentence earns ONLY the +0.4 keyword bonus -- every other
    # bonus's guard (<=6 words, <=5 words, <=2 words, isupper, endswith ':')
    # is false. This lands exactly ON the is_header threshold, so it also
    # pins the ">= 0.4" boundary itself (a ">" mutant would flip this to
    # False while leaving every other test in the file green).
    text = "Grants and funding for the research program done here"
    assert len(text.split()) == 9  # confirms none of the <=N word bonuses apply

    is_header, confidence = looks_like_section_header(text)

    assert (is_header, confidence) == (True, 0.4)


def test_looks_like_section_header_long_sentence_not_header():
    long_sentence = (
        "This is a very long sentence describing a thing that happened "
        "over several years in great and unnecessary detail for a CV entry."
    )
    is_header, confidence = looks_like_section_header(long_sentence)

    assert is_header is False
    assert confidence == 0.0


def test_looks_like_section_header_length_cap_rejects_long_keyword_text():
    # Over the literal 100-char cap, but otherwise scores well past the 0.4
    # threshold on the keyword bonus alone ("research" appears 15 times) --
    # this isolates the length guard as the deciding condition, unlike the
    # existing long_sentence test above, which scores 0.0 for the unrelated
    # reason that it carries no CV keyword at all and would stay under
    # threshold even with the cap removed.
    text = "Research " * 15
    assert len(text.strip()) > 100  # confirms the cap is actually engaged

    is_header, confidence = looks_like_section_header(text)

    assert (is_header, confidence) == (False, 0.0)


def test_looks_like_section_header_date_range_rejected_despite_keyword():
    # "Education 2020-2024" carries a CV keyword ("education") that alone
    # scores well past the 0.4 threshold (keyword +0.4, short-text +0.1,
    # short-known-keyword +0.2 = 0.7), so the date-pattern guard must reject
    # it before any bonus is computed, not merely reduce the score.
    is_header, confidence = looks_like_section_header("Education 2020-2024")

    assert (is_header, confidence) == (False, 0.0)


def test_looks_like_section_header_citation_year_parenthetical_rejected():
    # "Publications (2024)" carries a CV keyword ("publications") that alone
    # scores well past the 0.4 threshold if the citation guard is skipped
    # (keyword +0.4, short-text +0.1, short-known-keyword +0.2 = 0.7 -- the
    # exact score a deleted citation-reject loop would produce), so the
    # "(2024)" citation-year-parenthetical pattern must reject it before any
    # bonus is computed. Distinct from the existing date-RANGE rejection
    # test above, which pins a different regex in the same function (the
    # date_patterns loop, not citation_patterns).
    is_header, confidence = looks_like_section_header("Publications (2024)")

    assert (is_header, confidence) == (False, 0.0)


def test_looks_like_section_header_et_al_citation_rejected_despite_keyword():
    # "et al." is a citation marker, not a header signal -- this text also
    # carries a CV keyword ("research") that alone would score 0.5 with the
    # citation guard skipped (keyword +0.4, short-text +0.1), so the
    # citation_patterns loop must be the deciding condition here, not the
    # date_patterns loop (no year/date substring appears at all in this text).
    is_header, confidence = looks_like_section_header("Smith J, et al. Research")

    assert (is_header, confidence) == (False, 0.0)


def test_looks_like_section_header_numbered_heading_scores_low():
    # "1. Introduction" fails the title-case check (first word starts with
    # a digit, not an uppercase letter) and carries no CV keyword, so it
    # lands well under the 0.4 threshold despite reading like a heading.
    is_header, confidence = looks_like_section_header("1. Introduction")

    assert is_header is False
    assert confidence == 0.1


def test_looks_like_section_header_empty_text():
    assert looks_like_section_header("") == (False, 0.0)


# --------------------------------------------------------------------------
# score_section_header -- per-signal contributions (#404)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected_signals",
    [
        (
            "Research Interests",
            {"keyword": 0.4, "title_case": 0.2, "short": 0.1, "short_keyword": 0.2},
        ),
        (
            "PUBLICATIONS",
            {"keyword": 0.4, "all_caps": 0.3, "title_case": 0.2, "short": 0.1, "short_keyword": 0.2},
        ),
        (
            "Awards:",
            {"keyword": 0.4, "title_case": 0.2, "trailing_colon": 0.1, "short": 0.1, "short_keyword": 0.2},
        ),
        ("Grants and funding for the research program done here", {"keyword": 0.4}),
        ("1. Introduction", {"short": 0.1}),
    ],
)
def test_score_section_header_names_each_signal_that_fired(text, expected_signals):
    score = score_section_header(text)

    assert score.signal_scores == pytest.approx(expected_signals)
    # The tuple API is the same scorer's first two fields, unchanged.
    assert looks_like_section_header(text) == (score.is_header, score.confidence)


def test_score_section_header_contributions_sum_past_the_capped_confidence():
    # "PUBLICATIONS" fires every signal but the colon: 1.2 in contributions,
    # reported as the 1.0 cap -- the per-signal view is what shows by how much.
    score = score_section_header("PUBLICATIONS")

    assert sum(score.signal_scores.values()) == pytest.approx(1.2)
    assert score.confidence == 1.0


def test_score_section_header_confidence_is_the_left_to_right_float_sum():
    # Exact, not approx: Python 3.12+'s compensated sum() gives 0.9 here where
    # the scorer has always given 0.9000000000000001 -- a one-ulp move that
    # a corpus A/B of extract_unified_elements caught on a real table header.
    expected = 0.0
    for weight in (0.4, 0.2, 0.1, 0.2):
        expected += weight

    assert score_section_header("Research Interests").confidence == expected
    assert expected != 0.9


@pytest.mark.parametrize("text", ["", "Education 2020-2024", "Publications (2024)", "Research " * 15])
def test_score_section_header_rejected_line_has_no_signals(text):
    assert score_section_header(text) == (False, 0.0, {})


def test_score_section_header_rejections_do_not_share_a_signal_dict():
    first = score_section_header("")
    first.signal_scores["keyword"] = 0.4

    assert score_section_header("").signal_scores == {}


# --------------------------------------------------------------------------
# get_table_first_cell_text
# --------------------------------------------------------------------------


def test_get_table_first_cell_text_plain():
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "First Cell"

    assert get_table_first_cell_text(table) == "First Cell"


def test_get_table_first_cell_text_no_rows():
    doc = Document()
    table = doc.add_table(rows=0, cols=0)

    assert get_table_first_cell_text(table) == ""


def test_get_table_first_cell_text_row_with_no_cells():
    from docx.oxml.ns import qn

    doc = Document()
    table = doc.add_table(rows=1, cols=1)
    tr = table.rows[0]._tr
    for tc in list(tr.findall(qn("w:tc"))):
        tr.remove(tc)

    assert get_table_first_cell_text(table) == ""


def test_get_table_first_cell_text_falls_back_to_itertext():
    # Same "hidden text outside any <w:p>" shape as the extract_table_metadata
    # fallback test: get_cell_text sees nothing, itertext() over the whole
    # cell element recovers it.
    doc = Document()
    table = doc.add_table(rows=1, cols=1)
    cell = table.rows[0].cells[0]
    cell._element.append(
        parse_xml(f'<w:hiddenMarker {nsdecls("w")}>HIDDEN_FIRST_CELL</w:hiddenMarker>')
    )

    assert get_table_first_cell_text(table) == "HIDDEN_FIRST_CELL"


# --------------------------------------------------------------------------
# flatten_table_to_text
# --------------------------------------------------------------------------


_FLATTEN_TABLE_DATA = {
    "data": [
        [{"text": "Header"}, {"text": ""}],
        [{"text": "Row1A"}, {"text": "Row1B"}],
        [{"text": ""}, {"text": "   "}],
        [{"text": "Row3A"}, {"text": ""}],
    ]
}


def test_flatten_table_to_text_skip_first_row_false():
    out = flatten_table_to_text(_FLATTEN_TABLE_DATA, skip_first_row=False)

    assert out == "Header\nRow1A\tRow1B\nRow3A"


def test_flatten_table_to_text_skip_first_row_true():
    out = flatten_table_to_text(_FLATTEN_TABLE_DATA, skip_first_row=True)

    assert out == "Row1A\tRow1B\nRow3A"


# --------------------------------------------------------------------------
# extract_unified_elements
# --------------------------------------------------------------------------


def _build_unified_fixture_docx(path):
    doc = Document()
    doc.add_paragraph("CURRICULUM VITAE")
    doc.add_paragraph("")  # empty paragraph, between the intro and the tables

    # Table 1: header-detected (first cell "PUBLICATIONS"), 2 cols so it
    # does NOT hit the single-column-per-row "explode into paragraphs" path.
    t1 = doc.add_table(rows=2, cols=2)
    t1.cell(0, 0).text = "PUBLICATIONS"
    t1.cell(0, 1).text = ""
    t1.cell(1, 0).text = "Smith J. Paper title (2024)."
    t1.cell(1, 1).text = "2024"

    # Table 2: no header-like first cell ("2020" is a bare year, not a
    # header per looks_like_section_header) -> emitted as one "table" element.
    t2 = doc.add_table(rows=2, cols=2)
    t2.cell(0, 0).text = "2020"
    t2.cell(0, 1).text = "Some Award"
    t2.cell(1, 0).text = "2021"
    t2.cell(1, 1).text = "Another Award"

    doc.save(str(path))


def test_extract_unified_elements_orders_types_and_indices(tmp_path):
    docx_path = tmp_path / "unified_fixture.docx"
    _build_unified_fixture_docx(docx_path)

    result = extract_unified_elements(str(docx_path))
    elements = result["elements"]

    unified_idxs = [e["unified_idx"] for e in elements]
    assert unified_idxs == list(range(len(elements)))  # contiguous, document order

    types = [e["type"] for e in elements]
    assert types == ["paragraph", "empty", "table_header", "table_content", "table"]

    assert elements[0]["text"] == "CURRICULUM VITAE"
    assert elements[2]["text"] == "PUBLICATIONS"
    assert "Smith J." in elements[3]["text"]
    assert "2020" in elements[4]["text"] and "Another Award" in elements[4]["text"]

    meta = result["meta"]
    assert meta["num_elements"] == len(elements)
    assert meta["num_paragraphs"] == 1
    assert meta["num_tables"] == 2
    assert meta["num_table_headers"] == 1
    assert meta["num_empty"] == 1


def test_extract_unified_elements_no_header_table_splits_merged_cells(tmp_path):
    # A table with no header-like first cell is emitted as one "table"
    # element -- but each row still goes through split_merged_cells_in_row
    # first, so a double-newline cell beside an aligned two-line cell
    # becomes two rows in the element's text, not one row with embedded
    # newlines.
    doc = Document()
    t = doc.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "MBA\n\nBS"
    t.cell(0, 1).text = "1998\n2005"
    t.cell(1, 0).text = "2021"
    t.cell(1, 1).text = "Another Award"
    docx_path = tmp_path / "no_header_merged.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]

    assert [e["type"] for e in elements] == ["table"]
    assert elements[0]["rows"] == 3
    assert elements[0]["text"] == "MBA | 1998\nBS | 2005\n2021 | Another Award"


def test_extract_unified_elements_single_column_table_explodes_to_paragraphs(tmp_path):
    # Documented in the source (#208): a single-column table is a layout
    # box, not tabular data, so every non-empty cell paragraph becomes its
    # own "paragraph" element rather than a "table"/"table_header" element.
    doc = Document()
    table = doc.add_table(rows=1, cols=1)
    cell = table.rows[0].cells[0]
    cell.paragraphs[0].add_run("First line")
    cell.add_paragraph("Second line")
    docx_path = tmp_path / "single_col.docx"
    doc.save(str(docx_path))

    result = extract_unified_elements(str(docx_path))

    types = [e["type"] for e in result["elements"]]
    assert types == ["paragraph", "paragraph"]
    texts = [e["text"] for e in result["elements"]]
    assert texts == ["First line", "Second line"]
    assert result["meta"]["num_tables"] == 1
    assert result["meta"]["num_paragraphs"] == 2


def test_extract_unified_elements_para_idx_is_a_doc_paragraphs_position_after_a_layout_table(tmp_path):
    # #609: exploded cell paragraphs used to advance para_idx, so every
    # body paragraph after a single-column table pointed past its own
    # doc.paragraphs slot. They now carry None, and body para_idx stays aligned.
    doc = Document()
    doc.add_paragraph("Before")
    cell = doc.add_table(rows=1, cols=1).rows[0].cells[0]
    cell.paragraphs[0].add_run("Cell one")
    cell.add_paragraph("Cell two")
    doc.add_paragraph("After")
    docx_path = tmp_path / "layout_then_body.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]

    assert [(e["text"], e["para_idx"], e["idx"]) for e in elements] == [
        ("Before", 0, 0), ("Cell one", None, None), ("Cell two", None, None), ("After", 1, 1),
    ]
    assert [e["unified_idx"] for e in elements] == [0, 1, 2, 3]
    paragraphs = Document(str(docx_path)).paragraphs
    assert [paragraphs[e["para_idx"]].text for e in elements if e["para_idx"] is not None] == ["Before", "After"]


def test_extract_unified_elements_single_column_vertical_merge_dedupes_and_skips_empty(tmp_path):
    # A vertically-merged single-column table repeats the SAME cell object
    # across rows (like gridSpan repeats it across columns) -- the reader
    # must visit it once (seen_cells), and an empty paragraph inside a cell
    # must be skipped rather than emitted as a blank "paragraph" element.
    doc = Document()
    table = doc.add_table(rows=2, cols=1)
    top = table.cell(0, 0)
    top.paragraphs[0].add_run("Only line")
    top.add_paragraph("")  # empty paragraph inside the cell -> skipped
    bottom = table.cell(1, 0)
    top.merge(bottom)  # vertical merge: row 1's cell object == row 0's
    docx_path = tmp_path / "single_col_vmerge.docx"
    doc.save(str(docx_path))

    result = extract_unified_elements(str(docx_path))

    texts = [e["text"] for e in result["elements"]]
    assert texts == ["Only line"]  # not duplicated, empty paragraph dropped
    assert result["meta"]["num_paragraphs"] == 1


def _build_subheader_fixture_docx(path):
    """One table exercising every sub-header-scanning branch below the
    table's own header row: a header row whose first cell carries substantial
    remaining content after its header line, a row with an embedded \\n\\n
    header inside one cell, an over-80-char plain content row, a row-level
    sub-header (own row, no embedding), and a plain trailing content row."""
    doc = Document()
    table = doc.add_table(rows=5, cols=2)

    header_cell = table.cell(0, 0)
    header_cell.paragraphs[0].text = "K. EXTRAMURAL FUNDING"
    header_cell.add_paragraph(
        "Society of Example Program Directors research award for outstanding contribution."
    )
    table.cell(0, 1).text = "2020"

    embedded_cell = table.cell(1, 0)
    embedded_cell.paragraphs[0].text = "Some free text before section break."
    embedded_cell.add_paragraph("")  # blank paragraph -> the \n\n separator
    embedded_cell.add_paragraph("SUBSECTION HEADER")
    embedded_cell.add_paragraph("Detail line 1")
    embedded_cell.add_paragraph("Detail line 2")
    table.cell(1, 1).text = ""

    table.cell(2, 0).text = "A" * 90  # long single-line cell, no header
    table.cell(2, 1).text = "short"

    table.cell(3, 0).text = "PRESENTATIONS"  # row-level sub-header
    table.cell(3, 1).text = ""

    table.cell(4, 0).text = "Talk one at Conference X"  # plain content row
    table.cell(4, 1).text = "New York"

    doc.save(str(path))


def test_extract_unified_elements_scans_table_rows_for_subheaders(tmp_path):
    docx_path = tmp_path / "subheaders.docx"
    _build_subheader_fixture_docx(docx_path)

    result = extract_unified_elements(str(docx_path))
    elements = result["elements"]

    unified_idxs = [e["unified_idx"] for e in elements]
    assert unified_idxs == list(range(len(elements)))

    header_texts = [e["text"] for e in elements if e["type"] == "table_header"]
    assert header_texts == ["K. EXTRAMURAL FUNDING", "SUBSECTION HEADER", "PRESENTATIONS"]
    assert result["meta"]["num_table_headers"] == 3

    content_texts = [e["text"] for e in elements if e["type"] == "table_content"]
    # Row 0's remaining content is captured under the table-level header.
    assert any("Society of Example" in t for t in content_texts)
    # Row 0 has 2 cells, so the "len(row_0) > 1" pairing branch must fire:
    # the OTHER row-0 cell ("2020") is paired onto the same content row via
    # " | ", not dropped. Pin the exact first content chunk (not just a
    # substring) -- a substring check on "Society of Example" alone
    # is satisfied equally by the else-branch (single-cell synthetic row,
    # which drops "2020" entirely), so it cannot tell the two branches apart.
    assert content_texts[0] == (
        "Society of Example Program Directors research award for "
        "outstanding contribution. | 2020\n"
        "Some free text before section break."
    )
    # The embedded header's own remaining lines and the long over-80-char
    # row both land in accumulated content emitted before "PRESENTATIONS".
    pre_presentations = content_texts[1]
    assert "Detail line 1" in pre_presentations
    assert "A" * 90 in pre_presentations
    # The final plain content row is flushed after the last header.
    assert any("Talk one at Conference X" in t and "New York" in t for t in content_texts)


def test_extract_unified_elements_table_headers_carry_signal_scores(tmp_path):
    # #404: each table_header -- row 0, embedded, and row-level sub-header --
    # carries its scorer's per-signal contributions beside header_confidence.
    docx_path = tmp_path / "subheaders.docx"
    _build_subheader_fixture_docx(docx_path)

    elements = extract_unified_elements(str(docx_path))["elements"]
    headers = {e["style"]: e for e in elements if e["type"] == "table_header"}

    assert headers["TableHeader"]["header_signal_scores"] == pytest.approx(
        {"keyword": 0.4, "all_caps": 0.3, "title_case": 0.2, "short": 0.1}
    )
    assert headers["EmbeddedHeader"]["header_signal_scores"] == pytest.approx(
        {"all_caps": 0.3, "title_case": 0.2, "short": 0.1}
    )
    assert headers["EmbeddedHeader"]["header_confidence"] == pytest.approx(0.6)
    assert headers["TableSubHeader"]["header_signal_scores"] == pytest.approx(
        {"keyword": 0.4, "all_caps": 0.3, "title_case": 0.2, "short": 0.1, "short_keyword": 0.2}
    )


# --------------------------------------------------------------------------
# extract_unified_elements -- pre-LLM DOB/SSN value scrub (#847)
# --------------------------------------------------------------------------


def test_extract_unified_elements_scrubs_dob_and_ssn_values(tmp_path):
    # Positive cases, all SYNTHETIC: a colon DOB, a colonless DOB, an SSN,
    # and a DOB label+value that sits inside a single table cell -- every
    # one keeps its label text and only the value is replaced.
    doc = Document()
    doc.add_paragraph("Date of Birth: 01/02/1970")
    doc.add_paragraph("Born on 05/06/1975 in Example City")
    doc.add_paragraph("SSN: 123-45-6789")
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Date of Birth: 03/04/1980"
    docx_path = tmp_path / "pre_llm_scrub_positive.docx"
    doc.save(str(docx_path))

    result = extract_unified_elements(str(docx_path))
    elements = result["elements"]

    texts = [e["text"] for e in elements]
    assert texts == [
        "Date of Birth: [withheld]",
        "Born on [withheld] in Example City",
        "SSN: [withheld]",
        "Date of Birth: [withheld]",
    ]
    # No value digit survives in any scrubbed element.
    for t in texts:
        assert not any(c.isdigit() for c in t)


def test_extract_unified_elements_scrubs_dob_and_ssn_in_table_cells(tmp_path):
    # Round 2 (#847): a 3-COLUMN table, unlike the single-column table
    # above (which the extractor EXPLODES into paragraph elements, never
    # exercising the "data" cell loop at all -- the earlier, single-column
    # fixture made the "skip table cells" mutant survive). This fixture
    # asserts on `element["data"]` cell text directly, which is what
    # stage 2 actually reads (`cell.get("text")`), plus a label-cell /
    # value-cell pair on its own row.
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).text = "Note"
    table.cell(0, 1).text = "SSN: 123-45-6789"
    table.cell(0, 2).text = "Other"
    table.cell(1, 0).text = "Date of Birth:"
    table.cell(1, 1).text = "01/02/1970"
    table.cell(1, 2).text = "Unrelated"
    docx_path = tmp_path / "pre_llm_scrub_table_cells.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]
    table_elements = [e for e in elements if e.get("data")]
    assert table_elements, "fixture must produce at least one element with cell data"

    all_cell_texts = [
        cell.get("text", "") if isinstance(cell, dict) else str(cell)
        for el in table_elements
        for row in el["data"]
        for cell in row
    ]
    assert "Note" in all_cell_texts
    assert "Other" in all_cell_texts
    assert "Unrelated" in all_cell_texts
    assert "SSN: [withheld]" in all_cell_texts
    assert "Date of Birth:" in all_cell_texts
    assert "[withheld]" in all_cell_texts
    # No raw value survives anywhere in the cell data.
    assert not any("123-45-6789" in t or "01/02/1970" in t for t in all_cell_texts)


def test_extract_unified_elements_pre_llm_scrub_leaves_other_text_untouched(tmp_path):
    # Negative cases: nothing that merely LOOKS numeric or date-adjacent,
    # without a DOB/SSN label or shape, is touched -- and element count and
    # every non-matching element's text are unchanged.
    doc = Document()
    doc.add_paragraph("Publications:")
    doc.add_paragraph("Smith J. Date: 2015. A study of examples.")
    doc.add_paragraph("Grant number R01-CA123456 funded 1999.")
    doc.add_paragraph("Reference number 123456789 on file.")
    docx_path = tmp_path / "pre_llm_scrub_negative.docx"
    doc.save(str(docx_path))

    result = extract_unified_elements(str(docx_path))
    texts = [e["text"] for e in result["elements"]]

    assert texts == [
        "Publications:",
        "Smith J. Date: 2015. A study of examples.",
        "Grant number R01-CA123456 funded 1999.",
        "Reference number 123456789 on file.",
    ]
    assert result["meta"]["num_elements"] == 4


def test_extract_unified_elements_pre_llm_scrub_element_count_unchanged(tmp_path):
    # Scrubbing a value must never add or remove an element -- stage 2's
    # element indices depend on the count and order staying identical.
    docx_path = tmp_path / "unified_fixture_for_count.docx"
    _build_unified_fixture_docx(docx_path)
    baseline_count = len(extract_unified_elements(str(docx_path))["elements"])

    doc = Document(str(docx_path))
    doc.add_paragraph("Date of Birth: 01/02/1970")
    doc.add_paragraph("SSN: 123-45-6789")
    doc.save(str(docx_path))

    result = extract_unified_elements(str(docx_path))
    assert len(result["elements"]) == baseline_count + 2
    assert [e["unified_idx"] for e in result["elements"]] == list(
        range(len(result["elements"]))
    )


def test_extract_unified_elements_pre_llm_scrub_is_idempotent(tmp_path):
    # An already-scrubbed value (e.g. a doc round-tripped through a prior
    # run) has no digits left to find, so a second extraction is a no-op.
    doc = Document()
    doc.add_paragraph("Date of Birth: [withheld]")
    docx_path = tmp_path / "already_scrubbed.docx"
    doc.save(str(docx_path))

    result = extract_unified_elements(str(docx_path))
    assert result["elements"][0]["text"] == "Date of Birth: [withheld]"


def _table_cell_texts(path):
    elements = extract_unified_elements(str(path))["elements"]
    return [
        cell.get("text", "")
        for el in elements
        if el.get("data")
        for row in el["data"]
        for cell in row
    ]


def test_scrub_cell_below_label_when_the_label_row_merges_a_cell(tmp_path):
    # #1229: the label row merges its first two columns, the value row does
    # not. The value sits in layout column 2, which is list index 1 in the
    # label row once the merged cell is emitted once.
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "Name"
    table.cell(0, 2).text = "Date of Birth:"
    table.cell(1, 0).text = "a"
    table.cell(1, 1).text = "b"
    table.cell(1, 2).text = "01/02/1970"
    docx_path = tmp_path / "label_row_merged.docx"
    doc.save(str(docx_path))

    texts = _table_cell_texts(docx_path)

    assert "01/02/1970" not in " ".join(texts)
    assert "a" in texts and "b" in texts


def test_scrub_cell_below_label_when_the_value_row_merges_a_cell(tmp_path):
    # #1229: the value row merges its first two columns; the label sits in
    # layout column 2 of an unmerged row.
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).text = "a"
    table.cell(0, 1).text = "b"
    table.cell(0, 2).text = "Date of Birth:"
    table.cell(1, 0).merge(table.cell(1, 1)).text = "Name"
    table.cell(1, 2).text = "01/02/1970"
    docx_path = tmp_path / "value_row_merged.docx"
    doc.save(str(docx_path))

    texts = _table_cell_texts(docx_path)

    assert "01/02/1970" not in " ".join(texts)
    assert "Name" in texts


def test_scrub_cell_below_label_reaches_a_merged_cell_spanning_the_label_column(
    tmp_path,
):
    # A value cell that merges across the label's column is still "below" it.
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).text = "a"
    table.cell(0, 1).text = "Date of Birth:"
    table.cell(0, 2).text = "b"
    table.cell(1, 0).merge(table.cell(1, 1)).text = "01/02/1970"
    table.cell(1, 2).text = "c"
    docx_path = tmp_path / "value_spans_label_col.docx"
    doc.save(str(docx_path))

    assert "01/02/1970" not in " ".join(_table_cell_texts(docx_path))


def test_scrub_cell_below_a_merged_label_reaches_its_second_column(tmp_path):
    # The label cell itself spans layout columns 1-2; the value sits under
    # the second of them.
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).text = "Name"
    table.cell(0, 1).merge(table.cell(0, 2)).text = "Date of Birth:"
    table.cell(1, 0).text = "Doe J"
    table.cell(1, 1).text = ""
    table.cell(1, 2).text = "01/02/1970"
    docx_path = tmp_path / "label_merged.docx"
    doc.save(str(docx_path))

    assert "01/02/1970" not in " ".join(_table_cell_texts(docx_path))


def test_scrub_cell_below_survives_a_split_value_row(tmp_path):
    # The value row is split into several rows (aligned multi-line cells);
    # the split cells must keep their layout column so the value is found.
    doc = Document()
    table = doc.add_table(rows=2, cols=4)
    for i, text in enumerate(["a", "b", "Date of Birth:", "c"]):
        table.cell(0, i).text = text
    table.cell(1, 0).merge(table.cell(1, 1)).text = "x1\nx2\nx3"
    table.cell(1, 2).text = "01/02/1970\ny2\ny3"
    table.cell(1, 3).text = "z"
    docx_path = tmp_path / "value_row_split.docx"
    doc.save(str(docx_path))

    assert "01/02/1970" not in " ".join(_table_cell_texts(docx_path))


def test_extract_unified_elements_scrubs_dob_in_the_cell_below_a_label(tmp_path):
    # Round 3 (#847 residual): a two-row FORM table -- a label row, its
    # value directly BELOW it in the same column, not beside it in the
    # same row. Two columns (not one), so the table is NOT exploded into
    # paragraph elements and this actually exercises `data`'s row grid.
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Date of Birth:"
    table.cell(0, 1).text = "Note"
    table.cell(1, 0).text = "01/02/1970"
    table.cell(1, 1).text = "Unrelated"
    docx_path = tmp_path / "pre_llm_scrub_cell_below.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]
    table_elements = [e for e in elements if e.get("data")]
    all_cell_texts = [
        cell.get("text", "") if isinstance(cell, dict) else str(cell)
        for el in table_elements
        for row in el["data"]
        for cell in row
    ]
    assert "Date of Birth:" in all_cell_texts
    assert "Note" in all_cell_texts
    assert "Unrelated" in all_cell_texts
    assert "[withheld]" in all_cell_texts
    assert not any("01/02/1970" in t for t in all_cell_texts)


def test_extract_unified_elements_leaves_the_cell_below_a_non_dob_label_alone(tmp_path):
    # Negative control: the label row's OWN value is not a bare label ("Note"
    # has no colon), so `pre_llm_bare_label_category` never fires and the
    # cell below is untouched -- an ordinary two-row table is not affected.
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Note"
    table.cell(0, 1).text = "Year"
    table.cell(1, 0).text = "See below"
    table.cell(1, 1).text = "1970"
    docx_path = tmp_path / "pre_llm_scrub_cell_below_negative.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]
    all_cell_texts = [
        cell.get("text", "") if isinstance(cell, dict) else str(cell)
        for el in elements if el.get("data")
        for row in el["data"]
        for cell in row
    ]
    assert "1970" in all_cell_texts


def test_extract_unified_elements_scrubs_dob_in_the_next_paragraph(tmp_path):
    # Round 3 (#847 residual): a label-only paragraph ("Date of Birth:")
    # with its value as the NEXT paragraph in the unified stream, not on
    # the same line -- `redact_pre_llm_values`'s in-text lookahead cannot
    # see across a paragraph boundary, only within one string.
    doc = Document()
    doc.add_paragraph("Date of Birth:")
    doc.add_paragraph("01/02/1970")
    doc.add_paragraph("SSN:")
    doc.add_paragraph("123-45-6789")
    docx_path = tmp_path / "pre_llm_scrub_next_paragraph.docx"
    doc.save(str(docx_path))

    texts = [e["text"] for e in extract_unified_elements(str(docx_path))["elements"]]
    assert texts == [
        "Date of Birth:",
        "[withheld]",
        "SSN:",
        "[withheld]",
    ]


def test_extract_unified_elements_leaves_the_next_paragraph_alone_when_label_has_no_colon(tmp_path):
    # Negative control: "Education" is not a bare DOB/SSN label (no colon,
    # no match), so the following paragraph -- which happens to start with
    # a year -- is left untouched.
    doc = Document()
    doc.add_paragraph("Education")
    doc.add_paragraph("2010 - MD, Example University")
    docx_path = tmp_path / "pre_llm_scrub_next_paragraph_negative.docx"
    doc.save(str(docx_path))

    texts = [e["text"] for e in extract_unified_elements(str(docx_path))["elements"]]
    assert texts == ["Education", "2010 - MD, Example University"]


def test_extract_unified_elements_next_paragraph_scrub_element_count_unchanged(tmp_path):
    docx_path = tmp_path / "unified_fixture_for_count_next_para.docx"
    _build_unified_fixture_docx(docx_path)
    baseline_count = len(extract_unified_elements(str(docx_path))["elements"])

    doc = Document(str(docx_path))
    doc.add_paragraph("Date of Birth:")
    doc.add_paragraph("01/02/1970")
    doc.save(str(docx_path))

    result = extract_unified_elements(str(docx_path))
    assert len(result["elements"]) == baseline_count + 2
    assert [e["unified_idx"] for e in result["elements"]] == list(
        range(len(result["elements"]))
    )


def test_extract_text_from_docx_carries_the_pre_llm_scrub(tmp_path):
    # Stage 1a's chunk builder reads extract_text_from_docx, which wraps
    # extract_unified_elements -- confirm the scrub survives that wrapper,
    # since it is one of stage 1a/1b/2's three callers (#847 scout Q1).
    try:
        from unified_pipeline.segmentation.chunked_chat_hierarchy_extractor import (
            extract_text_from_docx,
        )
    except ImportError:
        pytest.skip("chunked_chat_hierarchy_extractor not importable in this env")

    doc = Document()
    doc.add_paragraph("Date of Birth: 01/02/1970")
    docx_path = tmp_path / "stage1a_scrub.docx"
    doc.save(str(docx_path))

    lines = extract_text_from_docx(str(docx_path))
    assert lines == ["Date of Birth: [withheld]"]


def test_extract_text_from_docx_carries_the_cell_below_scrub(tmp_path):
    # Reader-level regression (#847 residual round 4): a two-row FORM
    # table's pre-LLM scrub (_scrub_pre_llm_pii_column) used to update only
    # the below-cell's OWN `data["text"]`, never the table element's
    # pre-flattened `text` field -- the field stage 1a's chunk builder
    # (extract_text_from_docx, wrapping extract_unified_elements) actually
    # reads. The raw DOB survived here even though `data` was clean.
    try:
        from unified_pipeline.segmentation.chunked_chat_hierarchy_extractor import (
            extract_text_from_docx,
        )
    except ImportError:
        pytest.skip("chunked_chat_hierarchy_extractor not importable in this env")

    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Date of Birth:"
    table.cell(0, 1).text = "Note"
    table.cell(1, 0).text = "01/02/1970"
    table.cell(1, 1).text = "Unrelated"
    docx_path = tmp_path / "stage1a_scrub_cell_below.docx"
    doc.save(str(docx_path))

    lines = extract_text_from_docx(str(docx_path))
    assert len(lines) == 1
    assert "01/02/1970" not in lines[0]
    assert "[withheld]" in lines[0]
    # ...and the same element's per-cell `data` (get_element_text's reader).
    table_element = next(e for e in extract_unified_elements(str(docx_path))["elements"] if e.get("data"))
    assert not any("01/02/1970" in c["text"] for row in table_element["data"] for c in row)


def test_extract_unified_elements_scrubs_every_child_date_under_a_children_label(tmp_path):
    # #847 residual round 4: redact_pre_llm_values used to take only the
    # FIRST value match inside a label's span -- a "Children:" line naming
    # more than one child's date left every date after the first one
    # reaching the LLM unscrubbed.
    doc = Document()
    doc.add_paragraph("Children: Ann (01/02/2010), Bob (03/04/2012), Cy (05/06/2014)")
    docx_path = tmp_path / "pre_llm_scrub_multiple_children.docx"
    doc.save(str(docx_path))

    texts = [e["text"] for e in extract_unified_elements(str(docx_path))["elements"]]
    assert texts == ["Children: Ann ([withheld]), Bob ([withheld]), Cy ([withheld])"]


def test_extract_unified_elements_cell_below_scrub_skips_a_row_already_resolved(tmp_path):
    # Negative control (#847 residual round 4): the label's OWN row already
    # carries its value beside it ("Date of Birth:" | "01/02/1970"), so
    # `_scrub_pre_llm_pii_row` already withholds it same-row. The row BELOW
    # is an unrelated field ("Appointed 2001") and must be left alone --
    # without the same-row guard this used to become "Appointed [withheld]".
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Date of Birth:"
    table.cell(0, 1).text = "01/02/1970"
    table.cell(1, 0).text = "Appointed 2001"
    table.cell(1, 1).text = "Note"
    docx_path = tmp_path / "pre_llm_scrub_cell_below_row_resolved.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]
    all_cell_texts = [
        cell.get("text", "") if isinstance(cell, dict) else str(cell)
        for el in elements if el.get("data")
        for row in el["data"]
        for cell in row
    ]
    assert "Appointed 2001" in all_cell_texts


def test_extract_unified_elements_cell_below_scrub_skips_a_row_already_resolved_full_date(tmp_path):
    # Same negative control as above, but the cell below OPENS with a whole
    # date ("03/04/1999"), so the cross-boundary shape check alone would
    # take it; only the same-row-resolved guard blocks it.
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Date of Birth:"
    table.cell(0, 1).text = "01/02/1970"
    table.cell(1, 0).text = "03/04/1999"
    table.cell(1, 1).text = "Note"
    docx_path = tmp_path / "pre_llm_scrub_cell_below_row_resolved_full_date.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]
    all_cell_texts = [
        cell.get("text", "") if isinstance(cell, dict) else str(cell)
        for el in elements if el.get("data")
        for row in el["data"]
        for cell in row
    ]
    assert "03/04/1999" in all_cell_texts


def test_extract_unified_elements_next_paragraph_scrub_leaves_an_unrelated_year_range_alone(tmp_path):
    # Negative control (#847 residual round 4): a blank "Date of Birth:"
    # label paragraph followed by an unrelated education line starting
    # with a bare year -- the bare-year fallback in the DOB value shape
    # must not fire at this lower-confidence, cross-paragraph position
    # (it used to turn "1990-1994 BA, Example College" into
    # "[withheld]-1994 BA, Example College").
    doc = Document()
    doc.add_paragraph("Date of Birth:")
    doc.add_paragraph("1990-1994 BA, Example College")
    docx_path = tmp_path / "pre_llm_scrub_next_paragraph_year_range.docx"
    doc.save(str(docx_path))

    texts = [e["text"] for e in extract_unified_elements(str(docx_path))["elements"]]
    assert texts == ["Date of Birth:", "1990-1994 BA, Example College"]


def test_extract_unified_elements_cell_below_scrub_leaves_a_bare_year_alone(tmp_path):
    # Negative control (#847 residual round 4): the label's own row has NO
    # value beside it (so the same-row-resolved guard does not apply), and
    # the cell below is a BARE year, not a whole date -- the cell-below
    # scrub must require a full date at this cross-boundary position, same
    # as the next-paragraph case above.
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Date of Birth:"
    table.cell(0, 1).text = "Note"
    table.cell(1, 0).text = "2001"
    table.cell(1, 1).text = "Unrelated"
    docx_path = tmp_path / "pre_llm_scrub_cell_below_bare_year.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]
    all_cell_texts = [
        cell.get("text", "") if isinstance(cell, dict) else str(cell)
        for el in elements if el.get("data")
        for row in el["data"]
        for cell in row
    ]
    assert "2001" in all_cell_texts


# --------------------------------------------------------------------------
# extract_docx_structure
# --------------------------------------------------------------------------


def test_extract_docx_structure_top_level_shape(tmp_path):
    doc = Document()
    doc.add_paragraph("Intro paragraph")
    doc.add_paragraph("")
    doc.add_table(rows=1, cols=2)
    docx_path = tmp_path / "structure_fixture.docx"
    doc.save(str(docx_path))

    struct = extract_docx_structure(str(docx_path))

    assert set(struct.keys()) == {"doc_path", "elements", "meta"}
    assert struct["doc_path"] == str(docx_path)
    assert set(struct["meta"].keys()) == {
        "num_elements", "num_paragraphs", "num_tables", "num_empty",
    }
    assert struct["meta"] == {
        "num_elements": 3, "num_paragraphs": 1, "num_tables": 1, "num_empty": 1,
    }
    # Table idx is namespaced by body-wide position ("table_2": two
    # paragraphs consumed idx 0 and 1 first), distinct from table_index.
    table_elem = struct["elements"][2]
    assert table_elem["idx"] == "table_2"
    assert table_elem["table_index"] == 0
    assert table_elem["type"] == "table"


# --------------------------------------------------------------------------
# normalize_style_name
# --------------------------------------------------------------------------


def test_normalize_style_name_heading_level():
    assert normalize_style_name("Heading 2") == {
        "role": "heading", "level": 2, "original": "Heading 2",
    }


def test_normalize_style_name_title_defaults_to_level_1():
    assert normalize_style_name("Title") == {
        "role": "heading", "level": 1, "original": "Title",
    }


def test_normalize_style_name_list_and_bullet():
    assert normalize_style_name("List Bullet") == {
        "role": "list", "original": "List Bullet",
    }


def test_normalize_style_name_bullet_only_keyword():
    # Isolates the "'bullet' in style_lower" alternative from "'list' in
    # style_lower" -- this style name has no substring "list" at all, unlike
    # the "List Bullet" fixture above which satisfies both keywords at once
    # and so cannot tell them apart.
    assert normalize_style_name("Bullet") == {"role": "list", "original": "Bullet"}


def test_normalize_style_name_normal():
    assert normalize_style_name("Normal") == {"role": "normal", "original": "Normal"}


def test_normalize_style_name_unknown_is_custom():
    assert normalize_style_name("SomeExoticStyle") == {
        "role": "custom", "original": "SomeExoticStyle",
    }


# --------------------------------------------------------------------------
# create_simplified_layout_json
# --------------------------------------------------------------------------


def _simplified_fixture_structure():
    return {
        "elements": [
            {
                "idx": 0, "type": "paragraph", "text": "Section Heading",
                "style": "Heading 1", "list_level": None, "bold": False,
                "indent_left": 0.0,
            },
            {"idx": 1, "type": "empty", "text": "", "is_empty": True},
            {
                "idx": 2, "type": "paragraph", "text": "Bold indented text",
                "style": "Normal", "list_level": 2, "bold": True,
                "indent_left": 0.5,
            },
            {
                "idx": 3, "type": "table", "rows": 2, "cols": 2,
                "data": [
                    [{"text": "R0C0"}, {"text": "R0C1"}],
                    [{"text": "R1C0"}, {"text": "R1C1"}],
                ],
            },
        ]
    }


def test_create_simplified_layout_json_skip_empty_true():
    simplified = create_simplified_layout_json(_simplified_fixture_structure(), skip_empty=True)

    idxs = [e["idx"] for e in simplified]
    assert 1 not in idxs  # the empty paragraph is dropped entirely

    heading = simplified[0]
    assert heading == {"idx": 0, "text": "Section Heading", "role": "heading", "level": 1}

    bold_para = next(e for e in simplified if e["idx"] == 2)
    assert bold_para["role"] == "normal"
    assert bold_para["bold"] is True
    assert bold_para["list_level"] == 2
    assert bold_para["indent"] == 0.5


def test_create_simplified_layout_json_skip_empty_false_keeps_placeholder():
    simplified = create_simplified_layout_json(_simplified_fixture_structure(), skip_empty=False)

    placeholder = next(e for e in simplified if e["idx"] == 1)
    assert placeholder == {"idx": 1, "type": "empty"}


def test_create_simplified_layout_json_table_preview_is_first_row():
    simplified = create_simplified_layout_json(_simplified_fixture_structure(), skip_empty=True)

    table_elem = next(e for e in simplified if e["idx"] == 3)
    assert table_elem["type"] == "table"
    assert table_elem["rows"] == 2
    assert table_elem["cols"] == 2
    assert table_elem["preview"] == [{"text": "R0C0"}, {"text": "R0C1"}]


def test_create_simplified_layout_json_raises_on_an_unhandled_element_type():
    # #614: a type it has no branch for used to be dropped with no trace.
    structure = {"elements": [{"idx": 0, "type": "table_content", "text": "Row"}]}
    with pytest.raises(ValueError, match="table_content"):
        create_simplified_layout_json(structure)


def _reader_view(docx_path):
    """(element text, per-cell data) for every element, plus the
    extract_text_from_docx lines -- both fields an LLM reader can see."""
    from unified_pipeline.segmentation.chunked_chat_hierarchy_extractor import (
        extract_text_from_docx,
    )
    elements = extract_unified_elements(str(docx_path))["elements"]
    view = [(e.get("text", ""), [[c.get("text", "") for c in row] for row in e.get("data") or []])
            for e in elements]
    return view, extract_text_from_docx(str(docx_path))


# #847 residual: a blank "Date of Birth:" label never reaches into a next
# paragraph or cell below that does not OPEN with its value. Each expected
# view is origin/dev's output for the same synthetic docx.
def test_next_paragraph_scrub_leaves_a_labelled_or_prose_date_alone(tmp_path):
    for idx, following in enumerate(
        ["Date of Appointment: 07/01/2005", "Appointed Assistant Professor 07/01/2005"]
    ):
        doc = Document()
        doc.add_paragraph("Date of Birth:")
        doc.add_paragraph(following)
        docx_path = tmp_path / f"next_paragraph_control_{idx}.docx"
        doc.save(str(docx_path))
        assert _reader_view(docx_path) == (
            [("Date of Birth:", []), (following, [])], ["Date of Birth:", following]
        )


@pytest.mark.parametrize("neighbour, below", [
    ("", "Appointed 07/01/2005"),
    ("Rank", "Date of Appointment: 07/01/2005"),
])
def test_cell_below_scrub_leaves_a_labelled_or_prose_date_alone(tmp_path, neighbour, below):
    doc = Document()
    table = doc.add_table(rows=2, cols=2)
    for (r, c), text in {(0, 0): "Date of Birth:", (0, 1): neighbour,
                         (1, 0): below, (1, 1): "Dept"}.items():
        table.cell(r, c).text = text
    docx_path = tmp_path / "cell_below_control.docx"
    doc.save(str(docx_path))
    flat = f"Date of Birth: | {neighbour}".rstrip() + f"\n{below} | Dept"
    assert _reader_view(docx_path) == (
        [(flat, [["Date of Birth:", neighbour], [below, "Dept"]])], [flat]
    )


def test_next_element_scrub_reaches_only_the_first_cell_of_a_table(tmp_path):
    doc = Document()
    doc.add_paragraph("Date of Birth:")
    table = doc.add_table(rows=2, cols=2)
    for (r, c), text in {(0, 0): "Appointed 07/01/2005", (0, 1): "07/01/2005",
                         (1, 0): "08/01/2010", (1, 1): "Promoted"}.items():
        table.cell(r, c).text = text
    docx_path = tmp_path / "next_element_table_control.docx"
    doc.save(str(docx_path))
    flat = "Appointed 07/01/2005 | 07/01/2005\n08/01/2010 | Promoted"
    assert _reader_view(docx_path) == (
        [("Date of Birth:", []),
         (flat, [["Appointed 07/01/2005", "07/01/2005"], ["08/01/2010", "Promoted"]])],
        ["Date of Birth:", flat],
    )


def test_847_label_with_a_year_in_its_parenthetical_scrubs_the_next_paragraph(tmp_path):
    """#847: "Birth Date (as of 2020):" alone in a paragraph is still a bare
    label, and its value in the next paragraph may follow a parenthesis."""
    doc = Document()
    doc.add_paragraph("Birth Date (as of 2020):")
    doc.add_paragraph("(01/02/1970)")
    docx_path = tmp_path / "next_paragraph_parenthetical_label.docx"
    doc.save(str(docx_path))
    label = "Birth Date (as of [withheld]):"
    assert _reader_view(docx_path) == (
        [(label, []), ("([withheld])", [])], [label, "([withheld])"]
    )


def test_847_label_cell_with_a_year_in_its_parenthetical_scrubs_the_next_cell(tmp_path):
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Date of Birth (as of 2020):"
    table.cell(0, 1).text = "01/02/1970"
    docx_path = tmp_path / "next_cell_parenthetical_label.docx"
    doc.save(str(docx_path))
    label = "Date of Birth (as of [withheld]):"
    flat = f"{label} | [withheld]"
    assert _reader_view(docx_path) == ([(flat, [[label, "[withheld]"]])], [flat])


def test_next_element_scrub_takes_a_date_opening_a_table(tmp_path):
    doc = Document()
    doc.add_paragraph("Date of Birth:")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "01/02/1970"
    table.cell(0, 1).text = "03/04/1999"
    docx_path = tmp_path / "next_element_table_positive.docx"
    doc.save(str(docx_path))
    flat = "[withheld] | 03/04/1999"
    assert _reader_view(docx_path) == (
        [("Date of Birth:", []), (flat, [["[withheld]", "03/04/1999"]])], ["Date of Birth:", flat]
    )


# #488: every table element's `text` is built with the same per-row join as the
# stage-2 row entries (join_row_cells), so the #418 whole-table-parent dedup
# finds the parent's lines in those rows.
@pytest.mark.parametrize("header_rows", [
    [],
    [["Honors and Awards", ""]],
    [["Honors and Awards", ""], ["Teaching", ""]],
])
def test_table_element_text_uses_the_stage2_row_join(tmp_path, header_rows):
    body = [["Visiting Program\n- Training course", "Fictional City", "2024 to present"],
            ["Another Entry", "Imaginary Place", "2020 to 2022"]]
    rows = header_rows + body
    doc = Document()
    table = doc.add_table(rows=len(rows), cols=3)
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            table.cell(r, c).text = text
    docx_path = tmp_path / "row_join.docx"
    doc.save(str(docx_path))

    elements = [e for e in extract_unified_elements(str(docx_path))["elements"]
                if e["type"] in ("table", "table_content")]
    joined = "\n".join(e["text"] for e in elements)
    assert "Visiting Program | Fictional City | 2024 to present\n- Training course" in joined
    assert "Another Entry | Imaginary Place | 2020 to 2022" in joined


# --------------------------------------------------------------------------
# Orphan date rows (#259): a date column with more \n\n segments than the
# name column must not leave bare-date rows, and a multi-column row must not
# lose its date cell to the embedded-header branch.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "May 2019", "07/2008 \u2013 06/2013", "October Issue 2025", "October 13, 2016",
    "2024-2025", "08/2025 \u2013 Present", "Sept. 2019", "2020",
])
def test_is_date_only_text_accepts_date_expressions(text):
    assert _is_date_only_text(text)


@pytest.mark.parametrize("text", [
    "Johns Hopkins University, 1991",  # a year inside a name is not a date
    "Award 1991", "May", "no digits here", "",
])
def test_is_date_only_text_rejects_text_with_words_or_no_year(text):
    assert not _is_date_only_text(text)


def test_split_merged_cells_folds_overflow_dates_into_last_named_row():
    row = [
        {"text": "Lecture Alpha\n\nLecture Beta", "row": 1, "col": 0},
        {"text": "May 2019\n\nJune 2019\n\nJuly 2019\n\nAugust 2019", "row": 1, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert len(out) == 2
    assert [c["text"] for c in out[0]] == ["Lecture Alpha", "May 2019"]
    assert [c["text"] for c in out[1]] == [
        "Lecture Beta", "June 2019\nJuly 2019\nAugust 2019",
    ]
    # Metadata of the anchor row survives the fold.
    assert out[1][1]["row"] == 1 and out[1][1]["col"] == 1
    # No row is a date on its own.
    assert all(c["text"] for r in out for c in r[:1])


def test_split_merged_cells_fold_leaves_tail_rows_that_are_not_pure_dates():
    # The overflow row's date-column text ("To be determined") is not a date, so
    # it is a real value and the tail is not folded.
    row = [
        {"text": "Lecture Alpha\n\nLecture Beta", "row": 0, "col": 0},
        {"text": "May 2019\n\nJune 2019\n\nTo be determined", "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert [[c["text"] for c in r] for r in out] == [
        ["Lecture Alpha", "May 2019"],
        ["Lecture Beta", "June 2019"],
        ["", "To be determined"],
    ]


def test_split_merged_cells_fold_keeps_overflow_row_with_a_non_date_cell_separate():
    # 3 columns: the overflow row ['', 'July 2019', 'Room 3'] has a date in cell 1
    # but real text ('Room 3') in cell 2, so it is not date-only and must stay
    # its own row. Folding on "any cell is a date" would merge 'Room 3' into
    # the anchor row.
    row = [
        {"text": "Lecture Alpha\n\nLecture Beta", "row": 0, "col": 0},
        {"text": "May 2019\n\nJune 2019\n\nJuly 2019", "row": 0, "col": 1},
        {"text": "Room 1\n\nRoom 2\n\nRoom 3", "row": 0, "col": 2},
    ]

    out = split_merged_cells_in_row(row)

    assert [[c["text"] for c in r] for r in out] == [
        ["Lecture Alpha", "May 2019", "Room 1"],
        ["Lecture Beta", "June 2019", "Room 2"],
        ["", "July 2019", "Room 3"],
    ]


def test_split_merged_cells_fold_does_not_touch_single_cell_rows():
    # No blank sibling cell -> not an orphan date row, so "MBA" / "1998" stay
    # two rows exactly as before.
    row = [{"text": "MBA\n\n1998", "row": 0, "col": 0}]

    out = split_merged_cells_in_row(row)

    assert [r[0]["text"] for r in out] == ["MBA", "1998"]


def test_split_merged_cells_fold_keeps_role_held_over_two_stints_as_two_rows():
    # #886: a single (unsplit) role cell beside a two-stint date cell is a
    # deliberate continuation row -- its blank cell is not split padding, so the
    # second date is not an orphan and must not be folded into the first.
    row = [
        {"text": "Research Fellow", "row": 0, "col": 0},
        {"text": "2019-2020\n\n2021-2022", "row": 0, "col": 1},
    ]

    out = split_merged_cells_in_row(row)

    assert [[c["text"] for c in r] for r in out] == [
        ["Research Fellow", "2019-2020"], ["", "2021-2022"],
    ]


def test_fold_orphan_date_tail_needs_a_named_row_to_fold_into():
    # Every row is date-only (blank cell 0 is split padding), so there is no
    # anchor row: nothing to fold into, rows are returned as given.
    rows = [
        [{"text": "", "col": 0}, {"text": "2019", "col": 1}],
        [{"text": "", "col": 0}, {"text": "2020", "col": 1}],
    ]

    assert _fold_orphan_date_tail(rows, {0}) == rows


def test_fold_orphan_date_tail_into_an_empty_anchor_cell_adds_no_leading_newline():
    rows = [
        [{"text": "Lecture Alpha", "col": 0}, {"text": "", "col": 1}],
        [{"text": "", "col": 0}, {"text": "2019", "col": 1}],
        [{"text": "", "col": 0}, {"text": "2020", "col": 1}],
    ]

    out = _fold_orphan_date_tail(rows, {0})

    assert out == [[{"text": "Lecture Alpha", "col": 0}, {"text": "2019\n2020", "col": 1}]]


def test_extract_unified_elements_multicolumn_row_with_embedded_header_keeps_dates(tmp_path):
    # Row 1's first cell holds several \n\n-separated activities, one of which
    # ("Clinical Teaching") reads like a section header; its second cell holds the
    # dates. The embedded-header branch used to emit only cell 0 and drop every
    # date; the row must instead fall through to the merged-cell split.
    doc = Document()
    t = doc.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "Didactic Teaching"
    t.cell(0, 1).text = "Dates"
    t.cell(1, 0).text = (
        "Lecturer, Anatomy Course, Example University, Example City\n\n"
        "Clinical Teaching\nWeekly review of cases with residents\n\n"
        "Course Director, Pathology Course, Example Medical Center, Example City"
    )
    t.cell(1, 1).text = "March 2011\n\nJune 2012\n\nOctober 2013"
    docx_path = tmp_path / "embedded_header_multicol.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]

    content = " ".join(e["text"] for e in elements if e["type"] == "table_content")
    for date in ("March 2011", "June 2012", "October 2013"):
        assert date in content
    assert "Lecturer, Anatomy Course" in content
    # Judgement call (#259): a multi-column row no longer takes the embedded-header
    # branch, so the embedded "Clinical Teaching" is NOT emitted as a table_header;
    # it stays as text in a content row. Pinned so a change is deliberate.
    headers = [e["text"] for e in elements if e["type"] == "table_header"]
    assert "Clinical Teaching" not in headers
    assert "Clinical Teaching" in content


def test_extract_unified_elements_single_cell_embedded_header_still_splits(tmp_path):
    # Guard is scoped to multi-column rows: single-content-cell rows keep the
    # embedded-header behaviour (an embedded header becomes a table_header).
    doc = Document()
    t = doc.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "Research Summary"
    t.cell(0, 1).text = ""
    t.cell(1, 0).text = "Some prose about the work.\n\nEducation and Degrees\n2005 BS Example University"
    t.cell(1, 1).text = ""
    docx_path = tmp_path / "embedded_header_single.docx"
    doc.save(str(docx_path))

    elements = extract_unified_elements(str(docx_path))["elements"]

    assert "Education and Degrees" in [e["text"] for e in elements if e["type"] == "table_header"]


# --------------------------------------------------------------------------
# Column-header row flag (#424). All text below is synthetic.
# --------------------------------------------------------------------------


def _two_row_table(header_cells, data_cells):
    doc = Document()
    table = doc.add_table(rows=2, cols=len(header_cells))
    for col, text in enumerate(header_cells):
        table.cell(0, col).text = text
    for col, text in enumerate(data_cells):
        table.cell(1, col).text = text
    return doc, table


def _mark_repeat_header(table, val=None):
    attr = "" if val is None else f' w:val="{val}"'
    tr_pr = table.rows[0]._tr.get_or_add_trPr()
    tr_pr.append(parse_xml(f"<w:tblHeader {nsdecls('w')}{attr}/>"))


def test_column_label_row_is_flagged_as_header_row():
    _, table = _two_row_table(
        ["Title", "Institution/Location", "Dates"], ["Example Role", "Example Org", "Example"]
    )
    assert extract_table_metadata(table, "t")["header_row"] is True


def test_word_repeat_header_row_is_flagged_even_without_label_vocabulary():
    _, table = _two_row_table(["Alpha", "Beta"], ["Gamma", "Delta"])
    assert "header_row" not in extract_table_metadata(table, "t")
    _mark_repeat_header(table)
    assert extract_table_metadata(table, "t")["header_row"] is True


def test_word_repeat_header_switched_off_is_not_a_header_marker():
    _, table = _two_row_table(["Alpha", "Beta"], ["Gamma", "Delta"])
    _mark_repeat_header(table, val="0")
    assert "header_row" not in extract_table_metadata(table, "t")


@pytest.mark.parametrize(
    "header_cells",
    [
        ["Role", "Organization", "Dates 2019"],  # a digit means a record
        ["Name:", "Example"],  # label|value form row: 50% vocabulary, still a value row
        ["Title", ""],  # a single filled cell
        ["Example Person", "Example Lab"],  # no label vocabulary
    ],
)
def test_record_like_row_zero_is_not_flagged(header_cells):
    _, table = _two_row_table(header_cells, ["x"] * len(header_cells))
    assert "header_row" not in extract_table_metadata(table, "t")


def test_two_word_committee_chair_row_zero_is_the_known_false_positive():
    # 50% column-label vocabulary, two filled cells, no digit: flagged. The same
    # residual class #736's appendix filter documents; pinned so a change to
    # the rule is visible.
    _, table = _two_row_table(["Committee", "Chair"], ["x", "y"])
    assert extract_table_metadata(table, "t")["header_row"] is True


def test_one_row_table_is_never_flagged():
    doc = Document()
    table = doc.add_table(rows=1, cols=3)
    for col, text in enumerate(["Title", "Institution", "Dates"]):
        table.cell(0, col).text = text
    assert "header_row" not in extract_table_metadata(table, "t")


def test_unified_no_header_table_keeps_flagged_row_zero_unsplit_and_marked(tmp_path):
    # Row 0 would split on "\n\n" as a data row; flagged, it stays one row at
    # index 0 so stage 2's skip lands on it. The element carries the flag.
    doc = Document()
    t = doc.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "Title\n\nInstitution"
    t.cell(0, 1).text = "Dates\n\nLocation"
    t.cell(1, 0).text = "Example Award"
    t.cell(1, 1).text = "Example Org"
    path = tmp_path / "flagged.docx"
    doc.save(str(path))

    elements = extract_unified_elements(str(path))["elements"]

    assert [e["type"] for e in elements] == ["table"]
    assert elements[0]["header_row"] is True
    assert elements[0]["rows"] == 2
    assert [c["text"] for c in elements[0]["data"][0]] == ["Title\n\nInstitution", "Dates\n\nLocation"]


def test_unified_unflagged_table_element_has_no_header_row_key(tmp_path):
    docx_path = tmp_path / "unified_fixture.docx"
    _build_unified_fixture_docx(docx_path)
    elements = extract_unified_elements(str(docx_path))["elements"]
    assert all("header_row" not in e for e in elements)


def test_main_writes_both_json_files_as_readable_utf8(tmp_path, monkeypatch):
    from unified_pipeline.core import docx_structure_extractor as mod

    doc = Document()
    doc.add_paragraph("José Muñoz")
    docx_path = tmp_path / "cv.docx"
    doc.save(str(docx_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["docx_structure_extractor.py", str(docx_path)])

    mod.main()

    for name in ("cv_structure.json", "cv_layout.json"):
        raw = (tmp_path / name).read_bytes().decode("utf-8")
        assert "José Muñoz" in raw
        assert "\\u00e9" not in raw
        assert json.loads(raw)


# ---------------------------------------------------------------------------
# Tables nested in a table cell (#1231)
# ---------------------------------------------------------------------------

_NESTED_LINES = [f"Nested record {i}: synthetic citation line." for i in (1, 2, 3)]


def _nested_table_docx(tmp_path, outer_cols, host_text="Host paragraph one"):
    """Outer table; its first cell holds host paragraphs around a 3x1 nested table."""
    doc = Document()
    outer = doc.add_table(rows=2, cols=outer_cols)
    cell = outer.cell(0, 0)
    cell.paragraphs[0].text = host_text
    nested = cell.add_table(rows=3, cols=1)
    for i, line in enumerate(_NESTED_LINES):
        nested.cell(i, 0).text = line
    cell.add_paragraph("Host paragraph after")
    outer.cell(1, 0).text = "Trailing outer paragraph."
    path = tmp_path / f"nested_{outer_cols}.docx"
    doc.save(str(path))
    return str(path)


def _element_texts(path):
    out = []
    for el in extract_unified_elements(path)["elements"]:
        out.extend(
            line for line in (el.get("text") or _content_text(el)).split("\n") if line.strip()
        )
    return out


def _content_text(el):
    return "\n".join(c.get("text", "") for row in el.get("rows", []) for c in row)


def test_single_column_layout_table_emits_nested_table_paragraphs_in_order(tmp_path):
    texts = _element_texts(_nested_table_docx(tmp_path, 1))
    assert texts == ["Host paragraph one", *_NESTED_LINES, "Host paragraph after", "Trailing outer paragraph."]


def test_multi_column_table_keeps_nested_table_text_in_document_order(tmp_path):
    path = _nested_table_docx(tmp_path, 2)
    blob = "\n".join(_element_texts(path))
    positions = [blob.index(t) for t in ["Host paragraph one", *_NESTED_LINES, "Host paragraph after"]]
    assert positions == sorted(positions)


def test_multi_column_nested_text_reaches_cell_data_when_first_cell_is_not_a_header(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=1, cols=2)
    cell = outer.cell(0, 0)
    cell.paragraphs[0].text = "Lead-in text for the host cell, 2019 2020."
    nested = cell.add_table(rows=1, cols=1)
    nested.cell(0, 0).text = "Nested only line."
    outer.cell(0, 1).text = "Right cell"
    path = tmp_path / "plain.docx"
    doc.save(str(path))
    data = extract_table_metadata(Document(str(path)).tables[0], "table_0")["data"]
    assert data[0][0]["text"] == "Lead-in text for the host cell, 2019 2020.\nNested only line."


def _nested_only_outer_table(tmp_path):
    """1x2 outer table whose first cell holds only a 2x1 nested table (#1284)."""
    doc = Document()
    outer = doc.add_table(rows=1, cols=2)
    nested = outer.cell(0, 0).add_table(rows=2, cols=1)
    nested.cell(0, 0).text = "Alpha line"
    nested.cell(1, 0).text = "Beta line"
    outer.cell(0, 1).text = "Right cell"
    path = tmp_path / "only.docx"
    doc.save(str(path))
    return Document(str(path)).tables[0]


def test_nested_only_cell_reads_one_line_per_nested_row(tmp_path):
    table = _nested_only_outer_table(tmp_path)
    assert get_cell_text(table.cell(0, 0)).strip() == ""  # no host text of its own
    data = extract_table_metadata(table, "table_0")["data"]
    assert data[0][0]["text"] == "Alpha line\nBeta line"


def test_nested_only_first_cell_reads_one_line_per_nested_row(tmp_path):
    assert get_table_first_cell_text(_nested_only_outer_table(tmp_path)) == "Alpha line\nBeta line"


def test_nested_multi_cell_row_is_one_space_joined_line(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=1, cols=2)
    cell = outer.cell(0, 0)
    cell.paragraphs[0].text = "Host"
    nested = cell.add_table(rows=1, cols=2)
    nested.cell(0, 0).text = "2018"
    nested.cell(0, 1).text = "Example University"
    outer.cell(0, 1).text = "Right"
    path = tmp_path / "wide.docx"
    doc.save(str(path))
    data = extract_table_metadata(Document(str(path)).tables[0], "table_0")["data"]
    assert data[0][0]["text"] == "Host\n2018 Example University"


def test_single_column_nested_vertical_merge_emits_merged_cell_once(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=1, cols=1)
    nested = outer.cell(0, 0).add_table(rows=3, cols=2)
    nested.cell(0, 0).merge(nested.cell(2, 0)).text = "Merged label"
    for i in range(3):
        nested.cell(i, 1).text = f"Value {i}"
    path = tmp_path / "vmerge.docx"
    doc.save(str(path))
    texts = _element_texts(str(path))
    assert texts.count("Merged label") == 1
    assert [t for t in texts if t.startswith("Value")] == ["Value 0", "Value 1", "Value 2"]


def test_single_column_nested_horizontal_merge_and_deep_nesting(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=1, cols=1)
    nested = outer.cell(0, 0).add_table(rows=1, cols=2)
    nested.cell(0, 0).merge(nested.cell(0, 1)).text = "Wide cell"
    inner = nested.cell(0, 0).add_table(rows=1, cols=1)
    inner.cell(0, 0).text = "Doubly nested line"
    path = tmp_path / "deep.docx"
    doc.save(str(path))
    texts = _element_texts(str(path))
    assert texts.count("Wide cell") == 1
    assert texts.count("Doubly nested line") == 1


def test_nested_row_with_horizontal_merge_is_listed_once_per_line(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=1, cols=2)
    cell = outer.cell(0, 0)
    cell.paragraphs[0].text = "Host"
    nested = cell.add_table(rows=1, cols=2)
    nested.cell(0, 0).merge(nested.cell(0, 1)).text = "Spanning text"
    outer.cell(0, 1).text = "Right"
    path = tmp_path / "hmerge.docx"
    doc.save(str(path))
    data = extract_table_metadata(Document(str(path)).tables[0], "table_0")["data"]
    assert data[0][0]["text"] == "Host\nSpanning text"


def test_row_zero_header_cell_hosting_nested_list_keeps_the_list(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=1, cols=2)
    cell = outer.cell(0, 0)
    cell.paragraphs[0].text = "ABSTRACTS"
    nested = cell.add_table(rows=2, cols=1)
    nested.cell(0, 0).text = "Nested abstract entry one, synthetic text that is long enough to count as content here."
    nested.cell(1, 0).text = "Nested abstract entry two, synthetic text that is long enough to count as content here."
    outer.cell(0, 1).text = ""
    path = tmp_path / "hdr.docx"
    doc.save(str(path))
    blob = "\n".join(_element_texts(str(path)))
    assert "Nested abstract entry one" in blob and "Nested abstract entry two" in blob


def test_row_zero_header_after_nested_table_stays_a_table_header(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=2, cols=2)
    cell = outer.cell(0, 0)
    nested = cell.add_table(rows=2, cols=1)
    nested.cell(0, 0).text = "Nested record one, synthetic text that is long enough to count as content here."
    nested.cell(1, 0).text = "Nested record two, synthetic text that is long enough to count as content here."
    cell.paragraphs[-1].text = "PUBLICATIONS"
    outer.cell(1, 0).text = "Trailing outer paragraph."
    path = tmp_path / "hdr_after.docx"
    doc.save(str(path))
    els = extract_unified_elements(str(path))["elements"]
    headers = [e["text"] for e in els if e["type"] == "table_header"]
    assert headers[:1] == ["PUBLICATIONS"]
    blob = "\n".join(_element_texts(str(path)))
    assert "Nested record one" in blob and "Nested record two" in blob


def test_multi_column_doubly_nested_table_text_reaches_cell_data(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=1, cols=2)
    cell = outer.cell(0, 0)
    cell.paragraphs[0].text = "Host text"
    nested = cell.add_table(rows=1, cols=1)
    nested.cell(0, 0).paragraphs[0].text = "Middle line"
    inner = nested.cell(0, 0).add_table(rows=1, cols=1)
    inner.cell(0, 0).text = "Deepest line"
    path = tmp_path / "deep.docx"
    doc.save(str(path))
    data = extract_table_metadata(Document(str(path)).tables[0], "table_0")["data"]
    assert data[0][0]["text"] == "Host text\nMiddle line\nDeepest line"


# --------------------------------------------------------------------------
# body-level content controls (#1656)
# --------------------------------------------------------------------------

#: The 29 records the synthetic content control holds under its heading.
CONTROL_RECORDS = [f"Doe J, Roe K. Synthetic study {i} of example outcomes. J Example. 2001;{i}:1-9."
                   for i in range(1, 30)]
NESTED_RECORDS = ["Nested record one, Example Society, 2003", "Nested record two, Example Society, 2004"]
CONTROL_TABLE = [["2010", "Example Award for synthetic research"],
                 ["2012", "Example Prize for synthetic teaching"]]
#: The body paragraphs of `_content_control_cv`, in document order.
CONTROL_CV_PARAGRAPHS = ["CURRICULUM VITAE", "APPOINTMENTS", "Assistant Professor, Example University, 2001-2005",
                         "PUBLICATIONS", *CONTROL_RECORDS, *NESTED_RECORDS,
                         "PATENTS", "Example patent for a synthetic device, 2015"]


def _w_p(text: str, bold: bool = False) -> str:
    rpr = "<w:rPr><w:b/></w:rPr>" if bold else ""
    return f'<w:p><w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def _w_tbl(rows: list[list[str]]) -> str:
    grid = "".join('<w:gridCol w:w="3000"/>' for _ in rows[0])
    trs = "".join("<w:tr>" + "".join(f"<w:tc>{_w_p(c)}</w:tc>" for c in row) + "</w:tr>" for row in rows)
    return f"<w:tbl><w:tblPr/><w:tblGrid>{grid}</w:tblGrid>{trs}</w:tbl>"


def _w_sdt(inner_xml: str, declare_ns: bool = False) -> str:
    ns = f" {nsdecls('w')}" if declare_ns else ""
    return f"<w:sdt{ns}><w:sdtPr/><w:sdtContent>{inner_xml}</w:sdtContent></w:sdt>"


def _content_control_cv(tmp_path: Path) -> str:
    """A CV whose PUBLICATIONS heading and 29 records sit in one 30-paragraph
    body content control, which also holds a nested control and a table."""
    inner = (_w_p("PUBLICATIONS", bold=True) + "".join(_w_p(r) for r in CONTROL_RECORDS)
             + _w_sdt("".join(_w_p(r) for r in NESTED_RECORDS)) + _w_tbl(CONTROL_TABLE))
    doc = Document()
    for text in CONTROL_CV_PARAGRAPHS[:3]:
        doc.add_paragraph(text)
    patents = doc.add_paragraph("PATENTS")
    doc.add_paragraph(CONTROL_CV_PARAGRAPHS[-1])
    patents._p.addprevious(parse_xml(_w_sdt(inner, declare_ns=True)))
    path = tmp_path / "content_control_cv.docx"
    doc.save(str(path))
    return str(path)


def test_body_content_control_reaches_the_element_stream_in_document_order(tmp_path):
    els = extract_unified_elements(_content_control_cv(tmp_path))["elements"]

    paragraphs = [e["text"] for e in els if e["type"] == "paragraph"]
    assert paragraphs == CONTROL_CV_PARAGRAPHS
    table = next(e for e in els if e.get("table_index") is not None)
    assert [[c["text"] for c in row] for row in table["data"]] == CONTROL_TABLE
    # The table sits where the control put it: after the nested records,
    # before PATENTS.
    assert els.index(table) == CONTROL_CV_PARAGRAPHS.index("PATENTS")
    assert [e["unified_idx"] for e in els] == list(range(len(els)))


def test_para_idx_and_table_index_name_the_paragraphs_and_tables_every_reader_opens(tmp_path):
    """Stage 2's fallback (`doc.paragraphs[i]`) and stage 6's teaching levels
    (`doc.tables[table_index]`) index `open_source_docx`'s document: one
    paragraph order, the extractor's."""
    path = _content_control_cv(tmp_path)
    els = extract_unified_elements(path)["elements"]
    doc = open_source_docx(path)

    assert [p.text for p in doc.paragraphs] == CONTROL_CV_PARAGRAPHS
    para_els = [e for e in els if e.get("para_idx") is not None]
    assert [doc.paragraphs[e["para_idx"]].text for e in para_els] == [e["text"] for e in para_els]
    table = next(e for e in els if e.get("table_index") is not None)
    assert doc.tables[table["table_index"]].cell(0, 1).text == CONTROL_TABLE[0][1]

    structure = extract_docx_structure(path)["elements"]
    assert [e["text"] for e in structure if e["type"] == "paragraph"] == CONTROL_CV_PARAGRAPHS
    assert [e["idx"] for e in structure if e["type"] == "paragraph"] == list(range(len(CONTROL_CV_PARAGRAPHS)))


def test_unwrap_reports_the_body_positions_each_outermost_control_now_holds(tmp_path):
    doc = Document(_content_control_cv(tmp_path))
    spans = unwrap_body_content_controls(doc)
    held = 1 + len(CONTROL_RECORDS) + len(NESTED_RECORDS) + 1   # heading, records, nested, table
    assert spans == [range(3, 3 + held)]
    assert not doc.element.body.findall(f".//{qn('w:sdt')}")
    assert unwrap_body_content_controls(doc) == []


def test_unwrap_leaves_a_document_without_body_content_controls_byte_identical():
    doc = Document()
    doc.add_paragraph("A plain paragraph")
    doc.add_table(rows=1, cols=2).cell(0, 0).text = "cell"
    before = doc.element.body.xml
    assert unwrap_body_content_controls(doc) == []
    assert doc.element.body.xml == before


def test_a_run_level_content_control_is_left_where_it_is():
    """A run-level control sits inside a w:p and `get_paragraph_text` already
    reads it, so the unwrap leaves it in place."""
    doc = Document()
    para = doc.add_paragraph("Name: ")
    para._p.append(parse_xml(f'<w:sdt {nsdecls("w")}><w:sdtContent><w:r><w:t>Example Person</w:t></w:r>'
                             '</w:sdtContent></w:sdt>'))
    before = doc.element.body.xml
    assert unwrap_body_content_controls(doc) == []
    assert doc.element.body.xml == before
    assert get_paragraph_text(doc.paragraphs[0]) == "Name: Example Person"


def _w_tc(inner_xml: str) -> str:
    return f"<w:tc>{inner_xml}</w:tc>"


def _w_tr(cells_xml: str) -> str:
    return f"<w:tr>{cells_xml}</w:tr>"


#: A two-column table holding each table-level content control shape (#1668),
#: as (rows as the XML gives them, rows as stage 1 should read them).
TABLE_CONTROL_ROWS = [
    (_w_tr(_w_tc(_w_p("Year")) + _w_tc(_w_p("Distinction"))), ["Year", "Distinction"]),
    # Cell-wrapping: w:tr > w:sdt > w:sdtContent > w:tc.
    (_w_tr(_w_tc(_w_p("1891")) + _w_sdt(_w_tc(_w_p("Plover Lantern Prize")))),
     ["1891", "Plover Lantern Prize"]),
    # In-cell: w:tc > w:sdt > w:sdtContent > w:p, two paragraphs kept in order.
    (_w_tr(_w_tc(_w_p("1892")) + _w_tc(_w_sdt(_w_p("Quillon Medal") + _w_p("Second line of it"))
                                       + _w_p("After the control"))),
     ["1892", "Quillon Medal\nSecond line of it\nAfter the control"]),
    # Row-wrapping: w:tbl > w:sdt > w:sdtContent > w:tr.
    (_w_sdt(_w_tr(_w_tc(_w_p("1893")) + _w_tc(_w_p("Tamsin Grove Award")))),
     ["1893", "Tamsin Grove Award"]),
    # Nested: a row control holding a row control, and a cell control
    # holding an in-cell control.
    (_w_sdt(_w_sdt(_w_tr(_w_tc(_w_p("1894")) + _w_sdt(_w_tc(_w_sdt(_w_p("Vellum Ring Honour")))))))
     , ["1894", "Vellum Ring Honour"]),
]


def _table_control_doc() -> Document:
    grid = '<w:gridCol w:w="3000"/><w:gridCol w:w="3000"/>'
    rows = "".join(xml for xml, _ in TABLE_CONTROL_ROWS)
    doc = Document()
    doc.add_paragraph("HONORS")
    doc.element.body.insert(1, parse_xml(
        f'<w:tbl {nsdecls("w")}><w:tblPr/><w:tblGrid>{grid}</w:tblGrid>{rows}</w:tbl>'))
    doc.add_paragraph("After the table")
    return doc


def test_table_level_content_controls_are_unwrapped_in_order():
    """Row-wrapping, cell-wrapping and in-cell controls, nested ones
    included, become ordinary rows, cells and cell content (#1668); body
    paragraph and table positions do not move."""
    doc = _table_control_doc()
    assert len(doc.tables[0].rows) == 3          # python-docx skips the wrapped rows
    assert unwrap_body_content_controls(doc) == []
    assert not doc.element.body.findall(f".//{qn('w:sdt')}")
    table = doc.tables[0]
    assert [[c.text for c in row.cells] for row in table.rows] == [cells for _, cells in TABLE_CONTROL_ROWS]
    assert [p.text for p in doc.paragraphs] == ["HONORS", "After the table"]


def test_a_table_level_content_control_inside_a_nested_table_is_unwrapped():
    doc = Document()
    outer = doc.add_table(rows=1, cols=1).cell(0, 0)
    inner = outer.add_table(rows=1, cols=1)
    inner.rows[0]._tr.append(parse_xml(_w_sdt(_w_tc(_w_p("Inner wrapped cell")), declare_ns=True)))
    unwrap_body_content_controls(doc)
    assert [c.text for c in outer.tables[0].rows[0].cells] == ["", "Inner wrapped cell"]


def test_stage_1_reads_every_table_level_content_control(tmp_path):
    path = tmp_path / "table_controls.docx"
    _table_control_doc().save(str(path))
    els = extract_unified_elements(str(path))["elements"]
    table = next(e for e in els if e["type"] == "table")
    assert [[c["text"] for c in row] for row in table["data"]] == [cells for _, cells in TABLE_CONTROL_ROWS]
    assert [e["text"] for e in els if e["type"] == "paragraph"] == ["HONORS", "After the table"]


def test_an_empty_body_content_control_is_dropped_and_holds_no_span():
    doc = Document()
    after = doc.add_paragraph("After")
    after._p.addprevious(parse_xml(f'<w:sdt {nsdecls("w")}><w:sdtPr/></w:sdt>'))
    after._p.addprevious(parse_xml(_w_sdt("", declare_ns=True)))
    assert unwrap_body_content_controls(doc) == []
    assert [p.text for p in doc.paragraphs] == ["After"]
    assert not doc.element.body.findall(qn("w:sdt"))


def test_two_body_content_controls_each_report_their_own_span():
    doc = Document()
    doc.add_paragraph("Top")
    middle = doc.add_paragraph("Middle")
    end = doc.add_paragraph("End")
    middle._p.addprevious(parse_xml(_w_sdt(_w_p("First A") + _w_p("First B"), declare_ns=True)))
    end._p.addprevious(parse_xml(_w_sdt(_w_p("Second A"), declare_ns=True)))
    spans = unwrap_body_content_controls(doc)
    assert [p.text for p in doc.paragraphs] == ["Top", "First A", "First B", "Middle", "Second A", "End"]
    assert spans == [range(1, 3), range(4, 5)]


# --------------------------------------------------------------------------
# #1226: a label|value row with a blank value cell is a blank field, not a
# sub-header, when the same label carries a value on another row
# --------------------------------------------------------------------------

GRANT_LABELS = ("Funding Agency:", "Title of Grant:", "Role:", "Percent Effort:", "Total Direct Costs:")


def _label_value_table_docx(path, rows):
    """One 2-column table, one `(label, value)` pair per row."""
    doc = Document()
    table = doc.add_table(rows=len(rows), cols=2)
    for i, (label, value) in enumerate(rows):
        table.cell(i, 0).text = label
        table.cell(i, 1).text = value
    doc.save(str(path))


def _grant_rows(effort_values):
    """One 5-row grant per entry of `effort_values` (ASRNQM's layout)."""
    rows = []
    for n, effort in enumerate(effort_values, start=1):
        values = (f"Agency {n}", f"Synthetic grant title {n}", "PI", effort, f"${n},000")
        rows.extend(zip(GRANT_LABELS, values, strict=True))
    return rows


def test_blank_percent_effort_row_does_not_split_a_label_value_table(tmp_path):
    """ASRNQM (#1226): `Percent Effort:` | `` between two valued rows was a
    `table_header`, cutting the table and the grant around it in two."""
    path = tmp_path / "grants.docx"
    _label_value_table_docx(path, _grant_rows(["10%", "", "5%"]))

    elements = extract_unified_elements(str(path))["elements"]

    assert [e["type"] for e in elements] == ["table_content"]
    lines = elements[0]["text"].split("\n")
    assert len(lines) == 15
    assert lines[5:10] == [
        "Funding Agency: | Agency 2",
        "Title of Grant: | Synthetic grant title 2",
        "Role: | PI",
        "Percent Effort: |",
        "Total Direct Costs: | $2,000",
    ]


def test_blank_value_row_zero_is_content_when_its_label_is_valued_below(tmp_path):
    """Row 0 goes through `_handle_table_row_zero`, not the per-row walk."""
    path = tmp_path / "grants_row0.docx"
    _label_value_table_docx(path, [("Percent Effort:", ""), ("Role:", "PI"), ("Percent Effort:", "5%")])

    elements = extract_unified_elements(str(path))["elements"]

    assert [e["type"] for e in elements] == ["table_content"]
    assert elements[0]["text"] == "Percent Effort: |\nRole: | PI\nPercent Effort: | 5%"


@pytest.mark.parametrize(
    "rows",
    [
        # the label never carries a value in this table: a genuine sub-header
        [("Name:", "Synthetic Person"), ("Certification:", ""), ("Board:", "Synthetic Board")],
        # the label recurs, but blank every time
        [("Name:", "Synthetic Person"), ("Certification:", ""), ("Certification:", "")],
    ],
)
def test_blank_value_label_without_a_valued_twin_stays_a_table_header(tmp_path, rows):
    path = tmp_path / "form.docx"
    _label_value_table_docx(path, rows)

    elements = extract_unified_elements(str(path))["elements"]

    assert "table_header" in [e["type"] for e in elements]
    assert "Certification:" in [e["text"] for e in elements if e["type"] == "table_header"]


def test_is_blank_value_field_row_needs_a_colon_a_value_cell_and_a_valued_twin():
    valued = [{"text": "Percent Effort:"}, {"text": "5%"}]
    blank = [{"text": "Percent Effort:"}, {"text": ""}]
    role = [{"text": "Role:"}, {"text": "PI"}]
    assert is_blank_value_field_row("Percent Effort:", blank, [blank, role, valued])
    assert not is_blank_value_field_row("Percent Effort:", blank, [blank])
    assert not is_blank_value_field_row("Percent Effort:", valued, [blank, role, valued])
    assert not is_blank_value_field_row("Percent Effort", [{"text": "Percent Effort"}, {"text": ""}],
                                        [[{"text": "Percent Effort"}, {"text": "5%"}]])
    assert not is_blank_value_field_row("Percent Effort:", [{"text": "Percent Effort:"}], [valued])


def test_blank_row_inside_a_vertically_merged_label_stays_a_table_header(tmp_path):
    """h2446 (#1226 rework): `EDUCATION:` is one vMerge'd label cell spanning
    the whole section, so the reader repeats it on every row, and a blank row
    separates two degrees. Its valued "twin" is its own continuation, not a
    periodic record, so the blank row keeps the section header it had."""
    path = tmp_path / "merged_label.docx"
    rows = [
        ("CONTACT INFORMATION:", "Synthetic office"),
        ("EDUCATION:", "Synthetic University"),
        ("", "B.S. in Synthetic Studies"),
        ("", ""),
        ("", "Other Synthetic University"),
        ("", "M.S. in Synthetic Studies"),
    ]
    doc = Document()
    table = doc.add_table(rows=len(rows), cols=2)
    for i, (label, value) in enumerate(rows):
        table.cell(i, 0).text = label
        table.cell(i, 1).text = value
    table.cell(1, 0).merge(table.cell(len(rows) - 1, 0))
    doc.save(str(path))

    elements = extract_unified_elements(str(path))["elements"]

    assert [e["text"] for e in elements if e["type"] == "table_header"] == ["EDUCATION:"]


def test_is_blank_value_field_row_rejects_the_merged_label_echo():
    """A label repeated on the row just above or below is a merged cell's echo."""
    valued = [{"text": "EDUCATION:"}, {"text": "Synthetic University"}]
    blank = [{"text": "EDUCATION:"}, {"text": ""}]
    other = [{"text": "Role:"}, {"text": "PI"}]
    assert not is_blank_value_field_row("EDUCATION:", blank, [valued, blank, other])
    assert not is_blank_value_field_row("EDUCATION:", blank, [other, blank, valued])
    assert is_blank_value_field_row("EDUCATION:", blank, [valued, other, blank])


# --------------------------------------------------------------------------
# #847 (R6): a child list that goes on in the paragraphs after its Children
# label. Each paragraph's own scrub sees one line of the list, so its dates
# reached the LLM. Every name and date below is invented.
# --------------------------------------------------------------------------

def _paragraphs_docx(path, paragraphs):
    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    doc.save(str(path))
    return path


def test_847_a_child_list_in_the_paragraphs_after_its_label_loses_its_dates(tmp_path):
    path = _paragraphs_docx(tmp_path / "child_list_paragraphs.docx", [
        "Children:", "Kim Example 01/02/2001", "Lee Example (2003)", "Education",
        "2005 MD, Example University"])
    elements = extract_unified_elements(str(path))["elements"]
    assert [e["text"] for e in elements] == [
        "Children:", "Kim Example [withheld]", "Lee Example ([withheld])", "Education",
        "2005 MD, Example University"]


def test_847_a_child_list_of_two_paragraphs_loses_its_dates(tmp_path):
    """The label's own paragraph holds the first child, the next the second."""
    path = _paragraphs_docx(tmp_path / "child_list_two_paragraphs.docx", [
        "Children: Kim Example 2001", "Lee Example 2003"])
    elements = extract_unified_elements(str(path))["elements"]
    assert [e["text"] for e in elements] == ["Children: Kim Example [withheld]", "Lee Example [withheld]"]


def test_847_a_child_list_rewritten_across_paragraphs_drops_its_stale_offsets(tmp_path):
    """The scrub rewrites a child line, so the tab offsets recorded against
    the text as read no longer index it (#1252)."""
    path = _paragraphs_docx(tmp_path / "child_list_tabs.docx", [
        "Two sons:", "Kim Example\t01/02/2001", "Lee Example\t03/04/2003"])
    elements = extract_unified_elements(str(path))["elements"]
    assert [e["text"] for e in elements] == ["Two sons:", "Kim Example [withheld]", "Lee Example [withheld]"]
    assert all(TAB_OFFSETS_KEY not in e for e in elements[1:])


def test_847_a_child_list_after_other_paragraphs_and_a_table_loses_its_dates(tmp_path):
    """The label need not open the document: a heading, then a table whose
    label cell holds a colon (a run of no paragraph), then the label and its
    list."""
    doc = Document()
    doc.add_paragraph("Personal Data")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Citizenship:"
    table.cell(0, 1).text = "Example"
    for text in ("Children:", "Kim Example 2001", "Lee Example 2003"):
        doc.add_paragraph(text)
    doc.save(str(tmp_path / "child_list_later.docx"))
    elements = extract_unified_elements(str(tmp_path / "child_list_later.docx"))["elements"]
    assert [e["text"] for e in elements][-3:] == ["Children:", "Kim Example [withheld]", "Lee Example [withheld]"]


@pytest.mark.parametrize("paragraphs", [
    # one dated child only
    ["Children:", "Kim Example 2001", "Board certified in 2005"],
    # a blank paragraph ends the list before its second date
    ["Children:", "Kim Example 2001", "", "Lee Example 2003"],
    # not a Children label
    ["Education:", "2001 Example University", "2005 Example Hospital"],
    # the label goes on in prose
    ["Children: two, both grown", "Kim Example 2001", "Lee Example 2003"],
])
def test_847_paragraphs_that_are_not_a_continued_child_list_keep_their_years(tmp_path, paragraphs):
    path = _paragraphs_docx(tmp_path / "not_a_child_list.docx", paragraphs)
    elements = extract_unified_elements(str(path))["elements"]
    assert [e["text"] for e in elements] == paragraphs


def test_847_a_table_ends_a_child_list_in_the_paragraphs(tmp_path):
    doc = Document()
    doc.add_paragraph("Children:")
    doc.add_paragraph("Kim Example 2001")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Lee Example 2003"
    table.cell(0, 1).text = "Example"
    path = tmp_path / "child_list_then_table.docx"
    doc.save(str(path))
    elements = extract_unified_elements(str(path))["elements"]
    assert [e["text"] for e in elements] == ["Children:", "Kim Example 2001", "Lee Example 2003 | Example"]


def test_847_the_reader_scrub_and_the_render_agree_on_a_child_list_in_paragraphs(tmp_path):
    """Bar (4) for R6: the reader replaces every child date of a list held as
    paragraphs, and the render of those lines, joined as stage 2 joins an
    entry's lines, keeps neither a child's name nor a date."""
    from unified_pipeline.stage6.pii_pass import run_pii_pass
    from unified_pipeline.stage_6_word_template import RENDER_ROUTED_CODES

    path = _paragraphs_docx(tmp_path / "child_list_agree.docx", [
        "Children:", "Kim Example (01/02/2001)", "Lee Example (03/04/2003)."])
    entry_text = "\n".join(e["text"] for e in extract_unified_elements(str(path))["elements"])
    assert "01/02/2001" not in entry_text and "03/04/2003" not in entry_text
    for code in ("A", "T"):
        entry = {"text": entry_text, "taxonomy_code": code, "extracted_fields": {}}
        result = run_pii_pass({code: [entry]}, routed_codes=RENDER_ROUTED_CODES, section_names={})
        assert result.withheld, code
        assert entry["text"] == "", code


#: (paragraph, what the reader leaves of it): R1, R2, R3 and R4 reach the
#: reader through each paragraph's own scrub; the last two are inverses (a
#: title after a head count, a study count inside a sentence).
_847_READER_PARAGRAPHS = [
    ("Two sons: Kim (01/02/2001), Lee (03/04/2003), both at home",
     "Two sons: Kim ([withheld]), Lee ([withheld]), both at home"),
    ("Two sons, Kim (2012) and Lee (2013)", "Two sons, Kim ([withheld]) and Lee ([withheld])"),
    ("Family: Pat Example DOB: 01/02/1974, Kim DOB: 05/06/2005",
     "Family: Pat Example DOB: [withheld], Kim DOB: [withheld]"),
    ("Children: Kim Example, b. 2016; Lee Example (born 2017)",
     "Children: Kim Example, b. [withheld]; Lee Example (born [withheld])"),
    ("Two Sons - The Memoir. Example Press, 1999", "Two Sons - The Memoir. Example Press, 1999"),
    ("Studied 2 children - Kim (2019) and Lee (2021)", "Studied 2 children - Kim (2019) and Lee (2021)"),
]


def test_847_each_paragraph_shape_reaches_every_reader_output(tmp_path):
    """#847 (R1-R4) at the reader: the elements, and the lines stage 1a's
    chunk builder reads (`extract_text_from_docx`), lose the child dates and
    keep the inverses' years."""
    try:
        from unified_pipeline.segmentation.chunked_chat_hierarchy_extractor import (
            extract_text_from_docx,
        )
    except ImportError:
        pytest.skip("chunked_chat_hierarchy_extractor not importable in this env")

    path = _paragraphs_docx(tmp_path / "child_shapes.docx", [raw for raw, _ in _847_READER_PARAGRAPHS])
    expected = [scrubbed for _, scrubbed in _847_READER_PARAGRAPHS]
    assert [e["text"] for e in extract_unified_elements(str(path))["elements"]] == expected
    assert extract_text_from_docx(str(path)) == expected



# --------------------------------------------------------------------------
# #259 (GFIDGK): row 0's first line is a stacked record, not a table header
# --------------------------------------------------------------------------

_STACKED_TITLES = ["Example Service Award", "Example Writing Award", "Example Lecture Award"]
_STACKED_EXTRA_TITLE = "Example Sample Prize"
_STACKED_ORGS = ["Fictional Guild A", "Fictional Guild B", "Fictional Guild C"]
_STACKED_DATES = ["01/2011", "02/2012", "03/2013"]
_PLAIN_ROW = [["Example workshop on sample methods"], ["Fictional Institute"], ["04/2014"]]


def _stacked_table_docx(path, rows):
    """One table; `rows` is a list of rows, each a list of cells, each a list
    of paragraphs, with a blank paragraph between records as a stacked
    WCM-template cell has."""
    doc = Document()
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    for r, row in enumerate(rows):
        for c, paragraphs in enumerate(row):
            cell = table.cell(r, c)
            cell.paragraphs[0].text = paragraphs[0] if paragraphs else ""
            for text in paragraphs[1:]:
                cell.add_paragraph("")
                cell.add_paragraph(text)
    doc.save(str(path))
    return str(path)


def _table_headers_and_row0(path):
    elements = extract_unified_elements(path)["elements"]
    headers = [e["text"] for e in elements if e["type"] == "table_header"]
    content = next((e for e in elements if e["type"] in ("table_content", "table")), None)
    return headers, content["data"][0] if content else None


def _cell_lines(cell):
    return [line for line in cell["text"].split("\n") if line.strip()]


def test_one_row_stacked_table_keeps_its_first_title_in_the_row(tmp_path):
    """GFIDGK: a one-row honors table (titles | organizations | dates, one
    paragraph per award; the last two awards have no organization or date).
    The first title was taken as the table header, so the row's titles no
    longer lined up with its dates."""
    titles = [*_STACKED_TITLES, _STACKED_EXTRA_TITLE]
    path = _stacked_table_docx(
        tmp_path / "honors.docx", [[titles, _STACKED_ORGS[:2], _STACKED_DATES[:2]]])

    headers, row0 = _table_headers_and_row0(path)

    assert headers == []
    assert _cell_lines(row0[0]) == titles
    assert _cell_lines(row0[2]) == _STACKED_DATES[:2]


def test_stacked_row_zero_with_equal_line_counts_keeps_its_first_title(tmp_path):
    """GFIDGK: a two-row table whose row 0 stacks two records per cell."""
    titles = [_STACKED_TITLES[0], "Example Writing Award for Fictional Contributions to a Sample Guild Committee"]
    path = _stacked_table_docx(
        tmp_path / "programs.docx", [[titles, _STACKED_ORGS[:2], _STACKED_DATES[:2]], _PLAIN_ROW])

    headers, row0 = _table_headers_and_row0(path)

    assert headers == []
    assert _cell_lines(row0[0]) == titles


@pytest.mark.parametrize(
    "rows, header",
    [
        # column labels: no first line carries a digit
        ([[["Research Role", "Example Fellowship"], ["Institution", "Fictional Institute"],
           ["Dates", "05/2015-06/2016"]], _PLAIN_ROW], "Research Role"),
        # an all-caps section heading over dated records in a one-row table
        ([[["HONORS AND AWARDS", *_STACKED_TITLES], _STACKED_ORGS[:2], _STACKED_DATES[:2]]],
         "HONORS AND AWARDS"),
        # a title-case heading over N dated records: one line more than its siblings
        ([[["Honors and Awards", *_STACKED_TITLES], _STACKED_ORGS, _STACKED_DATES]], "Honors and Awards"),
        # a title-case sub-heading over one dated record
        ([[["Example Awards", _STACKED_TITLES[0]], _STACKED_ORGS[:1], _STACKED_DATES[:1]]], "Example Awards"),
        # a column label holding a digit that is not a year
        ([[["Research Role", "Example Fellowship"], ["Phase 2 Site", "Fictional Institute"],
           ["Dates", "05/2015"]], _PLAIN_ROW], "Research Role"),
        # a two-row table whose row 0 cells disagree on their line counts
        ([[_STACKED_TITLES, _STACKED_ORGS[:2], _STACKED_DATES[:2]], _PLAIN_ROW], _STACKED_TITLES[0]),
        # a one-line first cell beside a date (#886)
        ([[["Example Research Fellow"], ["07/2017-08/2018"]]], "Example Research Fellow"),
        # dated lines in the first cell, but no other cell has a value
        ([[["Example Service Award 2011", "Example Writing Award 2016"], []]], "Example Service Award 2011"),
    ],
)
def test_a_real_row_zero_header_line_is_still_the_table_header(tmp_path, rows, header):
    path = _stacked_table_docx(tmp_path / "header.docx", rows)

    headers, _ = _table_headers_and_row0(path)

    assert headers[:1] == [header]


@pytest.mark.parametrize("stacked", [True, False])
def test_a_form_label_row_zero_reaches_the_table_content(tmp_path, stacked):
    """A one-row table whose first cell ends in a form label (":") is content,
    not a header (#811 round 2), even when it also reads as stacked (#259):
    two lines with a year, beside a value cell."""
    first = ["Example Service Award 2011", "Example Panel Seat:"]
    values = _STACKED_ORGS[:2] if stacked else ["Fictional Guild A"]
    path = _stacked_table_docx(tmp_path / "form.docx", [[first, values]])

    elements = extract_unified_elements(path)["elements"]
    data = [row for e in elements if e["type"] in ("table_content", "table") for row in e["data"]]
    lines = [line for row in data for cell in row for line in _cell_lines(cell)]

    assert [e["text"] for e in elements if e["type"] == "table_header"] == []
    assert set(first + values) <= set(lines)


# --------------------------------------------------------------------------
# extract_unified_elements -- percent-effort table rows stay content (#2265)
# --------------------------------------------------------------------------

_EFFORT_BODY_ROWS = [["TEACHING", "", ""], ["CLINICAL", "90%", "no"], ["RESEARCH", "10%", "no"], ["TOTAL", "100%", ""]]


def _effort_table_docx(path, row0):
    return _stacked_table_docx(path, [[[text] if text else [] for text in row] for row in [row0, *_EFFORT_BODY_ROWS]])


@pytest.mark.parametrize(
    "row0",
    [
        ["CURRENT % EFFORT", "(%)", "Trainees involved? (Yes/No)"],
        ["CURRENT %EFFORT", "Share", "Trainees involved?"],
        ["EFFORT DISTRIBUTION", "%", "Trainees involved?"],
    ],
)
def test_percent_effort_table_rows_stay_content_under_its_header(tmp_path, row0):
    """JWVTMA-02: an all-caps activity row ("CLINICAL | 90%") scored as a
    header and became a TableSubHeader, so stage 2 nested it under a later
    heading and 3b coded the clinical effort row out of J. Every body row
    stays table_content under the effort table's own header."""
    path = _effort_table_docx(tmp_path / "effort.docx", row0)

    elements = extract_unified_elements(path)["elements"]
    content = [row[0]["text"] for e in elements if e["type"] == "table_content" for row in e["data"]]

    assert [e["text"] for e in elements if e["type"] == "table_header"] == [row0[0]]
    assert [row[0] for row in _EFFORT_BODY_ROWS] == content[-len(_EFFORT_BODY_ROWS) :]


def test_activity_rows_under_a_non_effort_header_still_become_sub_headers(tmp_path):
    """Control for #2265: the same activity rows under a header row that
    names no percent effort keep the #811 sub-header behaviour."""
    path = _effort_table_docx(tmp_path / "duties.docx", ["INSTITUTIONAL RESPONSIBILITIES", "Share", "Trainees"])

    elements = extract_unified_elements(path)["elements"]

    assert "CLINICAL" in [e["text"] for e in elements if e.get("style") == "TableSubHeader"]


_GRANT_ROWS = [["ACTIVE", "", "", ""], ["R01 study of sleep", "PI", "10%", "2020-2025"], ["COMPLETED", "", "", ""], ["K23 award", "PI", "75%", "2015-2020"]]


@pytest.mark.parametrize(
    ("rows", "sub_headers"),
    [
        ([["RESEARCH SUPPORT", "Role", "%", "Dates"], *_GRANT_ROWS], ["ACTIVE", "COMPLETED"]),
        ([["RESEARCH SUPPORT (Role, % Effort)", "Role", "Effort", "Dates"], *_GRANT_ROWS], ["ACTIVE", "COMPLETED"]),
        (
            [["TEACHING", "Hours", "%"], ["LECTURES", "", ""], ["Pharmacology lectures for second-year students", "10", "5%"], ["SMALL GROUPS", "", ""], ["Small group case discussions for residents", "4", "2%"]],
            ["LECTURES", "SMALL GROUPS"],
        ),
        (
            [["CURRENT % EFFORT", "(%)", "Trainees?"], *_EFFORT_BODY_ROWS, ["CLINICAL RESPONSIBILITIES", "", ""], ["Committee chair", "2020", ""]],
            ["CLINICAL RESPONSIBILITIES"],
        ),
    ],
)
def test_only_activity_rows_of_an_effort_table_lose_sub_header_status(tmp_path, rows, sub_headers):
    """#2265 over-reach controls: a table that passes the row-0 gate (a "%"
    column, "% Effort" in its title) keeps its real sub-headers; only the
    effort activity rows (TEACHING / CLINICAL / ... / TOTAL) stay content."""
    path = _stacked_table_docx(tmp_path / "t.docx", [[[text] if text else [] for text in row] for row in rows])

    elements = extract_unified_elements(path)["elements"]

    assert [e["text"] for e in elements if e.get("style") == "TableSubHeader"] == sub_headers


@pytest.mark.parametrize(
    ("row0", "expected"),
    [
        (["Current % Effort", "Notes"], True),
        (["ACTIVITY", " (%) "], True),
        (["ACTIVITY", "%"], True),
        (["ACTIVITY", "50%"], False),
        (["Teaching effort", "Hours"], False),
        (["%EFFORT", "Notes"], True),
        (["Grant title\nPI, 10% effort", "2020"], False),
        (["Grant title, 12.5 % Effort", "2020"], False),
        (["Notes", "Current % effort"], False),
        ([], False),
    ],
)
def test_is_percent_effort_table_reads_row_zero(row0, expected):
    rows = [[{"text": text} for text in row0], [{"text": "CLINICAL"}, {"text": "90%"}]]

    assert _is_percent_effort_table(rows) is expected


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("CLINICAL", True),
        ("Teaching", True),
        ("ADMINISTRATIVE", True),
        ("Administration:", True),
        ("RESEARCH", True),
        ("Other (specify)", True),
        ("TOTAL", True),
        ("RESEARCH SUPPORT", False),
        ("ACTIVE", False),
        ("Clinical teaching", False),
    ],
)
def test_effort_activity_label_matches_only_whole_activity_names(label, expected):
    assert bool(_EFFORT_ACTIVITY_LABEL_RE.fullmatch(label)) is expected
