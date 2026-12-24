"""A Word document as markdown that keeps what the repair has to compare: which
cell a value stands in, how a cell's lines stack, and which text is struck
through as a tracked deletion.

- Paragraphs stacked in a cell are joined with <br>; an empty one between two
  filled ones keeps its slot, so stacked lines stay level across cells.
- Tracked-deleted text is kept as ~~text~~; a row the document marks deleted
  has every line struck. Tracked insertions read as normal text.
"""
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import docx
from docx.oxml.ns import qn

from unified_pipeline.repair.facts import letters_only

if TYPE_CHECKING:
    from lxml.etree import _Element

#: An all-capitals paragraph shorter than this is a heading.
HEADING_MAX_CHARS = 90

_RUN, _TEXT, _DELETED_TEXT = qn("w:r"), qn("w:t"), qn("w:delText")
#: A tab or a line break inside a paragraph, read as a tab: many CVs put one
#: between the place and the date.
_GAPS = (qn("w:tab"), qn("w:br"), qn("w:cr"))
_PARAGRAPH, _TABLE, _ROW, _CELL = qn("w:p"), qn("w:tbl"), qn("w:tr"), qn("w:tc")
_CONTROL = (qn("w:sdt"), qn("w:sdtContent"))
#: Wrappers a row or a cell can sit in.
_WRAPPERS = (*_CONTROL, qn("w:ins"), qn("w:del"), qn("w:customXml"), qn("w:smartTag"))
_ROW_DELETED = f"{qn('w:trPr')}/{qn('w:del')}"
_STYLE = f"{qn('w:pPr')}/{qn('w:pStyle')}"


def _strike(text: str) -> str:
    core = text.strip()
    return text.replace(core, f"~~{core}~~", 1) if core else text


def _paragraph_text(paragraph: _Element) -> str:
    parts: list[tuple[bool, str]] = []  # (deleted, text), neighbours of one kind merged
    for element in paragraph.iter(_TEXT, _DELETED_TEXT, *_GAPS):
        gap = element.tag in _GAPS
        text = "\t" if gap else element.text
        if not text or gap and element.getparent().tag != _RUN:  # a tab stop's definition
            continue
        deleted = parts[-1][0] if gap and parts else element.tag == _DELETED_TEXT
        if parts and parts[-1][0] == deleted:
            parts[-1] = (deleted, parts[-1][1] + text)
        else:
            parts.append((deleted, text))
    return "".join(_strike(text) if deleted else text for deleted, text in parts).strip()


def _children(parent: _Element, tag: str) -> Iterator[_Element]:
    """The direct children with this tag, read through the wrappers."""
    for element in parent:
        if element.tag == tag:
            yield element
        elif element.tag in _WRAPPERS:
            yield from _children(element, tag)


def _cell_text(cell: _Element, row_deleted: bool) -> str:
    lines = [_paragraph_text(p) for p in cell.iter(_PARAGRAPH)]
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    if row_deleted:
        lines = [line if not line or line.startswith("~~") else f"~~{line}~~" for line in lines]
    return "<br>".join(lines).replace("|", "\\|")


def _blocks(body: _Element) -> Iterator[_Element]:
    for element in body:
        if element.tag in (_PARAGRAPH, _TABLE):
            yield element
        elif element.tag in _CONTROL:
            yield from _blocks(element)


def _is_heading(paragraph: _Element, text: str) -> bool:
    style = paragraph.find(_STYLE)
    style_id = style.get(qn("w:val")) if style is not None else ""
    return (style_id.lower().startswith("heading")
            or (text.isupper() and len(text) < HEADING_MAX_CHARS and not text.startswith("~~")))


def docx_markdown(path: Path) -> str:
    """The document's body: "## " before a heading, "| a | b |" per table row."""
    out: list[str] = []
    for block in _blocks(docx.Document(str(path)).element.body):
        if block.tag == _PARAGRAPH:
            text = _paragraph_text(block)
            if text:
                out.append(("## " if _is_heading(block, text) else "") + text)
            continue
        for row in _children(block, _ROW):
            deleted = row.find(_ROW_DELETED) is not None
            out.append("| " + " | ".join(_cell_text(cell, deleted) for cell in _children(row, _CELL)) + " |")
        out.append("")
    return "\n".join(out)


def template_labels(template: Path) -> frozenset[str]:
    """Every line and cell the empty template prints, letters only: text of the
    document that states nothing about the CV's owner."""
    return frozenset(letters_only(piece) for line in docx_markdown(template).split("\n")
                     for piece in [line, *line.split("|")])
