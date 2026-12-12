"""Rendering a value as the string that appears on the page (#398).

The sibling of `docx.py`, split from it on what they operate on: `docx.py` takes
a python-docx object and mutates its appearance; this takes a value and returns
the text. Neither knows what a CV is.

The line against `normalization` is also deliberate. Normalization decides what a
value *is* -- which author-name spelling, which institution string. This decides
how it *reads*: 14876 becomes "$14,876", a publication record becomes a numbered
Vancouver citation. A change to one should not require a change to the other.

The citation half is the sharpest example, and it did not start out that way.
`_format_citation` used to resolve its own fields -- enrichment precedence, type
guards, stage-5d reconciliation, author normalization -- and then render them, so
the two concerns were one 123-line function and the renderer named four pipeline
keys. It now receives a `ResolvedPublication` from
`normalization/publication.py`, and what is left here is the rendering: which
shape a record takes, and what punctuation joins it (round-4 review of PR #737,
points 1/2/3 and 8-15).
"""
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ..normalization import (
    ResolvedPublication,
    WrittenDate,
    resolve_publication,
    written_month_dates,
)
from ..parsing.dates import _MONTH_NAME_TO_NUM, _parse_date_components
from .dates import format_date_for_section

# Money is quantized to cents under a named rounding policy rather than
# whatever a binary float's repr happens to do (round-2 review of #481,
# point 5): $0.125 is $0.13, not $0.12.
_CURRENCY_CENTS = Decimal('0.01')
# The magnitude a currency amount is allowed to have, as `Decimal.adjusted()`
# -- the exponent of the leading digit, so 24 admits everything under 10**25.
# It is checked BEFORE `int()` or `quantize()` touch a digit (round-3 review of
# #481). `f"${int(num):,}"` on Decimal('1e999999999') -- eleven characters of
# input -- materialises a billion-digit integer, and the cost grows with the
# square of the exponent: measured on the commit this fixes, 1e50000 took
# 0.043s, 1e200000 0.696s, 1e1000000 17.289s and 1e2000000 69.173s, so the
# eleven-character input above is hours of CPU. That is worse than the
# OverflowError the round-2 fix replaced -- b77d766 failed in 0.000s and loudly
# -- because a try/except cannot catch a hang and no stage-6 caller has a
# timeout. `adjusted()` reads the exponent without materialising anything --
# Decimal('1e999999999').adjusted() is 999999999 in about a microsecond -- so
# the bound costs nothing.
#
# Why 24, rather than the ~10**30 past which a dollar figure has stopped being
# an amount at all: 10**25 is already eleven orders of magnitude past world
# GDP, so a grant line reading $10,000,000,000,000,000,000,000,000 is a parse
# artefact and not an award either way -- and 10**25 is also the largest
# magnitude this function can render to the cent under the default 28-digit
# decimal context, carry included (25 integer digits + 2 cents + 1 for a
# rounding carry = exactly 28). Choosing the smaller of the two makes this one
# bound subsume the InvalidOperation that the round-2 `quantize` guard was
# added for: no magnitude reaches that except clause any more, so the two
# guards cannot disagree about what an oversized value renders as.
_CURRENCY_MAX_ADJUSTED_EXPONENT = 24

# A title that already ends in one of these is a complete sentence: the
# citation does not add its own "." after it. Appending one printed
# "Is the Fern a Moss?." for a PubMed title that is a question (#2069).
_TITLE_TERMINAL_PUNCTUATION = ('?', '!')


def _terminated_title(title: str) -> str:
    """`title` ending in exactly one terminal mark: its own "?"/"!" when it
    has one, else a single "." (a trailing "." run collapses to one)."""
    stripped = title.rstrip('.')
    if stripped.endswith(_TITLE_TERMINAL_PUNCTUATION):
        return stripped
    return stripped + "."


def _source_parts(pub: ResolvedPublication) -> list[str]:
    """The line saying where the work appeared, as zero or one part.

    A journal for an article (S1/S2/S6); the `In: Editors, eds. Book Title.`
    clause for a chapter (S4, #481), with the `, eds.` half written only when
    editors were extracted. Two shapes rather than one because they are
    mutually exclusive on a real record and the journal wins: an article that
    happens to carry a stray `publisher` is still an article.

    Neither, for the two shapes that have no source line at all -- an S3 book,
    whose own title already rendered above, and an S7 paper that is still in
    review and has nowhere to have appeared yet.

    A chapter whose journal is really its book's series (`pub.series`, set
    by the resolver only for a chapter PubMed indexed under its series)
    takes the chapter line, and the series follows the trailer
    (`_series_parts`).
    """
    if pub.journal and not pub.series:
        return [pub.journal + "."]
    if not pub.book_title:
        return []
    if pub.editors:
        return [f"In: {pub.editors}, eds. {pub.book_title}."]
    return [f"In: {pub.book_title}."]


def _journal_trailer_parts(pub: ResolvedPublication) -> list[str]:
    """`Year;Volume(Issue):Pages.` -- the journal-article trailer, and the
    fallback for every other shape that names no publisher.

    That fallback is not incidental: a book chapter whose stage-4 record has
    no publisher rendered exactly this before #481 and still must
    (test_fallback_s4_entry_without_publisher_matches_pre_fix_trailer).
    """
    cit_parts = []
    if pub.year:
        cit_parts.append(pub.year)
    if pub.volume:
        # The ";" SEPARATES year from volume -- it is not the volume's own
        # prefix. Emitting it unconditionally left a dangling ";154(1):27-31"
        # once a null year stopped rendering the literal "None" (round-5
        # review of #481: 7 citations, 2 delivered CVs, all S1 with a real
        # volume and no year). With no year the volume simply leads.
        cit_parts.append(f";{pub.volume}" if cit_parts else pub.volume)
    if pub.issue:
        cit_parts.append(f"({pub.issue})")
    if pub.pages:
        # Same rule as the ";" above: ":" separates pages from the
        # volume/issue that precede them, so with nothing before it the
        # pages lead rather than dangling off a stray colon.
        cit_parts.append(f":{pub.pages}" if cit_parts else pub.pages)
    if not cit_parts:
        return []
    return ["".join(cit_parts) + "."]


