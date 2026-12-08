"""A citation's note: the owner's role or contribution the CV writes after it.

A source line in, the note it carries and the line without it out. Owner
ruling 2026-12-07: a note the CV writes after a citation ("As the sole
pathologist, I interpreted the stains", "Contributed to the statistical
analysis") prints as a live, indented paragraph under that citation. Stage 4
has no field for it, so the bibliography rebuilt the citation without it and
the note survived only inside the tracked deletion of the CV's line (HFQYOM
KYRYIJ-01, 28 notes), or nowhere (CAZIMU-12, CAZIMU-21).

The note is read by an explicit positive shape, never as "what is left over":

- it is a block after the citation, set off by a line break, a tab, a bullet
  glyph or an asterisk, or a parenthetical that closes the line
  (`_NOTE_START_RE`). The citation before it states a year, so the head of
  the line is never read as a note, and a block opening in lower case after
  no full stop, unless it is that closing parenthetical, is the rest of a
  sentence, not its start;
- it is written as the owner's part: a first-person clause ("..., I
  interpreted", "My role", `_FIRST_PERSON_RE`), or it opens with a
  contribution's wording ("Contributed to", "Acquisition of data",
  "Designed the study", "Senior author", `_CONTRIBUTION_LEAD_RE`), in at
  least `NOTE_MIN_WORDS` words;
- it has no citation shape (`_CITATION_SHAPE_RE`): no year;volume,
  volume(issue):pages or volume(issue), pages, no journal-and-year ending,
  no URL, DOI, PMID, PMCID or ISBN, no "et al.", no editor or page-range
  trailer and no author byline, and its first sentence is not a title
  (`_is_title_case`). A stage-2 head or tail of the next citation (#446) has
  one of those, and so does a URL or PMID line. Nor does it open right after
  an APA year ("Doe, J. (2019).", `_APA_YEAR_END_RE`): that slot holds the
  title.

The earliest block that passes is the note, through the end of the line. A
line with none carries no note, and renders as before.
"""
from __future__ import annotations

import re
from typing import NamedTuple

#: The bullet glyphs a CV sets a note off with: the word-processor bullet,
#: the round, square and arrow variants, and the Symbol and Wingdings
#: private-use bullets a converter keeps.
_NOTE_GLYPHS = '•‣⁃▪●◦➢'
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
#: An APA byline's year closing the text before a block ("Doe, J., & Roe, K.
#: (2019).", "(2019, March)."): what follows it is the title, not a note. The
#: byline ends in a letter or a full stop; a year in brackets after a digit
#: ("12:34-56 (2019).") closes a whole citation, and a note may follow it.
_APA_YEAR_END_RE = re.compile(r'(?:[^\W\d_]|\.)\s*\((?:19|20)\d{2}[a-z]?(?:,[^()]*)?\)\.?$')
#: The marks a sentence ends with; a block opening in lower case after any
#: other is the rest of a sentence a line break cut.
_SENTENCE_END = '.!?)]"”'
#: The owner's part in the first person: "I" opening a clause, so "Phase I",
#: "Type I" and "A-I" do not count, or "my" before a word.
_FIRST_PERSON_RE = re.compile(
    r'(?:^|[.;:,!?]\s+|\b(?:and|but|where|which|while|when)\s+)I\s+[a-z]|\b[Mm]y\s+[a-z]')
#: A block opening with a contribution's wording. "Contributed
#: presentation" (or talk, poster...) is a kind of conference item, not the
#: owner's part.
_CONTRIBUTION_LEAD_RE = re.compile(
    r'(?:author(?:\'s)?\s+)?(?:role|contributions?)\s*[:\-–]'
    r'|(?:substantial\s+|significant\s+|major\s+)?contribut\w*\b'
    r'(?!\s+(?:presentations?|talks?|posters?|papers?|abstracts?|orals?|sessions?|lectures?)\b)'
    r'|(?:acquisition|analysis|interpretation|conception|design|drafting|writing|critical\s+revision)'
    r'\s+(?:of|and)\b'
    r'|(?:co-?)?(?:designed|wrote|drafted|conceived|performed|supervised|mentored|oversaw|participated'
    r'|assisted|analy[sz]ed|collected|authored|edited|revised|led|conducted'
    r'|coordinated|served|reviewed)\b'
    r'|(?:senior|first|last|corresponding|co-?first|co-?senior|joint\s+first|joint\s+senior)\s+author\b',
    re.IGNORECASE)
