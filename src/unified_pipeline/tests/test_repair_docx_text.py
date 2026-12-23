"""A Word document as the repair reads it (`repair/docx_text.py`)."""
from docx import Document
from docx.oxml import OxmlElement

from unified_pipeline.repair.docx_text import docx_markdown, template_labels


def test_headings_tables_and_tracked_changes_are_read(tmp_path):
    doc = Document()
    doc.add_heading("HONORS", level=1)
    kept, gone = doc.add_paragraph("Example Prize ").add_run("2001"), doc.add_paragraph().add_run("Old Prize 1999")
    row = doc.add_table(rows=1, cols=2).rows[0]
    row.cells[0].text, row.cells[1].text = "Example Award", "2020"
    row.cells[1].add_paragraph("2021")
    for run, tag in ((kept, "w:ins"), (gone, "w:del")):
        mark = OxmlElement(tag)
        run._r.addprevious(mark)
        mark.append(run._r)
    text = gone._r.find("{*}t")
    text.tag = text.tag.replace("}t", "}delText")
    path = tmp_path / "cv.docx"
    doc.save(path)

    lines = [line for line in docx_markdown(path).split("\n") if line.strip()]

    assert lines == ["## HONORS", "Example Prize 2001", "~~Old Prize 1999~~", "| Example Award | 2020<br>2021 |"]


def test_a_tab_or_a_line_break_keeps_two_words_apart(tmp_path):
    doc = Document()
    paragraph = doc.add_paragraph("Example Hospital, Springfield, IL\tJul. 2023")
    paragraph.paragraph_format.tab_stops.add_tab_stop(914400)
    paragraph.add_run("Example role\nExample unit")
    doc.save(tmp_path / "cv.docx")
    assert docx_markdown(tmp_path / "cv.docx") == "Example Hospital, Springfield, IL\tJul. 2023Example role\tExample unit"


def test_the_templates_own_labels_are_known(tmp_path):
    doc = Document()
    doc.add_paragraph("Name of award")
    doc.save(tmp_path / "template.docx")
    assert "nameofaward" in {label.replace(" ", "") for label in template_labels(tmp_path / "template.docx")}