def _book_trailer_parts(pub: ResolvedPublication) -> list[str]:
    """`Publisher; Year:Pages.` -- the book/chapter trailer (#481).

    S3/S4 never carry volume or issue, which is why this and the journal
    trailer can be alternatives rather than having to merge: the fields the
    other one would add are never populated on a record that reaches here.
    """
    trailer = pub.publisher
    year_pages = pub.year
    if pub.pages:
        year_pages = f"{year_pages}:{pub.pages}" if year_pages else pub.pages
    if year_pages:
        trailer = f"{trailer}; {year_pages}"
    return [trailer.rstrip('.') + "."]


def _series_parts(pub: ResolvedPublication) -> list[str]:
    """`(Series; vol Volume, no. Issue).` -- the series a chapter appeared
    in, as zero or one part (#481).

    Where NLM's Citing Medicine puts it, after the book's own trailer. The
    volume and issue are the ones PubMed gave the series, which the book
    trailer has no slot for; the journal form printed both.
    """
    if not pub.series:
        return []
    numbering = [label for label in (pub.volume and f"vol {pub.volume}",
                                     pub.issue and f"no. {pub.issue}") if label]
    if not numbering:
        return [f"({pub.series})."]
    return [f"({pub.series}; {', '.join(numbering)})."]


def _is_meeting(pub: ResolvedPublication) -> bool:
    """True for a record that names a meeting or its place and no journal or
    book: an S8 talk or abstract, the only stage-4 schema that writes
    `conference_name` or `location` (#1570).

    A journal still wins (an abstract PubMed matched to a supplement is cited
    as the article), and so does a book. A publisher is not checked here
    because `_format_citation` gives a record with one the book trailer
    first. So this shape takes only records that before #1570 rendered their
    title and year and nothing of where they were given.
    """
    if pub.journal or pub.book_title:
        return False
    return bool(pub.conference_name or pub.location)


def _meeting_trailer_parts(pub: ResolvedPublication, shown: str) -> list[str]:
    """`Meeting; Year; Place.` -- the S8 trailer (#1570), in the order and
    with the separators stage 5d's own S8 format uses, so a meeting line reads
    the same whichever path rendered it.

    No volume, issue or pages: the S8 schema has none, and a record carrying
    them with a journal takes the journal trailer instead. The closing period
    is the renderer's, so a last part that already ends in one ("Washington,
    D.C.") keeps a single period, as the title does.

    The date is the meeting's month and day where the entry's line writes
    them ("2023 October"), else the stored year; an abstract number the line
    writes follows the trailer as its own part, where stage 5d puts it
    ("...; Los Angeles. K-20."). Both are resolved against the line by
    `resolve_publication`, so neither can add a word the CV lacks (#1570).
    Neither is printed where it would write a word more often than the
    entry's line does, counting what the rest of the citation (`shown`)
    already prints: a title "Abstract LB-043: ..." keeps its number once, a
    number "2007 10 (Pt 2): 636-43" is left off a line whose meeting and
    place already print the line's every "2007" (RXYBVF 425), and a month the
    place already writes stays the stored date. A stored bare year takes the
    month the line writes beside it only as `_bare_year_trailer_parts` allows.
    """
    shown_year = " ".join(part for part in (shown, pub.conference_name, pub.location)
                          if part)
    date = pub.year
    if pub.meeting_date and not _repeats_a_word(pub.meeting_date, shown_year,
                                                pub.source_text):
        date = pub.meeting_date
    parts = _meeting_parts(pub, shown, date)
    if not pub.bare_year_date.year_month:
        return parts
    return _bare_year_trailer_parts(pub, shown, shown_year, parts)


def _meeting_parts(pub: ResolvedPublication, shown: str, date: str) -> list[str]:
    """The meeting trailer with `date` as its date, and the abstract number
    after it unless it would repeat a word (`_meeting_trailer_parts`)."""
    trailer = "; ".join(part for part in (pub.conference_name, date, pub.location)
                        if part)
    parts = [trailer.rstrip('.') + "."]
    if pub.abstract_number and not _repeats_a_word(
            pub.abstract_number, f"{shown} {trailer}", pub.source_text):
        parts.append(pub.abstract_number.rstrip('.') + ".")
    return parts


def _bare_year_trailer_parts(pub: ResolvedPublication, shown: str, shown_year: str,
                             stored: list[str]) -> list[str]:
    """`stored`, the trailer with the stored bare year, with the month and
    days the line writes beside that year (`ResolvedPublication.bare_year_date`)
    in place of the year, and nothing else changed (#1570).

    The days are left off when one of their numbers is already a word of
    another trailer part, and the month too when it would still change
    another part: web228 1120's days are its abstract number as
    well, and printing them dropped that number from the line. Neither is
    printed where it would write a word twice (`_repeats_a_word`).
    """
    written = pub.bare_year_date
    others = _word_counts(" ".join((pub.conference_name, pub.location, pub.abstract_number)))
    date = written.year_month
    if written.days and not any(word in others for word in _word_counts(written.days)):
        date = f"{written.year_month} {written.days}"
    if _repeats_a_word(date, shown_year, pub.source_text):
        return stored
    parts = _meeting_parts(pub, shown, date)
    return parts if parts[1:] == stored[1:] else stored


