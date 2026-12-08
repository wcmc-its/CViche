"""A citation's note: the owner's role or contribution the CV writes after it.

A source line in, the note it carries and the line without it out. Owner
ruling 2026-12-07: a note the CV writes after a citation ("As the sole
pathologist, I interpreted the stains", "Contributed to the statistical
analysis") prints as a live, indented paragraph under that citation. Stage 4
has no field for it, so the bibliography rebuilt the citation without it and
the note survived only inside the tracked deletion of the CV's line (HFQYOM
KYRYIJ-01, 28 notes), or nowhere (CAZIMU-12, CAZIMU-21).

A note the parser turns away stays in that tracked deletion, as before, so
the parser trades recall for precision. It reads a note only in a form that
cannot be a citation's title or the next citation (#446), each one counted
on the 457-run census (PR #2256):

- it is a block after the citation, set off by a line break, a tab, a bullet
  glyph or an asterisk, or a parenthetical that closes the line
  (`_NOTE_START_RE`). The citation before it states a year, so the head of
  the line is never read as a note, and a block opening in lower case
  follows a sentence's end or is that closing parenthetical;
- it is written in one of these forms:
  - a first-person clause, "I" and a lower-case word (`_FIRST_PERSON_RE`):
    "As the sole pathologist, I interpreted ...";
  - a role label (`_ROLE_LABEL_RE`): "Role:", "My role", "Author
    contributions", "Contributed to ...", "Substantial contribution to ...",
    "Contributing author", "Co-first author";
  - after a bullet glyph or an asterisk only, a contribution's wording
    (`_MARKED_LEAD_RE`): "• Acquisition of data", "*Designed the study".
    Behind a bare line break, a tab or a bracket the same words open titles
    ("Design and rationale of ...", "Supervised learning ...", "(Edited
    by ...)");
- it has no citation shape (`_CITATION_SHAPE_RE`): no year;volume,
  volume(issue):pages or volume(issue), pages, no journal-and-year ending,
  no URL, DOI, PMID, PMCID or ISBN, no "et al.", and no editor or page-range
  trailer.

The earliest block that passes is the note, through the end of the line. A
line with none carries no note, and renders as before.
"""
from __future__ import annotations

import re
from typing import NamedTuple

#: The bullet glyphs a CV sets a note off with: the word-processor bullet,
#: the round, square and arrow variants, and the Symbol and Wingdings
#: private-use bullets a converter keeps.
_NOTE_GLYPHS = '\u2022\u2023\u2043\u25aa\u25cf\u25e6\u27a2\uf0a7\uf0b7\uf0d8'
#: The marks that set a note off explicitly: a bullet glyph or an asterisk.
_NOTE_MARKS = _NOTE_GLYPHS + '*'
#: Where a note can open: after a line break or a tab, after a bullet glyph,
#: at an asterisk led by a space ("... PMID: 123. *I participated ..."), or
#: at a parenthetical that runs to the end of the line ("... 2019;1:1-30.
#: (I am co-PI of this project.)").
_NOTE_START_RE = re.compile(
    rf'[\t\n][\s{_NOTE_GLYPHS}*]*'
    rf'|[{_NOTE_GLYPHS}][\s*]*'
    r'|(?<=\s)\*+\s*'
    r'|(?<=\s)(?=\([^()]*\)[\s.]*$)')
#: What the citation before a note must state: its year.
_YEAR_RE = re.compile(r'\b(?:19|20)\d{2}\b')
#: The marks a sentence ends with; a block opening in lower case after any
#: other is the rest of a sentence a line break cut.
_SENTENCE_END = '.!?'
#: The owner's part in the first person: "I" and a lower-case word opening a
#: clause, so "Phase I", "Type I" and a title's "Why I Left" do not count.
_FIRST_PERSON_RE = re.compile(r'(?:^|[.;:,!?]\s+|\b(?:and|but|where|which|while|when)\s+)I\s+[a-z]')
#: A block opening with a role label. "Role" or "Contribution" on its own
#: takes a colon or a dash ("Role of ..." opens a title); "Contributed
#: presentation" (or talk, poster...) is a kind of conference item, not the
#: owner's part.
_ROLE_LABEL_RE = re.compile(
    r'(?:(?:author(?:\'s)?|my)\s+)?(?:role|contributions?)\s*[:\-–]'
    r'|(?:my|author(?:\'s)?)\s+(?:role|contributions?)\b'
    r'|(?:substantial|significant|major)\s+contributions?\s+to\b'
    r'|contributed\b(?!\s+(?:presentations?|talks?|posters?|papers?|abstracts?|orals?|sessions?|lectures?)\b)'
    r'|contributing\s+author\b'
    r'|(?:co-?first|first|senior|last|corresponding|co-?senior|joint\s+first|joint\s+senior)\s+author\b',
    re.IGNORECASE)