#: A note is at least this many words: a bare "(revised)" closing a line
#: is an edition mark, not the owner's part.
NOTE_MIN_WORDS = 2
#: A citation's shape, any one of which turns a block away: a year with its
#: volume ("2015;37"), a volume with its issue or pages ("37(3):386",
#: "37(3), 386", "51:438-45"), a journal and year ending the block ("J Y.
#: 2030 Jan."), a link (also one written without its colon) or an
#: identifier, "et al.", a book's editor or page
#: range, or an author byline of two or more "Surname AB" authors.
_CITATION_SHAPE_RE = re.compile(
    r'\b(?:19|20)\d{2}\s*[;:]\s*\d'
    r'|\b\d+\s*\(\s*[\w\s-]+\)\s*(?::\s*\w|,\s*[eE]?\d)'
    r'|[.,]\s+(?:19|20)\d{2}[a-z]?(?:\s+[a-z]{3,9}\.?(?:\s+\d{1,2})?)?[\s.;]*$'
    r'|\b\d+\s*:\s*[eE]?\d+\s*[-–]\s*[eE]?\d+'
    r'|https?:?//|www\.|\.(?:com|org|edu|gov|net)/|\bdoi\b|\bPMID\b|\bPMCID\b|\bPMC\d|\b10\.\d{4,9}/|\bISBN\b|\bet\s+al\b'
    r'|\(Eds?\.?\)|\bpp\.?\s*\d|\bIn:\s'
    r"|(?-i:(?:\b[A-Z][\w'’-]+\s+[A-Z]{1,3}\b\.?\s*[,;&]\s*){2,})",
    re.IGNORECASE)
#: A first sentence of at least this many words, more than
#: `_TITLE_CASE_MAX_SHARE` of them capitalized, is a title the line wrapped
#: ("Analysis of Sex Differences in ..."), not a note. Shorter ones are
#: role labels ("Joint Senior Author").
_TITLE_CASE_MIN_WORDS = 6
_TITLE_CASE_MAX_SHARE = 0.5
_SENTENCE_RE = re.compile(r'(?<=[.!?])\s+')
_WORD_RE = re.compile(r"[^\W\d_][\w'’-]*")
#: The close of a parenthetical note, with any full stop after it; the note
#: prints without its brackets.
_PARENTHETICAL_END_RE = re.compile(r'\)[\s.]*$')


class CitationNote(NamedTuple):
    """A source line split at its note: `note` as it prints under the
    citation, and `line`, the source line without it."""
    note: str
    line: str


def _is_title_case(block: str) -> bool:
    """Whether `block`'s first sentence is written as a title
    (`_TITLE_CASE_MIN_WORDS`, `_TITLE_CASE_MAX_SHARE`)."""
    words = _WORD_RE.findall(_SENTENCE_RE.split(block, maxsplit=1)[0])
    capitalized = sum(word[0].isupper() for word in words)
    return len(words) >= _TITLE_CASE_MIN_WORDS and capitalized > _TITLE_CASE_MAX_SHARE * len(words)


def _is_note(block: str) -> bool:
    """Whether `block` is written as the owner's part (`_FIRST_PERSON_RE`,
    `_CONTRIBUTION_LEAD_RE`, `NOTE_MIN_WORDS`) and has no citation shape
    (`_CITATION_SHAPE_RE`, `_is_title_case`)."""
    return (bool(_FIRST_PERSON_RE.search(block) or _CONTRIBUTION_LEAD_RE.match(block))
            and len(block.split()) >= NOTE_MIN_WORDS
            and not _CITATION_SHAPE_RE.search(block) and not _is_title_case(block))


def _opens_note(text: str, start: int, block: str, parenthetical: bool) -> bool:
    """Whether a block opening at `start` can be a note: the citation before
    it states a year, and a block in lower case is a closing parenthetical
    or follows a sentence's end."""
    before = text[:start].rstrip()
    return (bool(_YEAR_RE.search(before)) and not _APA_YEAR_END_RE.search(before)
            and (parenthetical or not block[:1].islower() or before.endswith(tuple(_SENTENCE_END))))


def split_citation_note(text: str) -> CitationNote:
    """`text` split at the earliest note it carries after its citation, or
    no note and `text` as it is."""
    for start in _NOTE_START_RE.finditer(text):
        block = ' '.join(text[start.end():].split())
        parenthetical = block.startswith('(')
        if parenthetical:
            block = _PARENTHETICAL_END_RE.sub('', block[1:])
        if _opens_note(text, start.start(), block, parenthetical) and _is_note(block):
            return CitationNote(block, text[:start.start()].rstrip())
    return CitationNote('', text)