#: A word of a rendered line, for `_repeats_a_word`. One- and two-letter
#: words are left out: they are initials and labels ("J", "Pt") that an
#: author list prints many times over, not the text a field duplicates.
_COUNTED_WORD_RE = re.compile(r'[^\W_]*\d[^\W_]*|[^\W\d_]{3,}')


def _word_counts(text: str) -> Counter[str]:
    return Counter(_COUNTED_WORD_RE.findall(text))


def _repeats_a_word(added: str, shown: str, source_text: str) -> bool:
    """True when printing `added` beside `shown` writes some word more often
    than the entry's own line does: the added text would duplicate what the
    line already prints (#1570)."""
    shown_counts = _word_counts(shown)
    source_counts = _word_counts(source_text)
    return any(shown_counts[word] + count > source_counts[word]
               for word, count in _word_counts(added).items())


def _identifier_parts(pub: ResolvedPublication) -> list[str]:
    """The `doi:... PMID:... PMCID:...` run, as zero or one part.

    One owner for the punctuation (round-2 review of #481, point 12). Each id
    used to carry its own trailing period and the join then stripped the tail
    back off and re-added one, so two places decided the same character and
    the separator only worked because the strip undid it. The ids are built
    bare, the separator adds the period between them, and one period closes
    the run.
    """
    ids = []
    if pub.doi:
        ids.append(f"doi:{pub.doi}")
    if pub.pmid:
        ids.append(f"PMID:{pub.pmid}")
    if pub.pmcid:
        ids.append(f"PMCID:{pub.pmcid}")
    if not ids:
        return []
    return [". ".join(ids) + "."]


def _format_citation(entry: dict, num: int) -> tuple[str, str | None, list[str]]:
    """Format a publication entry as a numbered Vancouver-style citation.

    Orchestration only: resolve the entry, pick the trailer, join the parts.
    Every question about what the values *are* -- which of an enriched and an
    extracted value wins, whether a stage-4 field is text at all, whether
    stage 5d already wrote the whole citation, how an author list is spelled
    -- is answered by `resolve_publication` before this function sees the
    record (round-4 review of PR #737, points 1/2/3 and 8-15). That is why no
    pipeline key appears below.

    One decision is left, and it is a rendering decision: a chapter in a
    series PubMed indexed as a journal ends in the book trailer and the
    series (#481), a record that names
    a publisher and no journal ends in the book trailer, a meeting with no
    journal, book or publisher in the meeting trailer (#1570), everything else
    in the journal trailer. It is deliberately not two whole-citation "shape"
    renderers, because the source line and the trailer are not chosen by the
    same predicate -- a chapter with no publisher takes the book source line
    and the journal trailer -- and a shape split would have to either
    duplicate the `In:` clause or carry a branch no input can distinguish.

    The taxonomy code is not consulted: a misclassified entry should still
    render as what its own fields say it is.

    Returns:
        (citation_text, target_name, enriched_fields) tuple
    """
    pub = resolve_publication(entry)
    return _citation_text(pub, num), pub.target_name, list(pub.enriched_fields)


def citation_with_stored_year(entry: dict, num: int) -> str:
    """`_format_citation`'s text with a stored bare year printed as stored,
    without the month and days its line writes beside it
    (`ResolvedPublication.bare_year_date`): the citation as it printed before
    #1570 gave the meeting trailer that date. The #1205 planner reads an S8
    row as this, so the date decides nothing it offers."""
    pub = resolve_publication(entry)
    return _citation_text(replace(pub, bare_year_date=WrittenDate()), num)


def _citation_text(pub: ResolvedPublication, num: int) -> str:
    """The numbered citation `_format_citation` gives `pub`."""
    # Stage 5d's LLM already wrote this one, and the resolver already topped
    # it up with the editors/publisher its text omitted (#481).
    if pub.formatted_citation:
        return f"{num}. {pub.formatted_citation}"

    parts = []
    if pub.authors:
        parts.append(pub.authors + ".")
    if pub.title:
        parts.append(_terminated_title(pub.title))
    parts.extend(_source_parts(pub))
    if pub.series:
        parts.extend(_book_trailer_parts(pub))
        parts.extend(_series_parts(pub))
    elif pub.publisher and not pub.journal:
        parts.extend(_book_trailer_parts(pub))
    elif _is_meeting(pub):
        shown = " ".join(parts + _identifier_parts(pub))
        parts.extend(_meeting_trailer_parts(pub, shown))
    else:
        parts.extend(_journal_trailer_parts(pub))
    parts.extend(_identifier_parts(pub))
    return f"{num}. " + " ".join(parts)