#: A contribution's wording, a note only after a bullet glyph or an asterisk
#: (`_NOTE_MARKS`).
_MARKED_LEAD_RE = re.compile(
    r'(?:acquisition|analysis|interpretation|conception|design|drafting|writing|critical\s+revision)'
    r'\s+(?:of|and)\b'
    r'|(?:co-?)?(?:designed|wrote|drafted|conceived|performed|participated|assisted|analy[sz]ed|collected)\b',
    re.IGNORECASE)
#: A citation's shape, any one of which turns a block away: a year with its
#: volume ("2015;37"), a volume with its issue or pages ("37(3):386",
#: "37(3), 386", "51:438-45"), a journal and year ending the block ("J Y.
#: 2030 Jan.", "Am Heart J 2014."), a link (also one written without its
#: colon) or an identifier, "et al.", or a book's editor or page range.
_CITATION_SHAPE_RE = re.compile(
    r'\b(?:19|20)\d{2}\s*[;:]\s*\d'
    r'|\b\d+\s*\(\s*[\w\s-]+\)\s*(?::\s*\w|,\s*[eE]?\d)'
    r'|[\w.,]\s+(?:19|20)\d{2}[a-z]?(?:\s+[a-z]{3,9}\.?(?:\s+\d{1,2})?)?[\s.;]*$'
    r'|\b\d+\s*:\s*[eE]?\d+\s*[-–]\s*[eE]?\d+'
    r'|https?:?//|www\.|\.(?:com|org|edu|gov|net)/|\bdoi\b|\bPMID\b|\bPMCID\b|\bPMC\d|\b10\.\d{4,9}/|\bISBN\b|\bet\s+al\b'
    r'|\(Eds?\.?\)|\bpp\.?\s*\d|\bIn:\s',
    re.IGNORECASE)
#: The close of a parenthetical note, with any full stop after it; the note
#: prints without its brackets.
_PARENTHETICAL_END_RE = re.compile(r'\)[\s.]*$')


class CitationNote(NamedTuple):
    """A source line split at its note: `note` as it prints under the
    citation, and `line`, the source line without it."""
    note: str
    line: str


def _is_note(block: str, marked: bool) -> bool:
    """Whether `block` is written in a note's form (`_FIRST_PERSON_RE`,
    `_ROLE_LABEL_RE`, or `_MARKED_LEAD_RE` when `marked`) and has no
    citation shape (`_CITATION_SHAPE_RE`)."""
    return (bool(_FIRST_PERSON_RE.search(block) or _ROLE_LABEL_RE.match(block)
                 or (marked and _MARKED_LEAD_RE.match(block)))
            and not _CITATION_SHAPE_RE.search(block))


def _opens_note(text: str, start: int, block: str, parenthetical: bool) -> bool:
    """Whether a block opening at `start` can be a note: the citation before
    it states a year, and a block in lower case is a closing parenthetical
    or follows a sentence's end."""
    before = text[:start].rstrip()
    return (bool(_YEAR_RE.search(before))
            and (parenthetical or not block[:1].islower() or before.endswith(tuple(_SENTENCE_END))))


def split_citation_note(text: str) -> CitationNote:
    """`text` split at the earliest note it carries after its citation, or
    no note and `text` as it is."""
    for start in _NOTE_START_RE.finditer(text):
        block = ' '.join(text[start.end():].split())
        parenthetical = block.startswith('(')
        if parenthetical:
            block = _PARENTHETICAL_END_RE.sub('', block[1:])
        marked = not parenthetical and any(mark in start.group() for mark in _NOTE_MARKS)
        if _opens_note(text, start.start(), block, parenthetical) and _is_note(block, marked):
            return CitationNote(block, text[:start.start()].rstrip())
    return CitationNote('', text)