def _format_currency(value: object) -> str:
    """Format a value as US currency ($).

    Args:
        value: Number, string with digits, or empty value

    Returns:
        Formatted currency string (e.g., "$14,876") or empty string

    Zero is an amount, not an absence: 0, 0.0 and "0" all render "$0". "" is
    returned for None, an empty or blank string, a bool, and any other type
    that is not a number or a string. `True` and `False` are named here
    because they are `int` subclasses and so would otherwise be amounts -- the
    docstring said "not a number or string at all" through round 3, which did
    not describe them (round-3 review of #481). Parsing goes through
    `decimal.Decimal`, so an amount binary float cannot hold exactly keeps its
    cents, and the fractional branch states its rounding (half-up to two
    places) instead of inheriting the repr's.

    A magnitude past `_CURRENCY_MAX_ADJUSTED_EXPONENT`, and "nan"/"inf", take
    the same fallback an unparseable string takes: the original text, rather
    than an exception raised into a caller that has no handler, or -- the
    round-3 defect that bound now closes -- an unbounded materialisation of the
    digits inside `int()`. Zero is exempt from the bound and renders "$0" at
    any exponent, because `adjusted()` on a zero reports its exponent and not
    0; without the exemption "0E+999999999" came back as its own text, which
    is a genuine zero turned into prose.

    Not total, and deliberately not claimed to be: an `int` at or past
    10**4301 raises ValueError out of the `str(value)` on the way in, above
    `sys.get_int_max_str_digits()`. That conversion sits outside the guarded
    region and stays there, because the fallback the guard returns *is*
    `value_str` -- catching its own construction would leave nothing to return.
    The input is unreachable through `json.loads`, which raises on the same
    limit while parsing the literal, and it raised identically before this
    change (verified against b77d766).
    """
    # `if not value` also swallowed a real $0 (round-2 review of #481, point 4).
    # The check is on type, not truthiness: a bool or a list from raw stage-4
    # JSON is not an amount and must not reach the formatter, which would print
    # its repr into the document.
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal, str)):
        return ''
    if isinstance(value, str) and not value.strip():
        return ''

    # Convert to string and extract numeric portion
    value_str = str(value).strip()

    # If already formatted with $, just return it
    if value_str.startswith('$'):
        return value_str

    # Remove any existing currency symbols, commas, and whitespace
    cleaned = re.sub(r'[$,\s]', '', value_str)

    # Parsing and formatting are guarded together, not just the constructor
    # (round-2 review of #481). `quantize` raises InvalidOperation whenever the
    # result needs more digits than the decimal context allows (28 by default),
    # so a value with 27 or more integer digits and a fraction escaped this
    # function uncaught; the sole caller (`sections/research_support.py`) has no
    # handler, so on the web path that failed the whole run. The magnitude bound
    # below now turns every such value away before `quantize` sees it, which
    # leaves this clause covering what it is really for: `Decimal(cleaned)`
    # signalling InvalidOperation on text that is not a number at all.
    try:
        # Handle cases like "14876" or "14876.00"
        num = Decimal(cleaned)
        if not num.is_finite():
            # Decimal parses "nan" and "inf" as values rather than rejecting
            # them. float parsed them too: "nan" then raised ValueError inside
            # int() and fell through to the original string, while "inf" raised
            # OverflowError, which the except clause did not catch and which
            # escaped this function. Both now return the original string.
            return value_str
        # Zero is an amount at every exponent, and it has to be answered
        # BEFORE the magnitude bound, because `adjusted()` on a zero is its
        # exponent rather than 0: Decimal('0E+999999999').adjusted() is
        # 999999999. The bound would therefore read a genuine zero as
        # oversized and return the raw text "0E+999999999" -- undoing, for
        # that one spelling of zero, the fix two commits earlier in this same
        # PR (a $0 annual direct cost is an amount, not an absence). Answering
        # first cannot reintroduce the hang the bound exists to prevent: a
        # zero has no digits to materialise, and `int()`, `to_integral_value()`
        # and `is_zero()` on Decimal('0E+2000000000') all return in under
        # 30 microseconds. Unreachable through the corpus (no stage-4 cost
        # field is in exponent form) and reachable through the API, which
        # accepts whatever JSON stage 4 wrote.
        if num.is_zero():
            return '$0'
        # Bound the magnitude before anything materialises the digits. This
        # cannot be an exception handler: past this point `int()` does not
        # raise, it runs -- for minutes, on eleven characters of input (see
        # `_CURRENCY_MAX_ADJUSTED_EXPONENT`). `adjusted()` is O(1) and reads
        # only the exponent, so the check is free.
        if num.adjusted() > _CURRENCY_MAX_ADJUSTED_EXPONENT:
            return value_str
        # Format with commas and $ symbol, no decimal places for whole numbers
        if num == num.to_integral_value():
            return f"${int(num):,}"
        return f"${num.quantize(_CURRENCY_CENTS, rounding=ROUND_HALF_UP):,f}"
    except (ValueError, ArithmeticError):
        # ArithmeticError rather than InvalidOperation alone: it is the parent
        # of every decimal signal (InvalidOperation, Overflow) and of
        # OverflowError, so no arithmetic path can leave this function.
        # If we can't parse or format it, return the original value
        return value_str


# An event-status note on a talk or abstract line: "(postponed due to
# COVID-19)", "[Poster session canceled]", "virtual due to ...". No R or S8
# schema field holds it, so stage 4 drops it and a postponed talk renders as
# delivered (NDMRSO: SYWZJA 557, TVZDVF 451/494/496, #1436). The first two
# say the event did not take place as planned (`_NOT_GIVEN_RE`).
_EVENT_CALLED_OFF_WORD = r'postponed|cancell?ed'
_EVENT_STATUS_WORD = rf'(?:{_EVENT_CALLED_OFF_WORD}|virtual(?:ly)?\s+due\s+to)'
_EVENT_STATUS_WORD_RE = re.compile(rf'\b{_EVENT_STATUS_WORD}\b', re.IGNORECASE)
# The whole parenthetical or bracket the status word sits in ...
_BRACKETED_EVENT_STATUS_RE = re.compile(
    rf'[(\[]([^()\[\]]*?\b{_EVENT_STATUS_WORD}\b[^()\[\]]*)[)\]]', re.IGNORECASE)
# ... or, unbracketed, the status word to the end of its clause.
_CLAUSE_EVENT_STATUS_RE = re.compile(
    rf'\b{_EVENT_STATUS_WORD}\b[^.;()\[\]]*', re.IGNORECASE)
_EVENT_STATUS_EDGES = ' \t,;:-–—'


def event_status_note(source_text: str, shown_text: str) -> str:
    """The event-status note in `source_text` ("postponed due to COVID-19"),
    or '' when the line has none or `shown_text` -- what the row or citation
    already prints -- already carries a status word (a title that is about
    cancelled surgery, a 5d citation that kept "[Poster session canceled]")."""
    if not _EVENT_STATUS_WORD_RE.search(source_text or ''):
        return ''
    if _EVENT_STATUS_WORD_RE.search(shown_text or ''):
        return ''
    bracketed = _BRACKETED_EVENT_STATUS_RE.search(source_text)
    match = bracketed.group(1) if bracketed else _CLAUSE_EVENT_STATUS_RE.search(source_text).group(0)
    return match.strip(_EVENT_STATUS_EDGES)


def with_event_status(text: str, source_text: str, shown_text: str = '') -> str:
    """`text` with the source line's event-status note appended in
    parentheses (`event_status_note`); unchanged when there is none to add.
    `shown_text` is anything else the row prints beside `text`."""
    note = event_status_note(source_text, f"{text} {shown_text}")
    return f"{text} ({note})".lstrip() if note else text


# The presentation type an S8 line states: "Poster presentation", "Oral
# session", "(oral)". No S8 schema field holds it, so stage 4 drops it, 5d's
# citation often does too, and a poster then reads the same as a talk
# (LPPQAJ 208, 210, 219, 255, #1570). A "Slide presentation" is a spoken
# type too (JWVTMA 210-230, VFUZUF; #1259).
_POSTER_HEAD = r'(?:e-?)?poster'
_SPOKEN_HEAD = r'oral|podium|platform|plenary|slide'
_POSTER_KIND = r'presentation|session|discussion|abstract|talk'
_SPOKEN_KIND = r'presentation|session|talk|abstract'
#: A type as the line writes it. A poster may stand alone; a spoken type
#: needs its kind ("Oral presentation") or brackets of its own ("(oral)"),
#: because a bare "oral" is as often the subject ("Oral health").
_PRESENTATION_TYPE_RE = re.compile(
    rf'(?<![\w-])(?:{_POSTER_HEAD}(?:\s+(?:{_POSTER_KIND}))?'
    rf'|(?:{_SPOKEN_HEAD})\s+(?:{_SPOKEN_KIND})'
    rf'|(?<=[(\[])(?:{_SPOKEN_HEAD})(?=[)\]]))(?![\w-])', re.IGNORECASE)
#: A talk as a line states one: "Talk" opening the line or a sentence of it,
#: with "presented" or "given", then "at" or "by", after it ("<Title>.  Talk
#: presented at <meeting>"; JWVTMA 204-208, #1259), or "talk" in brackets of
#: its own, as a spoken type may stand ("<meeting>. July 2015. [Talk]";
#: VFUZUF). Only the word "Talk" is the match. "talk" anywhere else is left
#: unread, because titles use it ("A Talk on Larks").
_TALK_GIVEN_RE = re.compile(
    r'(?:^|(?<=[.!?]\s)|(?<=[.!?]\s\s))talk(?=\s+(?:presented|given)\s+(?:at|by)\b)'
    r'|(?<=[(\[])talk(?=[)\]])', re.IGNORECASE)
#: A type's head word as a word of its own, in a title or a citation. "talk"
#: counts here, so a row whose title or citation already says "talk" gets no
#: "(Talk)" note.
_PRESENTATION_HEAD_RE = re.compile(
    rf'(?<![\w-])(?:{_POSTER_HEAD}|{_SPOKEN_HEAD}|talk)(?![\w-])', re.IGNORECASE)
#: An award, a judging or a session role up to two words before a type
#: ("Best poster", "Judges, poster session", "Moderator, oral session"): the
#: type is then not how this work was given.
_AWARD_OR_ROLE_BEFORE_RE = re.compile(
    r'\b(?:best|outstanding|top|award|prize|winner|judge\w*|moderat\w*|chair\w*)'
    r'\W+(?:\w+\W+){0,2}$', re.IGNORECASE)
#: An award right after a type: "Poster award", "Oral presentation competition".
_AWARD_AFTER_RE = re.compile(r'\W*(?:award|prize|competition|winner|judg)', re.IGNORECASE)
#: A word that names a prize, in English, Spanish, Portuguese or French, or
#: a place in one ("2nd place"). Anywhere before a type, it makes the line a
#: prize statement that names the type the prize was in, past the two words
#: `_AWARD_OR_ROLE_BEFORE_RE` reads (#1570 round 3). An ordinal with no
#: "place" numbers a meeting ("2nd Annual"), and "best" or "top" further
#: back is title prose ("best practice"), so neither counts here.
_PRIZE_WORD_RE = re.compile(
    r'\b(?:award\w*|prize\w*|winner\w*|competition\w*|pr[eéê]mio\w*|prix|ganador\w*'
    r'|vencedor\w*|(?:\d+(?:st|nd|rd|th)|first|second|third)\s+place)\b', re.IGNORECASE)
#: The word right before a type in the same clause: only spaces between, no
#: punctuation and no tab, which sets off a CV's columns.
_WORD_BEFORE_RE = re.compile(r'(\w+)[ \u00a0]*$')
#: Words that may stand right before a type without qualifying it: articles
#: and determiners, prepositions, conjunctions ("Accepted for oral
#: presentation", "Presented as a poster", "Abstract and poster"), and
#: "accepted", which says the abstract was taken, not in what format
#: (LPPQAJ 208). A number is a determiner too ("2004 poster").
_UNQUALIFYING_WORDS = frozenset({
    'a', 'an', 'the', 'this', 'that', 'these', 'those', 'each', 'every', 'its', 'their',
    'our', 'my', 'his', 'her', 'your',
    'as', 'at', 'by', 'during', 'for', 'from', 'in', 'into', 'of', 'on', 'to', 'via',
    'with', 'within',
    'and', 'or', 'but', 'nor',
    'accepted'})
#: What may join two types a line names together: nothing, or up to two of
#: "and", "or", "and/or", "&", "/" and a comma.
_TYPE_JOINER = r'(?:\s*(?:and/or|and|or|[&/,])\s*){1,2}|\s+'
#: A spoken type with no kind after it that a line still states as a type:
#: joined to a poster ("oral and poster", "Oral or Poster Presentation",
#: "oral/poster", "Oral Poster", "poster, oral"), or as an "Oral
#: communication" ("Oral Communication/ ePoster session"). A second type
#: beside the poster, so the line does not say which this work was (5PSTCW
#: 188, web204 2616, web228 2162; #1570).
_SPOKEN_HEAD_BESIDE_A_POSTER_RE = re.compile(
    rf'(?<![\w-])(?:(?P<before>{_SPOKEN_HEAD})(?:{_TYPE_JOINER}){_POSTER_HEAD}(?![\w-])'
    rf'|{_POSTER_HEAD}(?:{_TYPE_JOINER})(?P<after>{_SPOKEN_HEAD})(?![\w-])'
    rf'|(?P<communication>{_SPOKEN_HEAD})\s+communication)', re.IGNORECASE)
#: Words that say the meeting or the talk did not take place: the event
#: status words for that (`_EVENT_CALLED_OFF_WORD`), "not held" and
#: "withdrawn". A type would then name a talk nobody gave (FBNZIP 69's
#: "selected for oral presentation ... (not held due to COVID-19
#: pandemic)"; #1570 round 4).
_NOT_GIVEN_RE = re.compile(rf'\b(?:{_EVENT_CALLED_OFF_WORD}|not\s+held|withdrawn)\b',
                           re.IGNORECASE)
#: A presentation a line lists, as "presented at <meeting>" ...
_PRESENTED_AT_RE = re.compile(r'\bpresented\s+at\b', re.IGNORECASE)
#: ... or as "<type> Presentation: <meeting>" or "presentation at <meeting>".
_PRESENTATION_AT_RE = re.compile(r'\bpresentation\s*(?::|at\b)', re.IGNORECASE)


def _lists_several_presentations(text: str) -> bool:
    """True when `text` lists two or more presentations of the work: two
    "presented at" items, two "Presentation:" or "presentation at" items,
    or meeting dates in two different months (`written_month_dates`). The
    type the line states may then be one presentation's only, while the row
    covers them all (YIFJUS 228: a talk at one meeting, a poster at the
    next; #1570 round 4). One item of each kind is one presentation told
    twice ("Poster presentation: presented at ...")."""
    return (len(_PRESENTED_AT_RE.findall(text)) > 1
            or len(_PRESENTATION_AT_RE.findall(text)) > 1
            or len(written_month_dates(text)) > 1)


def _presentation_head(phrase: str) -> str:
    """The type `phrase` names, one spelling per type: "eposter" for
    "e-Poster session", "oral" for "Oral presentation"."""
    return phrase.split()[0].casefold().replace('-', '')


def _presentation_heads(text: str) -> set[str]:
    """Every type `text` names as a word of its own."""
    return {_presentation_head(word) for word in _PRESENTATION_HEAD_RE.findall(text)}


def _is_award_or_role(text: str, match: re.Match[str]) -> bool:
    """True when the type `match` found in `text` names an award, a judging
    or a session role rather than how the work was given."""
    return bool(_AWARD_OR_ROLE_BEFORE_RE.search(text, 0, match.start())
                or _AWARD_AFTER_RE.match(text, match.end()))


def _is_prize_or_qualified(text: str, match: re.Match[str]) -> bool:
    """True when the type `match` found in `text` follows a prize word
    anywhere before it (`_PRIZE_WORD_RE`), or a word right before it in the
    same clause qualifies it ("Short oral presentation", "Scientific Salon
    Oral Presentation"): any word but those `_UNQUALIFYING_WORDS` names or a
    number. Either way the type alone is not what the line says this work
    was: the prize's category, or another format (#1570 round 3)."""
    if _PRIZE_WORD_RE.search(text, 0, match.start()):
        return True
    word = _WORD_BEFORE_RE.search(text, 0, match.start())
    return bool(word) and not (word[1].isdigit() or word[1].casefold() in _UNQUALIFYING_WORDS)


def _spoken_heads_beside_a_poster(text: str) -> set[str]:
    """The spoken types `text` states with no kind of their own
    (`_SPOKEN_HEAD_BESIDE_A_POSTER_RE`), outside an award or role context."""
    return {(match['before'] or match['after'] or match['communication']).casefold()
            for match in _SPOKEN_HEAD_BESIDE_A_POSTER_RE.finditer(text)
            if not _is_award_or_role(text, match)}


def _capitalised(phrase: str) -> str:
    """`phrase` with its first letter capitalised, unless its first word
    already holds a capital ("ePoster session" stays as written; #1570)."""
    if any(char.isupper() for char in phrase.split()[0]):
        return phrase
    return phrase[0].upper() + phrase[1:]


def presentation_type_note(source_text: str, title: str, shown_text: str) -> str:
    """The presentation type `source_text` states ("Poster presentation",
    "Oral"), as the line writes it, capitalised (`_capitalised`), or ''.

    '' when the line states none, or two different types, outside an award,
    judging or session-role context (`_is_award_or_role`): it then does not
    say how this work was given. A spoken type joined to a poster, or an
    "oral communication", is a second type though it has no kind
    (`_spoken_heads_beside_a_poster`). Also '' when the stored `title` or
    `shown_text` -- what the row already prints, its event-status note
    included -- names that type, so the type is never printed twice (#1570).
    And '' when any type the line states follows a prize word or a word that
    qualifies it (`_is_prize_or_qualified`), so a prize's category or a
    qualified format is not printed as how the work was given (#1570 round 3).
    A talk counts only as `_TALK_GIVEN_RE` states it (#1259).
    And '' when the line says the meeting or talk did not take place
    (`_NOT_GIVEN_RE`), or lists several presentations
    (`_lists_several_presentations`) (#1570 round 4).
    """
    if _NOT_GIVEN_RE.search(source_text) or _lists_several_presentations(source_text):
        return ''
    found = [*_PRESENTATION_TYPE_RE.finditer(source_text), *_TALK_GIVEN_RE.finditer(source_text)]
    matches = sorted((match for match in found if not _is_award_or_role(source_text, match)),
                     key=lambda match: match.start())
    heads = {_presentation_head(match[0]) for match in matches}
    heads |= _spoken_heads_beside_a_poster(source_text)
    if (not matches or len(heads) != 1
            or heads & (_presentation_heads(title) | _presentation_heads(shown_text))
            or any(_is_prize_or_qualified(source_text, match) for match in matches)):
        return ''
    return _capitalised(matches[0][0])


#: A four-digit year inside a stored date value: "2005" in "2005-Summer" or
#: "2006-06-21".
_FOUR_DIGIT_YEAR_RE = re.compile(r'(?<!\d)\d{4}(?!\d)')


#: A letter inside a rendered mentee date: "September 1999", "Fall 2018".
_NAMES_A_WORD_RE = re.compile(r'[A-Za-z]')


def _written_in_source(value: str, source_text: str) -> bool:
    """True when `value` appears in `source_text` exactly as stored, not as
    part of a longer number ("1999-02" in "1999-02 PhD", not in "1999-021")
    or of two dotted dates ("2031-08" in "08.2031-08.2034", LFFKVV)."""
    return bool(re.search(rf'(?<![\d/])(?<!\d\.){re.escape(value)}(?![\d/])(?!\.\d)',
                          source_text))


#: The key of the mentee tables' date format in `DATE_FORMATS`: N3A's, and
#: N3B holds the same one (mm/yyyy, the template's own row label).
_MENTEE_DATE_CODE = 'N3A'

#: A month's name or abbreviation as a CV line writes it, a digit allowed
#: right beside it ("May", "Sept", "DEC", "Nov2031"). Read only when
#: capitalised, so the verb "may" is not one.
_MONTH_WORD_RE = re.compile(
    rf"(?<![A-Za-z])(?:{'|'.join(sorted(_MONTH_NAME_TO_NUM, key=len, reverse=True))})(?![A-Za-z])",
    re.IGNORECASE)


def _source_gives_month(month: int, year: str, source_text: str) -> bool:
    """True when `source_text` writes `month`: by name, anywhere in the line
    ("May - July 2031" gives both), or as a number beside `year` ("7/2031",
    "07/01/2031", "7/31", "7/'31", "2031.07"). "2031-07" and "2031/07" are
    not read as one: a CV writes the years 2031 to 2107, or the academic
    year 2031-32, the same way (RXYBVF; see `_mentee_date`).

    Stage 4 stores a season as a month the CV never wrote ("Summer 2031" as
    2031-06 to 2031-08); a stored month the line does not write is not
    printed (owner decision 2026-12-11: never invent a month).
    """
    if any(word[0].isupper() and _MONTH_NAME_TO_NUM[word.lower()] == month
           for word in _MONTH_WORD_RE.findall(source_text)):
        return True
    return bool(re.search(
        rf"(?<![\d/])0?{month}(?:[/.-](?:\d{{1,2}}[/.-])?{year}"         # 7/2031, 07.01.2031
        rf"|/(?:\d{{1,2}}/)?['\u2019]?{year[2:]})(?![\d/])"              # 7/31, 7/1/'31
        rf"|(?<!\d){year}\.0?{month}(?!\d)", source_text))             # 2031.07


def _mentee_date(value: str, source_text: str, *, keep_written: bool = True,
                 keep_month: bool = True) -> str:
    """One date of a mentee period, as mm/yyyy when the CV gave its month
    and as the bare year otherwise.

    The format is `DATE_FORMATS`' for the mentee codes, the template's own
    "Mentoring Period (mm/yyyy-mm/yyyy)" (owner decision 2026-12-11; N2 moved
    the same way in #1710). A stored month prints only when the entry's text
    writes that month (`_source_gives_month`), so a completion, visit or
    class year stage 4 stored with a month or season of its own ("2005-Summer",
    "Summer 2031" as "2031-06") still renders as its year. Each end of a
    range renders the same way, so "2019-08" to "2020-06" reads
    "08/2019-06/2020", not the raw "2019-08-2020-06" (EBYSBC autopsy, class
    E21). `keep_month` off renders the year whatever is stored (see
    `_mentee_range`).

    Two exceptions keep what the CV wrote. A value the source text carries
    verbatim renders as written: "1999-02" there is the author's own
    1999-2002 range, which stage 4 stored as a year-month end date (class 2,
    2026-10-02 s7ab autopsy, RXYBVF), and reading it as a date would state
    a wrong one (`keep_written`; see `_mentee_range` for when it is off).
    A value holding no single four-digit year is rendered as stored rather
    than guessed at.
    """
    if keep_written and _written_in_source(value, source_text):
        return value
    years = _FOUR_DIGIT_YEAR_RE.findall(value)
    if len(years) != 1:
        return value
    month = _parse_date_components(value)[1]
    if keep_month and month and _source_gives_month(month, years[0], source_text):
        return format_date_for_section(value, _MENTEE_DATE_CODE)
    return years[0]


def _mentee_range(start: str, end: str, source_text: str) -> str:
    """A closed mentee period: both ends through `_mentee_date`, one value
    when they then read the same.

    When only one end keeps a month or season the CV wrote ("1999-September
    1999", "Fall 2018-2019"), neither end is kept as written, so the range
    reads in one format (#1432, ZEIGYO, CAGLNY). Both ends written with one
    ("June 1999-September 1999") are left as the CV wrote them.

    After a start that is a year alone, the end's stored month is not
    printed: "2016-06/2018" reads as one ISO month and a stray year, the
    reason N2's range drops it too (`_end_at_start_precision`, #1342).
    """
    keep_written = True
    ends = [_mentee_date(value, source_text) for value in (start, end)]
    if len({bool(_NAMES_A_WORD_RE.search(text)) for text in ends}) > 1:
        keep_written = False
        ends = [_mentee_date(value, source_text, keep_written=False)
                for value in (start, end)]
    first, last = ends
    if _FOUR_DIGIT_YEAR_RE.fullmatch(first):
        last = _mentee_date(end, source_text, keep_written=keep_written, keep_month=False)
    return first if first == last else f"{first}-{last}"


#: A month or season a mentee's expected completion may name: "May", "Sept.", "Fall".
_MONTH_OR_SEASON = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
                    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
                    r"spring|summer|fall|autumn|winter)\.?")
#: A mentee's class year or expected completion as a CV writes it (#2004):
#: "Class of 2028", "expected graduation May 2029", "Anticipated 2030".
_CLASS_OR_EXPECTED_YEAR_RE = re.compile(
    r"\b(?:class\s+of\s+(?P<class_year>(?:19|20)\d{2})"
    r"|(?:expected|anticipated)(?:\s+(?:graduation|completion|defen[cs]e|grad\.?))?"
    r"(?:\s+(?:in|date:?))?(?:\s+" + _MONTH_OR_SEASON + r")?\s+(?P<expected_year>(?:19|20)\d{2}))(?!\d)",
    re.IGNORECASE)
#: Any year from 1900 to 2099 a mentee line writes.
_CENTURY_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _class_year_phrase(period: str, source_text: str) -> str:
    """The source line's one class-of or expected-completion phrase, first
    letter capitalised, when `period` renders only its year ("2028", or
    "2028-present" for an ongoing mentee; "05/2028" when the line names the
    month) and the line writes no other year; '' otherwise (#2004).

    "Class of 2028" cut to "2028" reads as the year the mentorship ran, not
    the year the mentee graduates. A line with two such phrases or a second
    year, and a period that names another year or a range, keep the period.
    """
    phrases = list(_CLASS_OR_EXPECTED_YEAR_RE.finditer(source_text))
    if len(phrases) != 1:
        return ''
    year = phrases[0].group('class_year') or phrases[0].group('expected_year')
    if set(_CENTURY_YEAR_RE.findall(source_text)) != {year}:
        return ''
    # The shapes `_mentee_period` gives one year: alone or after its month,
    # and either open-ended.
    if not re.fullmatch(rf"(?:\d{{2}}/)?{year}(?:-present)?", period):
        return ''
    phrase = ' '.join(phrases[0].group(0).split())
    return phrase[0].upper() + phrase[1:]


def _format_mentee_duration(fields: Mapping[str, Any], *, ongoing: bool,
                            source_text: str) -> str:
    """The Mentoring Period cell of one mentee table: `_mentee_period`, or
    the CV's own class-of or expected-completion phrase when the period
    renders only that phrase's year (`_class_year_phrase`, #2004)."""
    period = _mentee_period(fields, ongoing=ongoing, source_text=source_text)
    return _class_year_phrase(period, source_text) or period


#: A start date that is, whole, a closed period: "07/2031-06/2034" (month and
#: year on both ends, the month one or two digits) or "2031-2034", joined by
#: a hyphen or an en dash with optional spaces around it. Matched with
#: `fullmatch` only: a value with anything else in it is not this shape.
_CLOSED_PERIOD_RE = re.compile(
    r'(?:\d{1,2}/(?:19|20)\d{2}\s*[-\u2013]\s*\d{1,2}/(?:19|20)\d{2}'
    r'|(?:19|20)\d{2}\s*[-\u2013]\s*(?:19|20)\d{2})')


def _mentee_period(fields: Mapping[str, Any], *, ongoing: bool,
                   source_text: str) -> str:
    """The Mentoring Period of one mentee, from its stored dates.

    `ongoing` is the caller's decision that the mentorship is still running
    (stage6/sections/mentoring.py `_is_ongoing_mentorship`). Only then does a
    start date with no end date read as "<start>-present"; a past mentee
    with one date renders that year alone, never an invented open range
    (class 1 of the 2026-10-02 s7ab autopsy: 121 rows on 4 CVs). An end
    date with no start renders the same way; it used to render an empty
    cell (class 2: 72 rows on 5 CVs). `source_text` is the entry's text,
    read only by `_mentee_date`.

    Every date renders through `_mentee_date`, the start of an open range
    and both ends of a closed one (`_mentee_range`) included, and a closed range whose ends
    then read the same is one value: "2011" rather than "2011-2011", and
    "08/2021-12/2021" rather than "2021-08-2021-12" (EBYSBC autopsy, class
    E21). An end date that is a word ("present") passes through as written.

    A start date that is itself a closed period (`_CLOSED_PERIOD_RE`), with
    no end date, already states its end: it renders as stored and never
    gains "-present". The cell read "07/2031-06/2034-present" (VXTRLC).
    """
    start = str(fields.get('start_date') or '').strip()
    end = str(fields.get('end_date') or '').strip()

    if start and end:
        return _mentee_range(start, end, source_text)
    if start and ongoing and not _CLOSED_PERIOD_RE.fullmatch(start):
        return f"{_mentee_date(start, source_text)}-present"
    if start:
        return _mentee_date(start, source_text)
    if end:
        return _mentee_date(end, source_text)
    return ''
