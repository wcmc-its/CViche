"""#481 + #659: `_format_citation` (`stage6/formatting/values.py`) drops a
book/chapter's editors and publisher, and crashes on an explicit-None
`extracted_fields`.

#481's own 843-value figure is measured over a different, larger corpus;
re-measured on the 66-CV local farm the premise "the prompt never asks for
editors/publisher" is false -- stage 5d's prompt already asks, and most
stage-5d-formatted entries already carry both in their `formatted_citation`
text (see the PR body for the farm numbers). What the farm's one exception
(HU4DXA's "Welcome to Parenting" entry, publisher "GNYHA") shows is that the
LLM sometimes drops one, and nothing downstream can add it back -- stage 5d's
own copy-back list (`stage_5d_citation_formatter.py:355`) never writes
`editors`/`publisher` onto the entry, so a later pass has no field to read.

Two independent gaps, four cases:

1. The non-stage-5d fallback branch (`_format_citation`'s ``elif book_title``
   and trailer) never read `editors`/`publisher` at all -- a synthetic-only
   defect on this farm, since every farm S3/S4 entry is stage-5d-formatted.
2. The stage-5d path's safety net: append an extracted publisher/editors the
   LLM's own formatted text does not already reference, using a whole-word
   casefolded token test so a reworded-but-present value isn't duplicated.
3. `extracted_fields` explicit `None` (#659, one of eleven sites the issue
   names; this is the `_format_citation` site -- `values.py:24` as it stands
   on `origin/dev` -- only. The other ten, all under `stage6/sections/`, are
   sibling PRs in this wave.)

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_bibliography_editors_publisher.py -p no:cacheprovider
"""

import inspect
import os
import subprocess
import sys
from decimal import ROUND_HALF_UP, Decimal

import pytest

from unified_pipeline.stage6.formatting import values as values_module
from unified_pipeline.stage6.formatting.values import (
    _format_citation,
    _format_currency,
    _format_mentee_duration,
    presentation_type_note,
)


def _entry(fields, enrichment=None, enriched=None):
    return {
        'extracted_fields': fields,
        'enrichment_data': enrichment or {},
        'enriched_fields': enriched or [],
    }


# ---------------------------------------------------------------------------
# #659: extracted_fields explicit None
# ---------------------------------------------------------------------------

def test_format_citation_none_extracted_fields_does_not_raise():
    """Positive control (#659): raises AttributeError on dev (on `origin/dev`
    this line is `values.py:24`, `entry.get('extracted_fields', {})`, which
    returns None -- not the default -- when the key is present and explicitly
    None)."""
    entry = {'extracted_fields': None, 'enrichment_data': {}, 'enriched_fields': []}

    citation, target_name, enriched_fields = _format_citation(entry, 1)

    assert citation.startswith('1. ')
    assert target_name is None
    assert enriched_fields == []


def test_format_citation_none_enrichment_data_does_not_raise():
    """The same #659 defect on the adjacent line: `enrichment_data` carrying
    an explicit None reaches `enrichment.get('pubmed_authors')` and raises
    AttributeError. Asked for in round-2 review of this PR."""
    entry = {
        'extracted_fields': {'authors': 'Smith J', 'year': '2021'},
        'enrichment_data': None,
        'enriched_fields': [],
    }

    citation, _, enriched_fields = _format_citation(entry, 1)

    assert citation == '1. Smith J. 2021.'
    assert enriched_fields == []


def test_format_citation_none_enriched_fields_is_returned_as_an_empty_list():
    """Third line of the same trio: an explicit None `enriched_fields` was
    returned to the caller as None, and every caller iterates it."""
    entry = {
        'extracted_fields': {'authors': 'Smith J', 'year': '2021'},
        'enrichment_data': {},
        'enriched_fields': None,
    }

    _, _, enriched_fields = _format_citation(entry, 1)

    assert enriched_fields == []


def test_format_citation_missing_extracted_fields_key_still_works():
    """The pre-existing default-args case (no key at all) keeps working
    after the guard changes from a dict default to `or {}`."""
    entry = {'enrichment_data': {}, 'enriched_fields': []}

    citation, target_name, enriched_fields = _format_citation(entry, 3)

    assert citation == '3. '


# ---------------------------------------------------------------------------
# #481: the non-stage-5d fallback branch -- S4 book chapters
# ---------------------------------------------------------------------------

def test_fallback_s4_entry_renders_book_title_editors_and_publisher():
    """Positive control: a non-enriched S4 entry (book_title/editors/
    publisher all set, no journal, no stage-5d formatted_citation) currently
    drops editors and publisher entirely on dev -- FAILS on dev."""
    fields = {
        'authors': 'Smith J, Doe A',
        'year': '2021',
        'book_title': 'The Big Book of Pediatrics',
        'editors': 'Editor X, Editor Y',
        'publisher': 'Acme Press',
        'pages': '10-20',
        'target_name': 'Smith J',
    }

    citation, _, _ = _format_citation(_entry(fields), 5)

    assert 'In: Editor X, Editor Y, eds. The Big Book of Pediatrics.' in citation
    assert 'Acme Press; 2021:10-20.' in citation


def test_fallback_s4_entry_without_editors_omits_the_eds_clause():
    """editors is optional -- when stage 4 didn't extract it, the book_title
    line stays the plain "In: Book Title." form rather than rendering an
    empty ", eds." clause."""
    fields = {
        'authors': 'Smith J',
        'year': '2021',
        'book_title': 'The Big Book of Pediatrics',
        'publisher': 'Acme Press',
        'target_name': 'Smith J',
    }

    citation, _, _ = _format_citation(_entry(fields), 5)

    assert 'In: The Big Book of Pediatrics.' in citation
    assert ', eds.' not in citation
    assert 'Acme Press; 2021.' in citation


def test_fallback_s4_entry_renders_the_chapter_title_stage4_actually_wrote():
    """#728. Stage 4's S4 schema writes `chapter_title`, not `title`, so the
    fields below are the real shape of 53 farm book chapters -- and before
    this fix every one of them rendered the book and lost the chapter.

    The chapter title takes the title slot, ahead of the `In:` clause, which
    is where a Vancouver chapter citation puts it."""
    fields = {
        'authors': 'Smith J, Doe A',
        'year': '2021',
        'chapter_title': 'The Chapter That Was Lost',
        'book_title': 'The Big Book of Pediatrics',
        'editors': 'Editor X',
        'publisher': 'Acme Press',
        'pages': '10-20',
    }

    citation, _, _ = _format_citation(_entry(fields), 5)

    assert citation == (
        '5. Smith J, Doe A. The Chapter That Was Lost. '
        'In: Editor X, eds. The Big Book of Pediatrics. Acme Press; 2021:10-20.')


def test_an_s4_entry_carrying_both_titles_renders_the_chapter_once():
    """The 42 farm S4 entries that do carry a `title` (stage 5d writes one
    back). The fall-through must not append a second copy of the chapter."""
    fields = {
        'authors': 'Smith J',
        'year': '2021',
        'title': 'The Chapter That Was Lost',
        'chapter_title': 'The Chapter That Was Lost',
        'book_title': 'The Big Book of Pediatrics',
    }

    citation, _, _ = _format_citation(_entry(fields), 6)

    assert citation.count('The Chapter That Was Lost') == 1
    assert citation == (
        '6. Smith J. The Chapter That Was Lost. '
        'In: The Big Book of Pediatrics. 2021.')


def test_a_chapter_title_does_not_displace_an_article_title():
    """A stray `chapter_title` on an entry that has its own title changes
    nothing -- the guard is which value is empty, not which code the entry
    carries."""
    fields = {
        'authors': 'Smith J',
        'title': 'A Paper',
        'journal': 'NEJM',
        'year': '2021',
        'chapter_title': 'Not This One',
    }

    citation, _, _ = _format_citation(_entry(fields), 7)

    assert citation == '7. Smith J. A Paper. NEJM. 2021.'
    assert 'Not This One' not in citation


def test_fallback_s4_entry_without_publisher_matches_pre_fix_trailer():
    """No publisher -> the trailer is the original plain Year:Pages form,
    unchanged from before this fix."""
    fields = {
        'authors': 'Smith J',
        'year': '2021',
        'book_title': 'The Big Book of Pediatrics',
        'pages': '10-20',
        'target_name': 'Smith J',
    }

    citation, _, _ = _format_citation(_entry(fields), 5)

    assert citation == '5. Smith J. In: The Big Book of Pediatrics. 2021:10-20.'


# ---------------------------------------------------------------------------
# #481: the non-stage-5d fallback branch -- S3 books (no book_title field)
# ---------------------------------------------------------------------------

def test_fallback_s3_entry_renders_title_and_publisher():
    """S3 (books) has no `book_title` field -- its own `title` already
    renders via the generic title branch. This only has to stop dropping
    `publisher` from the trailer; it must not duplicate the title as a
    second "In: ..." clause."""
    fields = {
        'authors': 'Smith J',
        'year': '2019',
        'title': 'My Book',
        'publisher': 'Acme Press',
        'target_name': 'Smith J',
    }

    citation, _, _ = _format_citation(_entry(fields), 6)

    assert citation == '6. Smith J. My Book. Acme Press; 2019.'
    assert citation.count('My Book') == 1
    assert 'In:' not in citation


def test_fallback_journal_present_ignores_publisher():
    """A journal article (S1/S2/S6) that happens to also carry a stray
    `publisher` key must not switch to the book trailer -- journal wins,
    exactly as before this fix."""
    fields = {
        'authors': 'Smith J',
        'year': '2021',
        'journal': 'NEJM',
        'volume': '10',
        'issue': '2',
        'pages': '1-5',
        'publisher': 'Should Not Appear',
        'target_name': 'Smith J',
    }

    citation, _, _ = _format_citation(_entry(fields), 7)

    assert citation == '7. Smith J. NEJM. 2021;10(2):1-5.'
    assert 'Should Not Appear' not in citation


def test_fallback_journal_beats_a_book_title_on_the_same_entry():
    """The source line is one slot and the journal owns it. An entry
    carrying both -- a misclassified chapter, or an article whose stage-4
    extraction picked up a series title -- renders the journal and no "In:"
    clause.

    Added after a mutation check: swapping the two branches changed 3 farm
    entries and no test, so the precedence was load-bearing and unpinned."""
    fields = {
        'authors': 'Smith J',
        'year': '2021',
        'journal': 'NEJM',
        'book_title': 'A Book That Must Not Appear',
        'editors': 'Editor X',
    }

    citation, _, _ = _format_citation(_entry(fields), 16)

    assert citation == '16. Smith J. NEJM. 2021.'
    assert 'In:' not in citation
    assert 'A Book That Must Not Appear' not in citation


def test_fallback_title_ending_in_a_period_does_not_double_it():
    """The renderer owns the period after the title, so a stage-4 title that
    already ends in one must not render "A Paper..".

    Also from the mutation check: dropping the `rstrip('.')` changed 2,523 of
    the 20,582 farm entries and no test at all -- titles arrive with their
    own terminal period that often."""
    fields = {'authors': 'Smith J', 'title': 'A Paper.', 'journal': 'NEJM'}

    citation, _, _ = _format_citation(_entry(fields), 17)

    assert citation == '17. Smith J. A Paper. NEJM.'


@pytest.mark.parametrize('title,expected', [
    ('A Paper', '1. A Paper. NEJM.'),
    ('A Paper.', '1. A Paper. NEJM.'),
    ('A Paper...', '1. A Paper. NEJM.'),
    ('Is it a paper?', '1. Is it a paper? NEJM.'),
    ('A paper!', '1. A paper! NEJM.'),
    ('Is it a paper?.', '1. Is it a paper? NEJM.'),
    ('.', '1. . NEJM.'),
])
def test_title_terminal_punctuation_table(title, expected):
    """Only a period is stripped, and every trailing period is. A title that
    then ends in "?" or "!" keeps its own mark and gains no "." (#2069: the
    renderer used to print "Is it a paper?.")."""
    citation, _, _ = _format_citation(
        _entry({'title': title, 'journal': 'NEJM'}), 1)

    assert citation == expected


# ---------------------------------------------------------------------------
# #1570: the non-stage-5d fallback for an S8 meeting keeps its meeting and place
# ---------------------------------------------------------------------------

#: An S8 talk as stage 4 writes it: the S8 schema has `conference_name` and
#: `location` and no journal, volume or pages (YUYVIG SIJYJZ 732's shape).
_S8_MEETING_FIELDS = {
    'year': '2004',
    'title': 'A Talk on Larks',
    'conference_name': 'Annual Meeting of the Quillfern Society',
    'location': 'Larchmere, ZZ',
}


def test_fallback_s8_entry_renders_its_meeting_and_place():
    """Before #1570 this rendered "A Talk on Larks. 2004." -- the meeting and
    the place were dropped, so stage 5d could not reject a citation without
    the line losing them. Same order as stage 5d's own S8 format."""
    citation, _, _ = _format_citation(_entry(dict(_S8_MEETING_FIELDS)), 3)

    assert citation == ('3. A Talk on Larks. Annual Meeting of the Quillfern '
                        'Society; 2004; Larchmere, ZZ.')


def test_fallback_s8_entry_with_authors_keeps_them_first():
    fields = dict(_S8_MEETING_FIELDS, authors='Rook J, Sable M')

    citation, _, _ = _format_citation(_entry(fields), 4)

    assert citation == ('4. Rook J, Sable M. A Talk on Larks. Annual Meeting of '
                        'the Quillfern Society; 2004; Larchmere, ZZ.')


@pytest.mark.parametrize('dropped,expected', [
    ('location', '5. A Talk on Larks. Annual Meeting of the Quillfern Society; 2004.'),
    ('conference_name', '5. A Talk on Larks. 2004; Larchmere, ZZ.'),
    ('year', '5. A Talk on Larks. Annual Meeting of the Quillfern Society; Larchmere, ZZ.'),
])
def test_fallback_s8_entry_omits_only_the_part_it_lacks(dropped, expected):
    fields = dict(_S8_MEETING_FIELDS)
    del fields[dropped]

    citation, _, _ = _format_citation(_entry(fields), 5)

    assert citation == expected


@pytest.mark.parametrize('field,value,expected', [
    ('location', 'Washington, D.C.',
     '9. A Talk on Larks. Annual Meeting of the Quillfern Society; 2004; '
     'Washington, D.C.'),
    ('location', 'Johns Hopkins Univ.',
     '9. A Talk on Larks. Annual Meeting of the Quillfern Society; 2004; '
     'Johns Hopkins Univ.'),
    ('location', 'Larchmere, ZZ...',
     '9. A Talk on Larks. Annual Meeting of the Quillfern Society; 2004; '
     'Larchmere, ZZ.'),
])
def test_fallback_s8_trailer_ending_in_a_period_does_not_double_it(
        field, value, expected):
    """The renderer owns the trailer's closing period, as it owns the
    title's: a place that already ends in one must not render "D.C..".
    The verifier's $0 A/B over the 895 stored 5d artifacts found 17 S-code
    fallback lines ending in ".." (IEUPKK 321 "Washington D.C..")."""
    fields = dict(_S8_MEETING_FIELDS, **{field: value})

    citation, _, _ = _format_citation(_entry(fields), 9)

    assert citation == expected


def test_fallback_s8_trailer_without_location_ending_in_a_period():
    """With no place, the meeting name is the last part and gets the same
    single period."""
    fields = dict(_S8_MEETING_FIELDS, conference_name='Larks Soc.')
    del fields['location']
    del fields['year']

    citation, _, _ = _format_citation(_entry(fields), 10)

    assert citation == '10. A Talk on Larks. Larks Soc.'


def test_fallback_meeting_with_a_journal_keeps_the_journal_shape():
    """An abstract PubMed matched to a journal supplement renders as the
    article it is: the journal owns the source line, unchanged by #1570."""
    citation, _, _ = _format_citation(_entry(
        dict(_S8_MEETING_FIELDS, volume='12', pages='S3'),
        enrichment={'pubmed_journal': 'Biol Larks'}), 6)

    assert citation == '6. A Talk on Larks. Biol Larks. 2004;12:S3.'


def test_fallback_meeting_with_a_book_title_keeps_the_in_clause_alone():
    """A proceedings volume stage 4 named as a book renders its `In:` clause
    and the plain trailer, as before #1570, never a second source after it."""
    citation, _, _ = _format_citation(_entry(
        dict(_S8_MEETING_FIELDS, book_title='Proceedings of Larks')), 8)

    assert citation == '8. A Talk on Larks. In: Proceedings of Larks. 2004.'


def test_fallback_record_with_a_publisher_keeps_the_book_trailer():
    """A record naming a publisher takes the book trailer even when it also
    carries a place: #1570 adds the meeting shape for a record with no
    journal, book or publisher only."""
    fields = {'title': 'My Book', 'publisher': 'Acme Press', 'year': '2019',
              'location': 'Larchmere, ZZ'}

    citation, _, _ = _format_citation(_entry(fields), 7)

    assert citation == '7. My Book. Acme Press; 2019.'


# ---------------------------------------------------------------------------
# #1570: the S8 fallback also keeps the abstract number and the month the
# entry's own line writes (YUYVIG IXJMKS 267, QQGKXR 158/159, SQMWHM 425)
# ---------------------------------------------------------------------------

def _s8_entry(fields, text):
    return dict(_entry(fields), text=text)


def test_fallback_s8_entry_renders_an_abstract_number_its_line_writes():
    """IXJMKS 267's shape: stage 4 put "K-20" in `abstract_number`, which no
    renderer printed, so the fallback lost it where the 5d citation kept it."""
    fields = dict(_S8_MEETING_FIELDS, abstract_number='K-20')
    text = ('A Talk on Larks. Annual Meeting of the Quillfern Society, '
            'Larchmere, ZZ, 2004, K-20')

    citation, _, _ = _format_citation(_s8_entry(fields, text), 3)

    assert citation == ('3. A Talk on Larks. Annual Meeting of the Quillfern '
                        'Society; 2004; Larchmere, ZZ. K-20.')


def test_fallback_s8_entry_drops_an_abstract_number_that_is_the_list_number():
    """ECXGAT 369/489: stage 4 stored the CV's own list number "56." as the
    abstract number. Printed, it would read as a number the CV never gave
    this abstract."""
    fields = dict(_S8_MEETING_FIELDS, abstract_number='56')
    text = '56. A Talk on Larks. Annual Meeting of the Quillfern Society, 2004'

    citation, _, _ = _format_citation(_s8_entry(fields, text), 3)

    assert citation == ('3. A Talk on Larks. Annual Meeting of the Quillfern '
                        'Society; 2004; Larchmere, ZZ.')


@pytest.mark.parametrize('year,text,expected_date', [
    # QQGKXR 158: "(October 2023)", stored as "2023-10".
    ('2023-10', 'Rook J (October 2023). A Talk on Larks.', '2023 October'),
    # SQMWHM 425: "12 September 2018", stored as "2018-09-12".
    ('2018-09-12', 'A Talk on Larks. Larchmere, 12 September 2018.', '2018 September 12'),
    # A month the line abbreviates keeps the line's spelling.
    ('2023-11', 'A Talk on Larks. Nov. 2023.', '2023 Nov'),
    # The line names no month: the stored value renders as it always did.
    ('2011-06', '06/2011 A Talk on Larks.', '2011-06'),
    # #1570 round 3: a bare stored year takes the month and days the line
    # writes beside it, unless they end a range from another month.
    ('2023', 'Rook J. A Talk on Larks. Larchmere, 21-24 October 2023.', '2023 October 21-24'),
    ('2012', 'A Talk on Larks. Larchmere, September 30 - October 3, 2012.', '2012'),
    # A journal locator anywhere before the date: the month may be the issue's.
    ('2008', 'A Talk on Larks. Biol Larks 12(3):45-67, 2008 (presented at the Annual '
             'Meeting, Larchmere, May 1, 2008).', '2008'),
    # web204 2363's shape: "Part 1" numbers the issue, "6" is the day.
    ('2006', 'A Talk on Larks. Annual Meeting, Larchmere, Part 2 MAR 8 2006.', '2006 MAR 8'),
])
def test_fallback_s8_meeting_date_uses_the_month_its_line_writes(year, text, expected_date):
    fields = dict(_S8_MEETING_FIELDS, year=year)

    citation, _, _ = _format_citation(_s8_entry(fields, text), 4)

    assert citation == ('4. A Talk on Larks. Annual Meeting of the Quillfern '
                        f'Society; {expected_date}; Larchmere, ZZ.')


@pytest.mark.parametrize('extra,text,expected_tail', [
    # web198 91: the title already prints "LB-043".
    ({'title': 'Abstract LB-043: A Talk on Larks', 'abstract_number': 'LB-043'},
     'Abstract LB-043: A Talk on Larks. Annual Meeting, Larchmere, 2004',
     'Abstract LB-043: A Talk on Larks. Annual Meeting of the Quillfern Society; 2004; Larchmere, ZZ.'),
    # web47 338: a garbled `doi` already prints "s223".
    ({'doi': 'Acad Emerg Med 2004;21(s1):s223', 'abstract_number': 's223'},
     'A Talk on Larks. Annual Meeting, Larchmere, 2004. Acad Emerg Med 2004;21(s1):s223',
     'A Talk on Larks. Annual Meeting of the Quillfern Society; 2004; Larchmere, ZZ. '
     'doi:Acad Emerg Med 2004;21(s1):s223.'),
    # RXYBVF 425: the place already prints the year the number repeats.
    ({'location': 'Larchmere, May 2-4, 2004', 'abstract_number': '2004 10 (Pt 2): 636-43'},
     'A Talk on Larks. Annual Meeting, Larchmere, May 2-4, 2004, Larks 2004 10 (Pt 2): 636-43',
     'A Talk on Larks. Annual Meeting of the Quillfern Society; 2004; Larchmere, May 2-4, 2004.'),
])
def test_fallback_s8_entry_prints_no_abstract_number_the_line_already_prints(
        extra, text, expected_tail):
    """#1570 round 2: printed again after the trailer, the number would be
    the same source text twice."""
    fields = dict(_S8_MEETING_FIELDS, **extra)

    citation, _, _ = _format_citation(_s8_entry(fields, text), 3)

    assert citation == f'3. {expected_tail}'


def test_fallback_s8_entry_keeps_an_abstract_number_its_line_writes_twice():
    """The rule is against repeating the line, not against a word recurring:
    a line that writes "12" twice may print it twice."""
    fields = dict(_S8_MEETING_FIELDS, title='A Talk on 12 Larks', abstract_number='12')
    text = 'A Talk on 12 Larks. Annual Meeting, Larchmere, 2004, abstract 12'

    citation, _, _ = _format_citation(_s8_entry(fields, text), 3)

    assert citation.endswith('; 2004; Larchmere, ZZ. 12.')


def test_fallback_s8_entry_initials_do_not_count_as_a_repeat():
    """An author list prints initials many times over ("Rook J, Wren J"),
    more often than a line that spells the names out; the "J" of "J-5" is
    not a repeat of them."""
    fields = dict(_S8_MEETING_FIELDS, authors='Rook J, Wren J', abstract_number='J-5')
    text = 'Jay Rook, Jo Wren. A Talk on Larks. Annual Meeting, 2004, J-5'

    citation, _, _ = _format_citation(_s8_entry(fields, text), 3)

    assert citation.endswith('; 2004; Larchmere, ZZ. J-5.')


def test_fallback_s8_meeting_month_the_place_already_prints_keeps_the_stored_date():
    """A stored "2004-05" whose month the place already writes ("Larchmere,
    2-4 May 2004") prints the stored value, not "May" twice."""
    fields = dict(_S8_MEETING_FIELDS, year='2004-05', location='Larchmere, 2-4 May 2004')
    text = 'A Talk on Larks. Annual Meeting, Larchmere, 2-4 May 2004'

    citation, _, _ = _format_citation(_s8_entry(fields, text), 3)

    assert citation.endswith('Society; 2004-05; Larchmere, 2-4 May 2004.')


def test_fallback_s8_bare_year_month_the_place_already_prints_stays_the_year():
    """#1570 round 3: a bare stored year takes the same repeat check, so a
    place that already writes "2-4 May 2004" keeps "2004" alone."""
    fields = dict(_S8_MEETING_FIELDS, location='Larchmere, 2-4 May 2004')
    text = 'A Talk on Larks. Annual Meeting, Larchmere, 2-4 May 2004'

    citation, _, _ = _format_citation(_s8_entry(fields, text), 3)

    assert citation.endswith('Society; 2004; Larchmere, 2-4 May 2004.')


@pytest.mark.parametrize('extra,text,expected_tail', [
    # web228 1120's shape: the days "12-12" are the abstract number too, and
    # printed beside the month they dropped it; the month alone keeps it.
    ({'abstract_number': '12-12'},
     'A Talk on Larks. Oral, Annual Meeting 12-12 Jun 2017, Larchmere, ZZ.',
     'Society; 2017 Jun; Larchmere, ZZ. 12-12.'),
    # Days no other part prints are printed, and the number with them.
    ({'abstract_number': 'K-20'},
     'A Talk on Larks. Annual Meeting 17-19 Jun 2017, Larchmere, ZZ, K-20.',
     'Society; 2017 Jun 17-19; Larchmere, ZZ. K-20.'),
    # A day the meeting's name or its place already prints: the month alone.
    ({'conference_name': 'Quillfern Meeting 17'},
     'A Talk on Larks. Quillfern Meeting 17, Larchmere, ZZ, 17-19 Jun 2017.',
     'Quillfern Meeting 17; 2017 Jun; Larchmere, ZZ.'),
    ({'location': 'Larchmere 19, ZZ'},
     'A Talk on Larks. Annual Meeting, Larchmere 19, ZZ, 17-19 Jun 2017.',
     'Society; 2017 Jun; Larchmere 19, ZZ.'),
    # The month alone would still drop the number: the stored year stays.
    ({'abstract_number': '17 Jun'},
     'A Talk on Larks. Annual Meeting 17 Jun 2017, Larchmere, ZZ.',
     'Society; 2017; Larchmere, ZZ. 17 Jun.'),
])
def test_fallback_s8_bare_year_date_changes_no_other_trailer_part(extra, text, expected_tail):
    """#1570 fix round: the line's month and days replace the stored bare
    year and change nothing else in the trailer."""
    fields = dict(_S8_MEETING_FIELDS, year='2017', **extra)

    citation, _, _ = _format_citation(_s8_entry(fields, text), 3)

    assert citation.endswith(expected_tail)


def test_fallback_journal_trailer_prints_no_abstract_number():
    """An abstract PubMed matched to a journal supplement is cited as the
    article: its volume and pages, not a meeting's abstract number."""
    fields = dict(_S8_MEETING_FIELDS, volume='12', pages='S3', abstract_number='W59')

    citation, _, _ = _format_citation(dict(
        _s8_entry(fields, 'W59. A Talk on Larks. Biol Larks 12:S3, 2004.'),
        enrichment_data={'pubmed_journal': 'Biol Larks'}), 6)

    assert citation == '6. A Talk on Larks. Biol Larks. 2004;12:S3.'


# ---------------------------------------------------------------------------
# #481: the stage-5d safety net (the HU4DXA "GNYHA" case)
# ---------------------------------------------------------------------------

def test_stage5d_entry_with_missing_publisher_token_gets_it_appended():
    """The exact HU4DXA "Welcome to Parenting" shape: stage 5d formatted the
    citation without the "GNYHA" publisher token anywhere in the text, even
    though stage 4 extracted it. The editors string ("Melanie Wilson Taylor;
    Susan Bostwick; Evelyn Lipper") IS referenced -- its surnames (Wilson,
    Taylor, Bostwick, Lipper) already appear in the LLM's abbreviated author
    list -- so only publisher is added, not a redundant editors clause. It
    goes in front of the year, where Vancouver puts a book's publisher, not
    after it."""
    fields = {
        'authors': 'Taylor MW, Bostwick S, Lipper E',
        'editors': 'Melanie Wilson Taylor; Susan Bostwick; Evelyn Lipper',
        'year': '2010',
        'title': 'Welcome to Parenting',
        'publisher': 'GNYHA',
        'target_name': 'Susan Bostwick',
        'formatted_citation': (
            'Wilson Taylor M, Bostwick S, Lipper E. Welcome to parenting. 2010.'
        ),
        'formatting_source': 'stage_5d_llm',
    }

    citation, target_name, _ = _format_citation(_entry(fields), 2)

    assert citation == (
        '2. Wilson Taylor M, Bostwick S, Lipper E. Welcome to parenting. GNYHA; 2010.'
    )
    assert target_name == 'Susan Bostwick'


def test_stage5d_entry_with_publisher_already_present_is_untouched():
    """Negative control, same farm CV: the "AAP Breastfeeding Resident
    Curriculum" entry's formatted_citation already spells out the publisher
    in full ("American Academy of Pediatrics") -- nothing is appended."""
    fields = {
        'authors': 'Chairperson LF, Developer SBEAC',
        'editors': None,
        'year': '2008',
        'title': 'AAP Breastfeeding Resident Curriculum',
        'publisher': 'American Academy of Pediatrics',
        'target_name': 'Susan Bostwick',
        'formatted_citation': (
            'Feldman-Winter L, Bostwick S, et al. AAP Breastfeeding Resident '
            'Curriculum. e-published. American Academy of Pediatrics; 2008.'
        ),
        'formatting_source': 'stage_5d_llm',
    }
    expected = '1. ' + fields['formatted_citation']

    citation, _, _ = _format_citation(_entry(fields), 1)

    assert citation == expected


def test_stage5d_entry_with_non_ascii_publisher_already_present_is_untouched():
    """A publisher whose only significant token is non-ASCII ("Müller") must
    still count as already present -- the old `[A-Za-z0-9]+` token regex
    could not match the "ü", so the token test always failed and the
    already-present publisher was appended a second time
    ("... Müller; 2020. Müller.")."""
    fields = {
        'publisher': 'Müller',
        'formatted_citation': 'Smith J. A Chapter. In: Müller; 2020.',
        'formatting_source': 'stage_5d_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 6)

    assert citation == '6. Smith J. A Chapter. In: Müller; 2020.'


def test_stage5d_entry_with_reworded_publisher_is_not_duplicated():
    """A publisher reworded rather than dropped ("Springer" standing in for
    "Springer-Verlag, NY") must still count as present -- this is what the
    narrow, whole-word token test exists to protect against appending
    twice."""
    fields = {
        'publisher': 'Springer-Verlag, NY',
        'formatted_citation': 'Smith J. A Chapter. In: Springer; 2021.',
        'formatting_source': 'stage_5d_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 4)

    assert citation == '4. Smith J. A Chapter. In: Springer; 2021.'


def test_stage5d_entry_with_no_editors_or_publisher_fields_is_untouched():
    """No extracted editors/publisher at all (e.g. a journal article stage 5d
    formatted) -- nothing to append, citation passes through unchanged."""
    fields = {
        'formatted_citation': 'Smith J. A Paper. NEJM. 2021;10(2):1-5.',
        'formatting_source': 'stage_5d_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 9)

    assert citation == '9. Smith J. A Paper. NEJM. 2021;10(2):1-5.'


# ---------------------------------------------------------------------------
# #481: stop words at the wire -- the unit table is in
# test_stage6_citation_matching.py, which owns the matcher itself
# ---------------------------------------------------------------------------

def test_stage5d_editors_matching_only_on_a_stopword_are_appended():
    """The wire case, not just the helper: an editors value whose only
    overlap with the LLM's citation is the word "and" must still be treated
    as missing and added, after the citation's "In: ". This is the entry
    shape #481 exists for."""
    fields = {
        'editors': 'M. Moaddel and M. Gelfand',
        'formatted_citation': 'Roe K. Family and modernity. In: Book. 2008.',
        'formatting_source': 'stage_5d_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 8)

    assert citation == (
        '8. Roe K. Family and modernity. In: M. Moaddel and M. Gelfand, eds. '
        'Book. 2008.'
    )


# ---------------------------------------------------------------------------
# #481: a non-string stage-4 value must not reach the safety net's regex
# ---------------------------------------------------------------------------

def test_stage5d_non_string_editors_value_is_skipped_not_rendered():
    """Stage 4 is raw LLM-shaped JSON with no schema enforcement, so
    `editors` can arrive as a list. `_value_referenced` would raise TypeError
    on it (`re.findall` over a list); `resolve_publication` turns a non-string
    value into `''` before the safety net is called, so the citation is left
    exactly as stage 5d wrote it."""
    fields = {
        'editors': ['Smith A', 'Jones B'],
        'publisher': 'Acme Press',
        'formatted_citation': 'Doe J. A Chapter. In: Book. Acme Press; 2020.',
        'formatting_source': 'stage_5d_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 10)

    assert citation == '10. Doe J. A Chapter. In: Book. Acme Press; 2020.'


# ---------------------------------------------------------------------------
# PR #737 round 4, points 1/2/10/11/14: what the renderer is allowed to know
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('literal', [
    'extracted_fields', 'enrichment_data', 'formatting_source', 'stage_5d_llm',
])
def test_the_renderer_module_names_no_pipeline_key(literal):
    """Points 2/10/11 as a check rather than a claim.

    The renderer receives already-reconciled structured data, so no stage
    key, no enrichment key and no formatting-source value may appear in its
    source at all -- not in code, not in a comment that would tempt the next
    reader to reach for one. `stage6/normalization/publication.py` is the
    only module in stage 6 that reads those shapes."""
    source = inspect.getsource(values_module)

    assert literal not in source


def test_rendering_does_not_normalize_author_names(monkeypatch):
    """Point 14 at the wire: `_normalize_author_names` used to be called from
    inside the assembly loop, which made rendering more than representational.
    Rendering a whole citation must now call it exactly once, from the
    resolver, before any part is assembled."""
    from unified_pipeline.stage6.normalization import publication

    calls = []
    real = publication._normalize_author_names

    def counting(authors):
        calls.append(authors)
        return real(authors)

    monkeypatch.setattr(publication, '_normalize_author_names', counting)

    citation, _, _ = _format_citation(_entry({
        'authors': 'Kelly, R, Pirog, R',
        'title': 'A Paper',
        'journal': 'NEJM',
        'year': '2021',
    }), 1)

    assert citation == '1. Kelly R, Pirog R. A Paper. NEJM. 2021.'
    assert calls == ['Kelly, R, Pirog, R']


# ---------------------------------------------------------------------------
# Round-2 review, points 4 and 5: `_format_currency`
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('value', [0, 0.0, '0', '0.00', ' 0 ', '$0'])
def test_format_currency_zero_is_an_amount_not_an_absence(value):
    """`if not value: return ''` made a real $0 award render as nothing.
    A zero-dollar line is a fact about a grant, not a missing value. Only
    int/float 0 were broken -- the string "0" is truthy and already worked,
    and is pinned here so the guard cannot regress in the other direction."""
    assert _format_currency(value) == '$0'


@pytest.mark.parametrize('value', [
    '0E+999999999', '-0E+999999999', '0e+25', '0E-999999999',
    Decimal('0E+999999999'), Decimal('0E+2000000000'),
])
def test_format_currency_zero_is_still_an_amount_in_exponent_form(value):
    """Round 5. `Decimal.adjusted()` on a zero is its *exponent*, not 0 --
    Decimal('0E+999999999').adjusted() is 999999999 -- so the magnitude bound
    added in this PR read every exponent-form zero as oversized and returned
    its raw text. Measured across the arms: '0E+999999999' rendered '$0' on
    b77d766 and on df43344, and '0E+999999999' (the text) at 11fe9f7. That is
    a genuine zero turned into prose, and it undoes df43344's own fix for one
    spelling of zero.

    Unreachable through the corpus -- no stage-4 cost field is in exponent
    form -- and reachable through the API, which renders whatever JSON stage 4
    wrote. Answering zero before the bound cannot reintroduce the hang: a zero
    has no digits to materialise."""
    assert _format_currency(value) == '$0'


def test_the_zero_exemption_does_not_widen_the_magnitude_bound():
    """The exemption is for zero alone. The smallest non-zero value at the
    same exponent still takes the fallback, so "past the bound" has not
    quietly become "past the bound unless it starts with a 0"."""
    assert _format_currency('1E+25') == '1E+25'
    assert _format_currency('0.0000001E+25') == '$1,000,000,000,000,000,000'


@pytest.mark.parametrize('value', [None, '', '   ', '\t'])
def test_format_currency_absent_values_still_render_empty(value):
    """The other half of point 4: making zero render must not make an
    absent value render "$0"."""
    assert _format_currency(value) == ''


@pytest.mark.parametrize('value', [[], {}, ['14876'], True, False])
def test_format_currency_non_amount_types_render_empty(value):
    """The guard is on type, not truthiness, so raw stage-4 JSON junk (a
    bool, a list) renders nothing rather than its repr. `[]` and `False`
    rendered "" before this change too (they are falsy); `['14876']` and
    `True` previously reached the parser and returned their own repr."""
    assert _format_currency(value) == ''


@pytest.mark.parametrize('value', ['not a number', 'TBD', 'pending', 'nan', 'inf'])
def test_format_currency_unparseable_value_returns_the_original_string(value):
    """Pre-existing behaviour, pinned because the parser changed: an
    unparseable value falls through to the original string. `decimal` raises
    InvalidOperation where `float` raised ValueError, so dropping the added
    except clause turns this into an uncaught exception.

    "nan" and "inf" parse as Decimals and are held back by the finiteness
    check instead. Under float only "nan" behaved this way (ValueError out of
    int()); "inf" raised OverflowError, which the except clause never caught,
    so it escaped the function -- the one row here that is a fix rather than a
    pin."""
    assert _format_currency(value) == value


@pytest.mark.parametrize('value,expected', [
    (14876, '$14,876'),
    ('14876', '$14,876'),
    ('14876.00', '$14,876'),
    ('$14,876', '$14,876'),
    ('14,876', '$14,876'),
    (1234.5, '$1,234.50'),
    (-5.5, '$-5.50'),
])
def test_format_currency_renders_whole_and_fractional_amounts(value, expected):
    """The whole-number branch keeps rendering with no decimals ("$14,876",
    not "$14,876.00") -- the shape every corpus grant row uses today."""
    assert _format_currency(value) == expected


def test_format_currency_keeps_cents_a_float_cannot_represent():
    """Point 5. 12345678901234567.89 has 19 significant digits; the nearest
    double is 12345678901234568.0, which is whole, so the float parser took
    the whole-number branch and rendered a different amount. Decimal keeps
    every digit. The float rendering is computed here rather than pasted, so
    this fails the moment the parser goes back to float."""
    value = '12345678901234567.89'

    assert _format_currency(value) == '$12,345,678,901,234,567.89'

    as_float = float(value)
    float_rendering = (
        f"${int(as_float):,}" if as_float == int(as_float) else f"${as_float:,.2f}"
    )
    assert float_rendering == '$12,345,678,901,234,568'
    assert _format_currency(value) != float_rendering


def test_format_currency_rounds_half_up_not_half_to_even():
    """The rounding policy is now stated (ROUND_HALF_UP) rather than
    inherited: 0.125 is exactly representable in binary and `f"{0.125:,.2f}"`
    rounds it to even, giving "$0.12". A half-cent on a dollar figure rounds
    up."""
    assert _format_currency(0.125) == '$0.13'
    assert f"${0.125:,.2f}" == '$0.12'


def test_format_currency_brackets_the_magnitude_bound_from_both_sides():
    """Round 2 found `quantize` signalling InvalidOperation out of this
    function at 27 integer digits, and scoped a fallback to that branch; round
    3 found the *other* branch hanging on the same class of input. One
    magnitude bound now answers both, so it is pinned from both sides rather
    than only from above: the largest magnitude that renders, and the first
    that does not.

    The fallback value is pinned, not just the absence of an exception: an
    amount past the bound takes the same route an unparseable string takes and
    comes back as its own text."""
    # Imported inside the test, as the ratio threshold above is. It also keeps
    # this file importable against a values.py that predates the constant, so a
    # differential run against the baseline reports a real assertion failure
    # rather than a collection-time ImportError.
    from unified_pipeline.stage6.formatting.values import (
        _CURRENCY_MAX_ADJUSTED_EXPONENT,
    )

    fits = '9' * 25 + '.55'                             # 25 integer digits
    assert Decimal(fits).adjusted() == _CURRENCY_MAX_ADJUSTED_EXPONENT
    assert _format_currency(fits) == '$9,999,999,999,999,999,999,999,999.55'

    over = '1' + '0' * 25 + '.55'                       # 26 integer digits
    assert Decimal(over).adjusted() == _CURRENCY_MAX_ADJUSTED_EXPONENT + 1
    assert _format_currency(over) == over


@pytest.mark.parametrize('value', [
    '1' + '0' * 26 + '.55',      # 27 integer digits
    '1' + '0' * 29 + '.55',      # 30
    '1' + '0' * 39 + '.55',      # 40
    '1e5000',                    # int() ValueError, 4300-digit conversion limit
    '-' + '1' + '0' * 39 + '.55',
])
def test_format_currency_extreme_magnitudes_return_the_original_text(value):
    """Renamed from `test_format_currency_is_total_over_extreme_magnitudes`
    (round-3 review of #481). The old name claimed totality over every
    str/int/float/Decimal and the tree does not have it: an `int` at or past
    10**4301 raises inside `str(value)`, before the guarded region -- see
    `test_format_currency_int_past_the_str_digit_limit_raises_as_it_always_did`
    below, which pins that residual instead of denying it.

    Every row here is cheap to materialise, which is why they all passed at
    df43344 while the same function hung on an input eleven characters long.
    The magnitudes that are not cheap belong in
    `test_format_currency_returns_inside_a_wall_clock_budget`, which runs them
    out of process: putting them here would hang the whole suite the moment the
    bound regressed, instead of failing it -- measured, that file took 45.5s to
    report three failures against df43344 rather than never returning."""
    assert _format_currency(value) == value


# ---------------------------------------------------------------------------
# Round-3 review: the guard turned a fast raise into an unbounded hang
# ---------------------------------------------------------------------------

# A hang is not a raise. `assert _format_currency(v) == v` passes against a
# call that eventually returns, however long "eventually" is, and there is no
# in-process way to interrupt one: the time is spent inside a single C-level
# int conversion, so a SIGALRM handler does not get a bytecode boundary to run
# on. The call therefore runs in a child process under a hard wall-clock
# timeout, which turns a hang into a failed test rather than a stalled suite.
_CURRENCY_CALL_BUDGET_SECONDS = 0.5
# Generous next to the budget above, because it also covers interpreter
# startup and the import (~0.16s measured); the budget, timed inside the
# child around the call alone, is what actually pins the cost.
_CURRENCY_CHILD_TIMEOUT_SECONDS = 15.0

_CURRENCY_CHILD = """
import sys, time
from unified_pipeline.stage6.formatting.values import _format_currency
t0 = time.perf_counter()
out = _format_currency(sys.argv[1])
sys.stdout.write("%.6f\\n%s" % (time.perf_counter() - t0, out))
"""


def _time_format_currency_out_of_process(value):
    """Return `(result, seconds)` for `_format_currency(value)` in a child.

    Fails the test if the child does not finish, rather than waiting on it.
    """
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(entry for entry in sys.path if entry),
        PYTHONDONTWRITEBYTECODE='1',
    )
    try:
        done = subprocess.run(
            [sys.executable, '-c', _CURRENCY_CHILD, value],
            capture_output=True, text=True, env=env,
            timeout=_CURRENCY_CHILD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"_format_currency({value!r}) did not return within "
            f"{_CURRENCY_CHILD_TIMEOUT_SECONDS}s -- the magnitude is being "
            f"materialised again (round-3 review of #481)."
        )
    assert done.returncode == 0, done.stderr
    seconds, _, out = done.stdout.partition('\n')
    return out, float(seconds)


# The measured cost of `int(Decimal(v))` on the commit this pins against
# (df43344) grows with the square of the exponent -- 1e50000 0.043s, 1e200000
# 0.696s, 1e1000000 17.289s, 1e2000000 69.173s -- so the first row, eleven
# characters of input, is hours of CPU. b77d766 raised OverflowError on all
# four in 0.000s.
@pytest.mark.parametrize('value,history', [
    ('1e999999999', 'no return in 15s at df43344'),
    ('1e5000000', 'no return in 15s at df43344'),
    ('1e1000000', '17.289s at df43344'),
    ('1' + '0' * 39 + '.55', '40 integer digits'),
])
def test_format_currency_returns_inside_a_wall_clock_budget(value, history):
    """The round-3 guard converted a fast, loud OverflowError into silent
    unbounded CPU inside a stage the orchestrator does not time out, and
    `except (ValueError, ArithmeticError)` cannot catch that. The cost is now
    bounded by `Decimal.adjusted()`, which reads the exponent in O(1) without
    materialising a digit, so these all return immediately.

    Both halves are asserted, because either alone is worthless here: the
    value, so a guard that returns the wrong thing fails; the elapsed time, so
    a guard that is merely slower than it looks fails too."""
    out, seconds = _time_format_currency_out_of_process(value)

    assert out == value, history
    assert seconds < _CURRENCY_CALL_BUDGET_SECONDS, (
        f"{value[:16]}... ({history}) took {seconds:.3f}s, budget "
        f"{_CURRENCY_CALL_BUDGET_SECONDS}s")


def test_format_currency_int_past_the_str_digit_limit_raises_as_it_always_did():
    """The one input `_format_currency` does not survive, pinned rather than
    claimed away (round-3 review of #481). `str(value)` sits before the try,
    and CPython refuses to render an int wider than
    `sys.get_int_max_str_digits()` (4300). It is left there deliberately: the
    fallback every guarded path returns *is* `value_str`, so the conversion
    cannot be inside the region whose handler needs it.

    Not a regression -- b77d766 raises the identical ValueError -- and not
    reachable through `json.loads`, which refuses the same literal at the same
    limit while parsing it, as the second half asserts."""
    import json

    with pytest.raises(ValueError, match='Exceeds the limit'):
        _format_currency(10 ** 4301)

    with pytest.raises(ValueError, match='Exceeds the limit'):
        json.loads('1' + '0' * 4301)

    # One digit under the limit is fine on both, and takes the ordinary
    # oversized-magnitude fallback rather than raising.
    just_under = '1' + '0' * 4298
    assert len(str(int(just_under))) == 4299
    assert _format_currency(int(just_under)) == just_under


def test_format_currency_bound_applies_to_the_whole_branch_too():
    """Replaces `..._whole_amounts_are_not_capped_by_the_context`, whose
    docstring said "a whole amount of any size still formats, because `int()`
    is exact and no quantize runs". Exact is not the same as cheap, and that
    sentence was the round-3 defect written down as a feature: `int()` on
    Decimal('1e999999999') is exact and materialises a billion digits while it
    gets there. The two branches now share one bound, so a whole amount and a
    fractional amount of the same magnitude agree about where rendering
    stops."""
    from unified_pipeline.stage6.formatting.values import (
        _CURRENCY_MAX_ADJUSTED_EXPONENT,
    )

    whole_fits = '9' * 25
    assert Decimal(whole_fits).adjusted() == _CURRENCY_MAX_ADJUSTED_EXPONENT
    assert _format_currency(whole_fits) == '$9,999,999,999,999,999,999,999,999'

    whole_over = '1' + '0' * 25                         # 26 integer digits
    assert _format_currency(whole_over) == whole_over
    assert _format_currency(whole_over + '.55') == whole_over + '.55'


def test_currency_bound_subsumes_the_quantize_signal_rather_than_splitting_it():
    """The bound and the round-2 InvalidOperation fallback must not divide the
    magnitude range between them, or the same "too big" input renders through
    two different code paths depending on where it lands.

    The bound is the smaller of the two candidate numbers for exactly this
    reason: 25 integer digits, plus 2 for cents, plus 1 for a rounding carry,
    is 28 -- the default decimal context precision -- so every magnitude the
    bound admits can still be quantized, carry and all, and no magnitude
    reaches the except clause. Raising the constant breaks this test before it
    can silently re-split the range."""
    import decimal

    from unified_pipeline.stage6.formatting.values import (
        _CURRENCY_CENTS,
        _CURRENCY_MAX_ADJUSTED_EXPONENT,
    )

    integer_digits = _CURRENCY_MAX_ADJUSTED_EXPONENT + 1
    cents = -_CURRENCY_CENTS.as_tuple().exponent
    carry = 1
    assert integer_digits == 25
    assert cents == 2
    assert integer_digits + cents + carry <= decimal.getcontext().prec

    # The worst admitted case: every digit a nine, so quantizing to cents
    # rounds up and grows the integer part by one.
    worst = '9' * integer_digits + '.999'
    assert Decimal(worst).adjusted() == _CURRENCY_MAX_ADJUSTED_EXPONENT
    assert Decimal(worst).quantize(_CURRENCY_CENTS, rounding=ROUND_HALF_UP) == (
        Decimal('1' + '0' * integer_digits + '.00'))
    assert _format_currency(worst) == '$10,000,000,000,000,000,000,000,000.00'


# ---------------------------------------------------------------------------
# Round-2 review, point 6: "any token overlaps" is too loose -- at the wire
# ---------------------------------------------------------------------------

def test_stage5d_publisher_sharing_one_token_of_three_is_appended():
    """The wire consequence of point 6, not just the helper: a citation that
    names "Oxford Medical Journal" does not name the publisher "Oxford
    University Press", and under the round-1 rule the publisher was silently
    dropped from the rendered citation."""
    fields = {
        'publisher': 'Oxford University Press',
        'formatted_citation': 'Smith J. A paper. Oxford Medical Journal. 2020.',
        'formatting_source': 'stage_5d_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 11)

    assert citation == (
        '11. Smith J. A paper. Oxford Medical Journal. '
        'Oxford University Press; 2020.'
    )


# ---------------------------------------------------------------------------
# Round-2 review, point 12: one owner for the identifier punctuation
# ---------------------------------------------------------------------------

def _identifier_run_as_round_1_built_it(doi='', pmid='', pmcid=''):
    """The pre-change expression, verbatim from `values.py` before this
    commit, so the equality below is a differential proof rather than a
    pasted string that could have been copied from the new output."""
    ids = []
    if doi:
        ids.append(f"doi:{doi}.")
    if pmid:
        ids.append(f"PMID:{pmid}.")
    if pmcid:
        ids.append(f"PMCID:{pmcid}.")
    return " ".join(ids).rstrip('.') + "." if ids else ''


@pytest.mark.parametrize('ids', [
    {'doi': '10.1000/abc'},
    {'pmid': '12345678'},
    {'pmcid': 'PMC1234567'},
    {'doi': '10.1000/abc', 'pmid': '12345678'},
    {'pmid': '12345678', 'pmcid': 'PMC1234567'},
    {'doi': '10.1000/abc', 'pmcid': 'PMC1234567'},
    {'doi': '10.1000/abc', 'pmid': '12345678', 'pmcid': 'PMC1234567'},
])
def test_identifier_run_is_byte_identical_to_the_two_owner_form(ids):
    """1-, 2- and 3-identifier runs render exactly as they did when each id
    carried its own period and the join stripped the tail back off."""
    fields = {'authors': 'Smith J', 'year': '2021', **ids}

    citation, _, _ = _format_citation(_entry(fields), 1)

    assert citation.endswith(_identifier_run_as_round_1_built_it(**ids))


def test_identifier_run_renders_the_expected_literal_shapes():
    """The same three cases spelled out, so a change to both the code and
    the round-1 helper above cannot pass unnoticed."""
    def run(**ids):
        return _format_citation(_entry({**ids}), 1)[0]

    assert run(doi='10.1000/abc') == '1. doi:10.1000/abc.'
    assert run(doi='10.1000/abc', pmid='123') == '1. doi:10.1000/abc. PMID:123.'
    assert run(doi='10.1000/abc', pmid='123', pmcid='PMC9') == (
        '1. doi:10.1000/abc. PMID:123. PMCID:PMC9.'
    )


def test_identifier_value_that_ends_in_a_period_keeps_its_own_period():
    """The one shape where the single-owner form differs, recorded rather
    than hidden: a stage-4 doi extracted with a trailing period used to have
    it stripped by the `rstrip('.')` (which ate the value's character, not
    just the separator's) and now keeps it, so the run reads "abc..". It
    differs only when the *last* identifier ends in a period -- with a pmid
    or pmcid following, both forms already agreed. No farm entry carries such
    a value: 0 of the 2,003 doi/pmid/pmcid values in the 66 local stage-4
    field-extraction outputs, and 0 of the 4,035 in the 61 stage-5d outputs,
    end in a period."""
    citation, _, _ = _format_citation(_entry({'doi': '10.1000/abc.'}), 1)

    assert citation == '1. doi:10.1000/abc..'
    assert _identifier_run_as_round_1_built_it(doi='10.1000/abc.') == 'doi:10.1000/abc.'


# ---------------------------------------------------------------------------
# Round-2 review, point 13: a non-string value on the fallback path
# ---------------------------------------------------------------------------

def test_fallback_non_string_editors_value_is_skipped_not_rendered():
    """The stage-5d net guards with isinstance; the deterministic fallback
    branch did not, and it interpolates the value straight into "In: {editors},
    eds." -- so a list from raw stage-4 JSON rendered its repr into the
    document. (The stage-5d half of this is already pinned by
    test_stage5d_non_string_editors_value_is_skipped_not_rendered.)"""
    fields = {
        'authors': 'Smith J',
        'year': '2021',
        'book_title': 'The Big Book of Pediatrics',
        'editors': ['Editor X', 'Editor Y'],
    }

    citation, _, _ = _format_citation(_entry(fields), 12)

    assert citation == '12. Smith J. In: The Big Book of Pediatrics. 2021.'
    assert 'Editor X' not in citation
    assert '[' not in citation


def test_fallback_non_string_publisher_value_is_skipped_not_rendered():
    """The publisher half, which the reviewer asked for by name: a non-string
    publisher must not select the book trailer and must not render its repr.
    The year trailer falls back to the plain Year:Pages form."""
    fields = {
        'authors': 'Smith J',
        'year': '2021',
        'title': 'My Book',
        'publisher': {'name': 'Acme Press'},
        'pages': '10-20',
    }

    citation, _, _ = _format_citation(_entry(fields), 13)

    assert citation == '13. Smith J. My Book. 2021:10-20.'
    assert 'Acme Press' not in citation
    assert '{' not in citation


@pytest.mark.parametrize('value', [None, 42, ['a'], {'a': 1}])
def test_fallback_non_string_editors_and_publisher_never_reach_the_page(value):
    """Table over the shapes raw stage-4 JSON can produce for either field:
    none of them may appear in the rendered citation."""
    fields = {
        'authors': 'Smith J',
        'year': '2021',
        'book_title': 'A Book',
        'editors': value,
        'publisher': value,
    }

    citation, _, _ = _format_citation(_entry(fields), 14)

    assert citation == '14. Smith J. In: A Book. 2021.'


# ---------------------------------------------------------------------------
# Round 5: the same table for `year`, the last field that bypassed both
# coercers -- at the rendered-citation level, not just the resolver's
# ---------------------------------------------------------------------------

#: Every field `_format_citation` prints as text, and the raw stage-4 shapes
#: that used to have a way onto the page. `year` is the row this table was
#: extended for: `str(fields.get('year', ''))` rendered all six.
_TEXT_RENDERED_FIELDS = (
    'authors', 'title', 'chapter_title', 'journal', 'book_title', 'editors',
    'publisher', 'year', 'volume', 'issue', 'pages', 'doi', 'pmid', 'pmcid',
)


def _repr_probe_fields(field, value):
    """Base fields with `field` set to `value`, arranged so the field under
    test can actually reach the page: `chapter_title` renders only when there
    is no `title`, so the base drops `title` for that row."""
    fields = {'authors': 'Smith J', 'title': 'A Paper', 'journal': 'NEJM'}
    if field == 'chapter_title':
        del fields['title']
    fields[field] = value
    return fields
#: The fields that must stay prose: a number in one of these is a repr, not
#: a value. The rest are the scalars, where an int is a real value.
_PROSE_RENDERED_FIELDS = frozenset({
    'authors', 'title', 'chapter_title', 'journal', 'book_title', 'editors',
    'publisher',
})
#: Shapes that may never appear in a citation under any field.
_NEVER_RENDERED_SHAPES = (['x'], {'k': 'v'}, None, True, 0)


@pytest.mark.parametrize('field', _TEXT_RENDERED_FIELDS)
@pytest.mark.parametrize('value', _NEVER_RENDERED_SHAPES)
def test_no_stage4_field_can_render_its_repr_into_a_citation(field, value):
    """The whole point of routing every field through `_text`/`_scalar_text`:
    a repr never reaches the page. Asserted on the rendered string, not on
    the resolved record, because the record is not what the reader sees.

    `year` × `None` is the row that failed before round 5, on 299 real farm
    citations."""
    citation, _, _ = _format_citation(_entry(_repr_probe_fields(field, value)), 7)

    assert str(value) not in citation, f'{field}={value!r} leaked str({value!r})'
    assert '[' not in citation and '{' not in citation


@pytest.mark.parametrize('field', _TEXT_RENDERED_FIELDS)
def test_an_int_is_a_value_for_a_scalar_field_and_a_repr_for_a_prose_one(field):
    """The other direction, so the table above cannot pass by coercing
    everything to nothing: stage 4 writes an int for a scalar (69 int `year`
    and 1 int `volume` on the farm) and that int must still render."""
    citation, _, _ = _format_citation(_entry(_repr_probe_fields(field, 4321)), 7)

    assert ('4321' in citation) is (field not in _PROSE_RENDERED_FIELDS)


# ---------------------------------------------------------------------------
# Round-2 review, test-coverage list: `_format_mentee_duration`
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('fields,ongoing,expected', [
    ({'start_date': '2019', 'end_date': '2021'}, False, '2019-2021'),
    ({'start_date': '2019', 'end_date': '2021'}, True, '2019-2021'),
    ({'start_date': '2019', 'end_date': ''}, True, '2019-present'),
    ({'start_date': '2019'}, True, '2019-present'),
    # A past mentee with one date renders that year alone (class 1,
    # 2026-10-02 s7ab autopsy), with any month or season stage 4 added
    # dropped; a value with no single year is left as stored.
    ({'start_date': '2019', 'end_date': ''}, False, '2019'),
    ({'start_date': '2019', 'end_date': None}, False, '2019'),
    ({'start_date': '2007-05'}, False, '2007'),
    ({'start_date': '2005-Summer'}, False, '2005'),
    ({'start_date': 'Fall term'}, False, 'Fall term'),
    ({'start_date': '', 'end_date': ''}, False, ''),
    ({}, True, ''),
    # An end with no start renders as its year, the same way (class 2);
    # it used to render an empty cell.
    ({'end_date': '2021'}, False, '2021'),
    ({'start_date': None, 'end_date': '2002-12'}, False, '2002'),
    ({'start_date': '', 'end_date': '2006-06-21'}, True, '2006'),
    # Both ends render as their years, never the raw ISO join
    # "2019-08-2020-06" (class E21, EBYSBC autopsy) ...
    ({'start_date': '2019-08', 'end_date': '2020-06'}, False, '2019-2020'),
    ({'start_date': '1992-11', 'end_date': '1999'}, False, '1992-1999'),
    # ... and a range whose ends then read the same is one value.
    ({'start_date': '2011', 'end_date': '2011'}, False, '2011'),
    ({'start_date': '2021-08', 'end_date': '2021-12'}, False, '2021'),
    ({'start_date': '2006-03-14', 'end_date': '2006-03-14'}, False, '2006'),
    # The start of an open range renders as its year too; the end word
    # passes through as written.
    ({'start_date': '2018-03'}, True, '2018-present'),
    ({'start_date': '2019-03', 'end_date': 'present'}, True, '2019-present'),
    ({'start_date': '2019', 'end_date': 'Present'}, True, '2019-Present'),
])
def test_format_mentee_duration_covers_every_branch(fields, ongoing, expected):
    """Every branch: start+end, start alone (ongoing or past), end alone,
    neither. The source text names no date, so nothing renders as written
    and no stored month is printed."""
    assert _format_mentee_duration(fields, ongoing=ongoing,
                                   source_text='Example mentee') == expected


@pytest.mark.parametrize('fields,source_text,expected', [
    # The CV's own "1999-02" (1999 to 2002), stored as a year-month end date,
    # renders as written rather than as the wrong single year 1999.
    ({'end_date': '1999-02'}, 'Example mentee, MS 1999-02', '1999-02'),
    ({'start_date': '1999-02'}, 'Example mentee (1999-02)', '1999-02'),
    # Part of a longer number in the source is not the value as written.
    ({'end_date': '1999-02'}, 'Example mentee 1999-021', '1999'),
    ({'end_date': '1999-02'}, 'Example mentee 1999-02/03', '1999'),
    ({'end_date': '1999-02'}, 'Example mentee ref 31999-02', '1999'),
    # A range with a month written on one end only reads in one format
    # (#1432, "1999-September 1999"): mm/yyyy, the line naming both months.
    ({'start_date': 'June 1999', 'end_date': 'September 1999'},
     'Example mentee, June, 1999-September 1999', '06/1999-09/1999'),
    ({'start_date': 'Fall 2018', 'end_date': '2019'},
     'Example mentee, Fall 2018-2019', '2018-2019'),
    ({'start_date': '2018', 'end_date': 'Spring 2019'},
     'Example mentee, 2018-Spring 2019', '2018-2019'),
    # Written on both ends, or a single date: as the CV wrote it.
    ({'start_date': 'June 1999', 'end_date': 'September 1999'},
     'Example mentee, June 1999-September 1999', 'June 1999-September 1999'),
    ({'end_date': 'September 1999'}, 'Example mentee September 1999', 'September 1999'),
])
def test_format_mentee_duration_keeps_a_single_date_written_in_the_source(
        fields, source_text, expected):
    assert _format_mentee_duration(fields, ongoing=False,
                                   source_text=source_text) == expected


@pytest.mark.parametrize('fields,ongoing,source_text,expected', [
    # The template's "Mentoring Period (mm/yyyy-mm/yyyy)": a stored month the
    # line writes prints as mm/yyyy, however the line writes it.
    ({'start_date': '2031-07', 'end_date': '2034-06'}, False,
     'Example mentee, 07/2031-06/2034', '07/2031-06/2034'),
    ({'start_date': '2031-07', 'end_date': '2034-06'}, False,
     'Example mentee, July 2031 - June 2034', '07/2031-06/2034'),
    ({'start_date': '2031-07', 'end_date': '2034-06'}, False,
     'Example mentee, 7/31-6/34', '07/2031-06/2034'),
    ({'start_date': '2031-07', 'end_date': '2034-06'}, False,
     'Example mentee, 7/2031-06/\u201934', '07/2031-06/2034'),
    ({'start_date': '2031-07', 'end_date': '2034-06'}, False,
     'Example mentee, 2031.07 - 2034.06', '07/2031-06/2034'),
    # "2031-08" inside two dotted dates is not the CV's own "2031-08" (LFFKVV).
    ({'start_date': '2031-08', 'end_date': '2034-08'}, False,
     'Example mentee, 08.2031-08.2034', '08/2031-08/2034'),
    ({'start_date': '2031-07-01', 'end_date': '2034-06-30'}, False,
     'Example mentee, 07/01/2031-06/30/2034', '07/2031-06/2034'),
    ({'start_date': '2031-05', 'end_date': '2031-07'}, False,
     'Example mentee, May - July 2031', '05/2031-07/2031'),
    ({'start_date': '2031-11', 'end_date': '2034-05'}, False,
     'Example mentee, Nov2031-May 2034', '11/2031-05/2034'),
    # A period inside one year keeps both months; one month is one value.
    ({'start_date': '2031-01', 'end_date': '2031-12'}, False,
     'Example mentee, 1/2031-12/2031', '01/2031-12/2031'),
    ({'start_date': '2031-07', 'end_date': '2031-07'}, False,
     'Example mentee, July 2031', '07/2031'),
    # One date, and the start of an open period.
    ({'end_date': '2034-06'}, False, 'Example mentee, PhD June 2034', '06/2034'),
    ({'start_date': '2031-07'}, False, 'Example mentee, SEPT 2030 visit, Jul. 2031', '07/2031'),
    ({'start_date': '2031-07'}, True, 'Example mentee, 7/2031-present', '07/2031-present'),
    ({'start_date': '2031-07', 'end_date': 'present'}, True,
     'Example mentee, July 2031 to present', '07/2031-present'),
    # A month on the start only stays; after a year-alone start the end's
    # month is dropped, as N2's range drops it.
    ({'start_date': '2031-07', 'end_date': '2034'}, False,
     'Example mentee, 7/2031-2034', '07/2031-2034'),
    ({'start_date': '2031', 'end_date': '2034-06'}, False,
     'Example mentee, 2031-6/2034', '2031-2034'),
    ({'start_date': '2031', 'end_date': '2031-06'}, False, 'Example mentee, 2031, June', '2031'),
])
def test_format_mentee_duration_prints_a_month_the_line_writes(
        fields, ongoing, source_text, expected):
    assert _format_mentee_duration(fields, ongoing=ongoing,
                                   source_text=source_text) == expected


@pytest.mark.parametrize('fields,source_text,expected', [
    # A season stage 4 stored as months, and a month it added to a year.
    ({'start_date': '2031-06', 'end_date': '2031-08'}, 'Example mentee, Summer 2031', '2031'),
    ({'end_date': '2031-05'}, 'Example mentee, graduated 2031', '2031'),
    # The verb "may" is not the month; another month or year is not this one.
    ({'end_date': '2031-05'}, 'Example mentee may defend in 2031', '2031'),
    ({'start_date': '2031-07'}, 'Example mentee, June 2031', '2031'),
    ({'start_date': '2031-03'}, 'Example mentee, Marine Biology, 2031', '2031'),
    ({'start_date': '2031-07'}, 'Example mentee, 7/2032, seen 2031', '2031'),
    ({'start_date': '2031-07'}, 'Example mentee, 17/2031', '2031'),
    ({'start_date': '2031-07'}, 'Example mentee, 7/31/2032, seen 2031', '2031'),
    # "2031-07" and "2031/07" may be the years 2031 to 2107: no month is read.
    ({'start_date': '2031-07-01'}, 'Example mentee, 2031-07', '2031'),
    ({'start_date': '2031-07-01'}, 'Example mentee, 2031/07', '2031'),
    ({'start_date': '2031-07-01'}, 'Example mentee, 2031.071', '2031'),
])
def test_format_mentee_duration_never_prints_a_month_the_line_does_not_write(
        fields, source_text, expected):
    """Owner decision 2026-12-11: a stored month the CV did not give stays
    out of the cell, which then reads as its year."""
    assert _format_mentee_duration(fields, ongoing=False,
                                   source_text=source_text) == expected


@pytest.mark.parametrize('fields,ongoing,source_text,expected', [
    # #2004: a period that renders only the year of the line's one class-of
    # or expected-completion phrase renders the phrase, first letter capitalised.
    ({'end_date': '2031'}, False, 'Example Mentee, MD candidate, Class of 2031', 'Class of 2031'),
    ({'start_date': '2031'}, True, 'Example Mentee, class   of 2031', 'Class of 2031'),
    ({'end_date': '2032-05'}, False, 'Example Mentee, PhD student (expected graduation May 2032)',
     'Expected graduation May 2032'),
    ({'end_date': '2033'}, False, 'Example Mentee, anticipated completion 2033', 'Anticipated completion 2033'),
    ({'end_date': '2034'}, False, 'Example Mentee; Expected 2034', 'Expected 2034'),
    ({'end_date': '2030'}, False, 'Example Mentee, expected defense in Fall 2030',
     'Expected defense in Fall 2030'),
    ({'end_date': '2033-12'}, False, 'Example Mentee (anticipated graduation date: Dec. 2033)',
     'Anticipated graduation date: Dec. 2033'),
    # Unchanged: an empty period, a range, a second year or a second phrase.
    ({}, False, 'Example Mentee, Class of 2031', ''),
    ({'start_date': '2028', 'end_date': '2031'}, False, 'Example Mentee 2028-2031, Class of 2031', '2028-2031'),
    ({'end_date': '2031'}, False, 'Example Mentee, BA 2027, Class of 2031', '2031'),
    ({'end_date': '2031'}, False, 'Example Mentee, Class of 2031, expected 2031', '2031'),
    # Unchanged: the period is another year than the phrase's, or a word.
    ({'end_date': '2030'}, False, 'Example Mentee, Class of 2031', '2030'),
    ({'start_date': '2031', 'end_date': 'Present'}, True, 'Example Mentee, Class of 2031', '2031-Present'),
    # Unchanged: no phrase at all.
    ({'end_date': '2031'}, False, 'Example Mentee, graduated 2031', '2031'),
])
def test_format_mentee_duration_renders_the_class_or_expected_phrase(
        fields, ongoing, source_text, expected):
    assert _format_mentee_duration(fields, ongoing=ongoing,
                                   source_text=source_text) == expected


@pytest.mark.parametrize('start', [
    '07/2031-06/2034',
    '7/2031-6/2034',
    '07/2031 - 06/2034',
    '07/2031\u201306/2034',
    '07/2031 \u2013 06/2034',
    '2031-2034',
    '2031 - 2034',
    '2031\u20132034',
    ' 2031-2034 ',
])
@pytest.mark.parametrize('extra', [{}, {'end_date': ''}, {'end_date': None}])
def test_a_start_date_that_is_a_closed_period_never_gains_present(start, extra):
    """A current mentee whose one stored date is a whole closed period
    printed "07/2031-06/2034-present" (VXTRLC). It prints the period as
    stored, the same as it does under Past Mentees."""
    fields = {'start_date': start, **extra}
    for ongoing in (True, False):
        assert _format_mentee_duration(fields, ongoing=ongoing,
                                       source_text='Example mentee') == start.strip()


@pytest.mark.parametrize('start,expected', [
    # Not the closed-period shape, so unchanged: one date, however written.
    ('2031', '2031-present'),
    ('07/2031', '2031-present'),
    ('2031-08', '2031-present'),
    ('2031-08-15', '2031-present'),
    # A year-month whose "month" is two digits is one date, not "2031-2034".
    ('2031-34', '2031-present'),
    # Anything before or after the period: the match is on the whole value.
    ('07/2031-06/2034 (expected)', '07/2031-06/2034 (expected)-present'),
    ('since 2031-2034', 'since 2031-2034-present'),
    ('2031-2034, 2036', '2031-2034, 2036-present'),
    ('2031-2034-2036', '2031-2034-2036-present'),
    ('107/2031-06/2034', '107/2031-06/2034-present'),
    # ("20345" is no four-digit year, so the value has one year and renders it.)
    ('2031-20345', '2031-present'),
    # Mixed ends, days, two-digit years, an em dash, "to", ISO year-months,
    # and a year outside 1900-2099 are not covered either.
    ('07/2031-2034', '07/2031-2034-present'),
    ('2031-06/2034', '2031-06/2034-present'),
    ('07/01/2031-06/30/2034', '07/01/2031-06/30/2034-present'),
    ('07/01/2031-06/2034', '07/01/2031-06/2034-present'),
    ('07/2031-06/30/2034', '07/2031-06/30/2034-present'),
    ('7/31-6/34', '7/31-6/34-present'),
    ('2031\u20142034', '2031\u20142034-present'),
    ('2031 to 2034', '2031 to 2034-present'),
    ('2031-07-2034-06', '2031-07-2034-06-present'),
    ('1831-2034', '1831-2034-present'),
    ('2031-2134', '2031-2134-present'),
    ('07/1831-06/2034', '07/1831-06/2034-present'),
    ('07/2031-06/2134', '07/2031-06/2134-present'),
    ('2031 2034', '2031 2034-present'),
])
def test_a_start_date_outside_the_closed_period_shape_is_still_open(start, expected):
    """The limits of the shape, pinned: every value here renders under
    Current Mentees exactly as it did before."""
    assert _format_mentee_duration({'start_date': start}, ongoing=True,
                                   source_text='Example mentee') == expected


def test_a_closed_period_start_date_with_an_end_date_is_still_a_range():
    """The rule reads a lone start date only; a stored end date decides."""
    fields = {'start_date': '2031-2034', 'end_date': '2036'}
    assert _format_mentee_duration(fields, ongoing=True,
                                   source_text='Example mentee') == '2031-2034-2036'


# ---------------------------------------------------------------------------
# Round-2 review, test-coverage list: the two stage-5d entry conditions
# ---------------------------------------------------------------------------

def test_empty_formatted_citation_falls_through_to_deterministic_assembly():
    """`formatted_citation` present but empty, with the stage-5d source: the
    branch is guarded on the text, not the source, so the entry is assembled
    from its extracted fields instead of rendering "1. "."""
    fields = {
        'authors': 'Smith J',
        'title': 'A Paper',
        'journal': 'NEJM',
        'year': '2021',
        'formatted_citation': '',
        'formatting_source': 'stage_5d_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 1)

    assert citation == '1. Smith J. A Paper. NEJM. 2021.'


def test_non_stage5d_formatting_source_falls_through_to_deterministic_assembly():
    """The other half of the same condition: a `formatted_citation` written
    by anything other than stage 5d is not trusted, and the entry is
    assembled from its fields -- the LLM string does not appear."""
    fields = {
        'authors': 'Smith J',
        'title': 'A Paper',
        'journal': 'NEJM',
        'year': '2021',
        'formatted_citation': 'Some other formatter wrote this.',
        'formatting_source': 'stage_4_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 1)

    assert citation == '1. Smith J. A Paper. NEJM. 2021.'
    assert 'Some other formatter' not in citation


# ---------------------------------------------------------------------------
# Round-2 review, test-coverage list: the stage-5d single-field branches
# ---------------------------------------------------------------------------

def test_stage5d_editors_only_already_referenced_are_not_appended():
    """The editors-only branch in its negative direction. (Its positive
    direction -- editors alone, absent, appended -- is already pinned by
    test_stage5d_editors_matching_only_on_a_stopword_are_appended; the
    publisher-only branch by
    test_stage5d_publisher_sharing_one_token_of_three_is_appended and
    test_stage5d_entry_with_reworded_publisher_is_not_duplicated.)"""
    fields = {
        'editors': 'Moaddel M, Gelfand M',
        'formatted_citation': 'Roe K. A chapter. In: Moaddel M, Gelfand M, eds. Book. 2008.',
        'formatting_source': 'stage_5d_llm',
    }
    expected = '1. ' + fields['formatted_citation']

    citation, _, _ = _format_citation(_entry(fields), 1)

    assert citation == expected


def test_stage5d_both_values_absent_are_appended_editors_first():
    """Both branches firing on one entry, at the wire rather than on the
    helper (where test_stage6_citation_matching.py's
    test_append_missing_stage5d_values_appends_both_when_both_absent pins it):
    each goes where Vancouver puts it -- the editors after "In: ", the
    publisher in front of the year."""
    fields = {
        'editors': 'Adams Q, Baker R',
        'publisher': 'Zenith House',
        'formatted_citation': 'Doe J. A chapter. In: Book. 2020.',
        'formatting_source': 'stage_5d_llm',
    }

    citation, _, _ = _format_citation(_entry(fields), 15)

    assert citation == (
        '15. Doe J. A chapter. In: Adams Q, Baker R, eds. Book. Zenith House; 2020.'
    )


# ---------------------------------------------------------------------------
# #481: a chapter PubMed indexed under its book series (the pilot's NTCULM
# 184, EBYSBC's ZCTARO 280) renders as the chapter it is. Names invented.
# ---------------------------------------------------------------------------

def _series_chapter(**enrichment):
    return _entry(
        {'chapter_title': 'Dissecting example helicases',
         'book_title': 'Methods in Example Science', 'editors': 'Doe J, Roe R',
         'publisher': 'Example Press', 'year': '2012', 'pmid': '123'},
        {'pubmed_title': 'Dissecting example helicases.',
         'pubmed_journal': 'Methods Example Sci', 'pubmed_volume': '511',
         'pubmed_pages': '289-321', **enrichment})


def test_a_chapter_in_a_series_pubmed_indexes_renders_its_book_and_the_series():
    citation, _, _ = _format_citation(_series_chapter(), 4)

    assert citation == (
        '4. Dissecting example helicases. In: Doe J, Roe R, eds. Methods in Example '
        'Science. Example Press; 2012:289-321. (Methods Example Sci; vol 511). PMID:123.'
    )


def test_a_series_with_no_volume_is_cited_by_name_alone():
    citation, _, _ = _format_citation(_series_chapter(pubmed_volume=''), 4)

    assert citation.endswith('Example Press; 2012:289-321. (Methods Example Sci). PMID:123.')


def test_a_series_issue_is_cited_with_its_volume():
    """The journal form printed "511(3)"; the series keeps the issue."""
    citation, _, _ = _format_citation(_series_chapter(pubmed_issue='3'), 4)

    assert citation.endswith('Example Press; 2012:289-321. (Methods Example Sci; vol 511, no. 3). PMID:123.')


def test_a_series_issue_with_no_volume_is_cited_alone():
    citation, _, _ = _format_citation(_series_chapter(pubmed_volume='', pubmed_issue='3'), 4)

    assert citation.endswith('Example Press; 2012:289-321. (Methods Example Sci; no. 3). PMID:123.')


def test_pubmed_matched_to_another_chapter_keeps_the_journal_citation():
    """farm 2054 396: one CV line held two chapters. PubMed matched
    the first and stage 4 read the second's book, so the book shape would
    join one chapter's title to another's book. The title is the CV's
    (Unit E); PubMed still supplies the venue."""
    citation, _, _ = _format_citation(
        _series_chapter(pubmed_title='Targeted formation of example lesions'), 4)

    assert citation == ('4. Dissecting example helicases. Methods Example Sci. '
                        '2012;511:289-321. PMID:123.')


def test_an_article_with_a_stray_publisher_is_still_an_article():
    citation, _, _ = _format_citation(_entry(
        {'title': 'A study', 'publisher': 'Example Press', 'year': '2012'},
        {'pubmed_journal': 'J Example', 'pubmed_title': 'A study', 'pubmed_volume': '5'}), 4)

    assert citation == '4. A study. J Example. 2012;5.'


# ---------------------------------------------------------------------------
# Round-2 review, test-coverage list: enrichment precedence and fallback
# ---------------------------------------------------------------------------

_BASE_ENRICHMENT_FIELDS = {
    'authors': 'Extracted A',
    'title': 'Extracted Title',
    'journal': 'Extracted Journal',
    'year': '2021',
    'volume': '11',
    'issue': '22',
    'pages': '33-44',
}


@pytest.mark.parametrize('enrichment_key,enriched_value,expected', [
    ('pubmed_authors', 'Enriched A', '1. Enriched A. Extracted Title. Extracted Journal. 2021;11(22):33-44.'),
    ('pubmed_journal', 'Enriched Journal', '1. Extracted A. Extracted Title. Enriched Journal. 2021;11(22):33-44.'),
    ('pubmed_volume', '99', '1. Extracted A. Extracted Title. Extracted Journal. 2021;99(22):33-44.'),
    ('pubmed_issue', '88', '1. Extracted A. Extracted Title. Extracted Journal. 2021;11(88):33-44.'),
    ('pubmed_pages', '77-78', '1. Extracted A. Extracted Title. Extracted Journal. 2021;11(22):77-78.'),
])
def test_enriched_pubmed_value_wins_over_the_extracted_one(
    enrichment_key, enriched_value, expected
):
    """Five of the six enrichment keys the citation reads, one row each (the
    title is the CV's unless broken, Unit E):
    the PubMed value replaces the extracted one and nothing else moves."""
    entry = _entry(dict(_BASE_ENRICHMENT_FIELDS), {enrichment_key: enriched_value})

    citation, _, _ = _format_citation(entry, 1)

    assert citation == expected


@pytest.mark.parametrize('enrichment_key', [
    'pubmed_authors', 'pubmed_title', 'pubmed_journal',
    'pubmed_volume', 'pubmed_issue', 'pubmed_pages',
])
def test_extracted_value_is_used_when_the_enriched_one_is_absent_or_empty(
    enrichment_key
):
    """The fallback half of the same six. Absent, None and empty-string all
    fall back -- the `or` chain treats an empty enrichment value as no
    enrichment, which is what stage 5 writes when PubMed had no such field."""
    all_extracted = (
        '1. Extracted A. Extracted Title. Extracted Journal. 2021;11(22):33-44.'
    )

    for enrichment in ({}, {enrichment_key: None}, {enrichment_key: ''}):
        entry = _entry(dict(_BASE_ENRICHMENT_FIELDS), enrichment)

        citation, _, _ = _format_citation(entry, 1)

        assert citation == all_extracted, enrichment


def test_enriched_fields_list_is_passed_through_to_the_caller():
    """The third return value is the entry's own `enriched_fields`, which the
    caller uses to mark enriched text -- unchanged by either branch."""
    entry = _entry({'authors': 'Smith J', 'year': '2021'}, enriched=['title', 'journal'])

    _, _, enriched_fields = _format_citation(entry, 1)

    assert enriched_fields == ['title', 'journal']


@pytest.mark.parametrize(
    "year, volume, issue, pages, expected_trailer",
    [
        # The separators only appear when there is something on their left.
        ("2020", "154", "1", "27-31", "2020;154(1):27-31."),
        (None, "154", "1", "27-31", "154(1):27-31."),
        (None, "154", None, None, "154."),
        (None, None, None, "1-9", "1-9."),
        (None, None, "3", "1-9", "(3):1-9."),
        ("2020", None, None, None, "2020."),
    ],
)
def test_journal_trailer_separators_need_something_on_their_left(
    year, volume, issue, pages, expected_trailer
):
    """`;` separates year from volume and `:` separates pages from what
    precedes them -- neither is the following value's own prefix.

    Emitting them unconditionally was invisible while a null `year` still
    rendered the literal string "None": the trailer read `None;154(1):27-31`,
    which is wrong but not *dangling*. Routing `year` through `_scalar_text`
    turned those into ` ;154(1):27-31` on 7 farm citations across 2 delivered
    CVs (farm 2100, GLC5JG), all S1 with a real volume and no year --
    found reviewing round 5 of #481. The colon case has no farm instance and
    is fixed as the same rule, not as an observed failure.
    """
    entry = {'extracted_fields': {
        'authors': 'Waldau B',
        'title': 'A study',
        'journal': 'Acta neurochirurgica',
        'year': year,
        'volume': volume,
        'issue': issue,
        'pages': pages,
    }}

    citation, _, _ = _format_citation(entry, 95)

    assert citation == f"95. Waldau B. A study. Acta neurochirurgica. {expected_trailer}"


def test_journal_trailer_never_leads_with_a_bare_separator():
    """The property behind the table above, stated once: whatever the trailer
    renders, it never starts with the punctuation that is supposed to join it
    to a value that is not there."""
    for volume, issue, pages in (
        ("154", "1", "27-31"), ("154", None, None), (None, "3", "1-9"),
        (None, None, "1-9"), ("154", None, "27-31"),
    ):
        entry = {'extracted_fields': {
            'authors': 'A B', 'title': 'T', 'journal': 'J', 'year': None,
            'volume': volume, 'issue': issue, 'pages': pages,
        }}

        citation, _, _ = _format_citation(entry, 1)

        assert " ;" not in citation, citation
        assert " :" not in citation, citation


# --- #1436: `event_status_note` / `with_event_status` ---


def test_event_status_note_reads_the_parenthetical_or_the_clause():
    from unified_pipeline.stage6.formatting.values import event_status_note
    assert event_status_note("Talk. Venue, 2024 (postponed due to a hurricane)", "") == \
        "postponed due to a hurricane"
    assert event_status_note("Talk. Venue. Cancelled; rescheduled online.", "") == "Cancelled"
    assert event_status_note("Talk [Session canceled]. Venue.", "") == "Session canceled"


def test_event_status_note_is_empty_without_a_status_word_or_when_shown():
    from unified_pipeline.stage6.formatting.values import event_status_note
    assert event_status_note("Talk. Venue, 2024.", "") == ""
    assert event_status_note("", "") == ""
    assert event_status_note("Talk. Virtual seminar series, 2021.", "") == ""
    assert event_status_note("Talk (postponed).", "Talk (Postponed)") == ""


def test_with_event_status_leaves_text_without_a_note_unchanged():
    from unified_pipeline.stage6.formatting.values import with_event_status
    assert with_event_status("Talk", "Talk. Venue, 2024.") == "Talk"
    assert with_event_status("Talk", "Talk. Venue (postponed).") == "Talk (postponed)"
    assert with_event_status("Talk", "Talk. Venue (postponed).", "Venue (postponed)") == "Talk"


def test_with_event_status_on_empty_text_is_the_note_alone():
    from unified_pipeline.stage6.formatting.values import with_event_status
    assert with_event_status("", "Venue, 2020 (postponed)") == "(postponed)"


# --- #1570: `presentation_type_note`, the poster or oral type an S8 line states ---

_TALK_TITLE = 'A Talk on Larks'
_TALK_SHOWN = '1. Rook J. A Talk on Larks. Quillfern Meeting; 2004; Larchmere.'


@pytest.mark.parametrize('text,expected', [
    # LPPQAJ 208/210's shapes: the line says how the work was given.
    ('Rook J. A Talk on Larks. Poster presentation at the Quillfern Meeting, 2004.',
     'Poster presentation'),
    ('Rook J. A Talk on Larks. Oral Presentation, Quillfern Meeting, 2004.', 'Oral Presentation'),
    ('Rook J. A Talk on Larks. poster, Quillfern Meeting, 2004.', 'Poster'),
    ('Rook J. A Talk on Larks. Poster discussion, Quillfern Meeting.', 'Poster discussion'),
    ('Rook J. A Talk on Larks. Poster abstract, Quillfern Meeting.', 'Poster abstract'),
    ('Rook J. A Talk on Larks. Poster talk, Quillfern Meeting.', 'Poster talk'),
    ('Rook J. A Talk on Larks. Podium talk, Quillfern Meeting.', 'Podium talk'),
    ('Rook J. A Talk on Larks. Platform session, Quillfern Meeting.', 'Platform session'),
    ('Rook J. A Talk on Larks. Plenary abstract, Quillfern Meeting.', 'Plenary abstract'),
    # A spoken type alone only in brackets of its own.
    ('Rook J. A Talk on Larks (oral). Quillfern Meeting, 2004.', 'Oral'),
    ('Rook J. A Talk on Larks [Podium]. Quillfern Meeting, 2004.', 'Podium'),
    # An e-poster in either spelling. The first letter is capitalised unless
    # the first word already holds a capital, which keeps the line's case.
    ('Rook J. A Talk on Larks. ePoster session, Quillfern Meeting.', 'ePoster session'),
    ('Rook J. A Talk on Larks. e-poster, Quillfern Meeting.', 'E-poster'),
    ('Rook J. A Talk on Larks. e-Poster, Quillfern Meeting.', 'e-Poster'),
    ('Rook J. A Talk on Larks. ePoster 12, e-poster hall B, Quillfern Meeting.', 'ePoster'),
    ('Rook J. A Talk on Larks. ORAL PRESENTATION, Quillfern Meeting.', 'ORAL PRESENTATION'),
    ('Rook J. A Talk on Larks. poster Session, Quillfern Meeting.', 'Poster Session'),
    # One type written twice is one type; its first phrase is printed.
    ('Rook J. A Talk on Larks. Poster session 3, poster 12. Quillfern Meeting.', 'Poster session'),
    # "Best" three words before it is not this occurrence's context (only a
    # prize word is, anywhere before it), and "top" inside a longer word is
    # no award.
    ('Rook J. Best of the annual meeting: poster session, Quillfern Meeting.', 'Poster session'),
    ('Rook J. Topical larks. Poster session, Quillfern Meeting.', 'Poster session'),
    # An occurrence in an award context leaves the line's other one.
    ('Best oral presentation, Quillfern Meeting 2003. Rook J. A Talk on Larks. '
     'Poster presentation, Quillfern Meeting 2004.', 'Poster presentation'),
    ('Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting 2004. '
     'Best oral presentation, Quillfern Meeting 2003.', 'Poster presentation'),
    # A spoken word that is not joined to the poster is the subject, not a
    # second type.
    ('Rook J. Oral microbiome of larks. Poster presentation, Quillfern Meeting.',
     'Poster presentation'),
    ('Rook J. A Talk on Larks. Poster at the National Oral Health Meeting.', 'Poster'),
    ('Rook J. Oral and nasal larks. Poster, Quillfern Meeting.', 'Poster'),
    ('Rook J. A Talk on Larks. Poster at the Oral Biology Meeting.', 'Poster'),
    # A spoken word inside a longer word is no type, and nor is a poster one.
    ('Rook J. Extra-oral larks. Poster, Quillfern Meeting.', 'Poster'),
    ('Rook J. Oral posterior larks. Poster presentation, Quillfern Meeting.', 'Poster presentation'),
    ('Rook J. Poster, Platformer larks, Quillfern Meeting.', 'Poster'),
    # An oral communication is the oral type the line already states.
    ('Rook J. A Talk on Larks. Oral presentation (Oral Communication), Quillfern Meeting.',
     'Oral presentation'),
    # A spoken type joined to a poster in a judging context is not a type.
    ('Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting. Judge, oral and '
     'poster competition.', 'Poster presentation'),
])
def test_presentation_type_note_is_the_one_type_the_line_states(text, expected):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == expected


def test_presentation_type_note_a_title_naming_another_type_does_not_stand_for_it():
    text = 'Rook J. Oral Health of Larks. Poster presentation, Quillfern Meeting.'
    assert presentation_type_note(text, 'Oral Health of Larks', _TALK_SHOWN) == 'Poster presentation'


@pytest.mark.parametrize('text', [
    # No type, or a type word inside another word or without its kind.
    'Rook J. A Talk on Larks. Quillfern Meeting, 2004.',
    'Rook J. Posterior Larks. Quillfern Meeting, 2004.',
    'Rook J. A Talk on Larks. Oral history session, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Oral presentations, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Choral presentation, Quillfern Meeting.',
    'Rook J. Extra-oral presentation of lark pox. Quillfern Meeting.',
    # A bare spoken word closing someone else's brackets is not a type.
    'Rook J. Lark mites (topical vs oral). Quillfern Meeting.',
    # An award, a judge, a moderator or a chair up to two words before it ...
    'Rook J. A Talk on Larks. Best Poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Outstanding oral presentation, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Top 10 poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Award for poster presentation, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Prize-winning poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Winner, poster session, Quillfern Meeting.',
    'Rook J. Judges, poster session, Quillfern Meeting.',
    'Rook J. Judgement panel, poster session, Quillfern Meeting.',
    'Rook J. Moderator, oral session, Quillfern Meeting.',
    'Rook J. Chairperson, platform session, Quillfern Meeting.',
    'Rook J. Best student research poster, Quillfern Meeting.',
    # ... or an award right after it.
    'Rook J. A Talk on Larks. Poster award, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Poster Prize, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Oral presentation competition, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Poster winner, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Poster - judged, Quillfern Meeting.',
    # Two different types: the line does not say which this work was.
    'Rook J. A Talk on Larks. Poster and oral presentation, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Poster session; e-poster hall, Quillfern Meeting.',
    # A spoken type joined to a poster, with no kind of its own, is the
    # second (5PSTCW 188, web204 2616, 3GSIUG 94's shapes) ...
    'Rook J. A Talk on Larks. Quillfern Meeting, Larchmere (oral and poster).',
    'Rook J. A Talk on Larks. Oral and Poster Presentation, Quillfern Meeting.',
    'Rook J. A Talk on Larks (Submitted as an Oral or Poster Presentation).',
    'Rook J. A Talk on Larks. Oral & poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. oral/poster session, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Oral, poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Oral and/or poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Oral, and poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Podium or ePoster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Quillfern Oral Poster Presentation.',
    'Rook J. A Talk on Larks (selected for oral poster session).',
    'Rook J. A Talk on Larks. Poster and oral, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Poster/Platform, Quillfern Meeting.',
    # ... and so is an oral communication (web228 2162's shape).
    'Rook J. A Talk on Larks. Oral Communication/ ePoster session, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Poster session. Oral communications, Quillfern Meeting.',
    # An oral communication with no poster is still not a type this prints.
    'Rook J. A Talk on Larks. Oral communication, Quillfern Meeting.',
])
def test_presentation_type_note_is_empty_without_one_plain_type(text):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == ''


def test_presentation_type_note_is_empty_when_the_title_names_the_type():
    text = 'Rook J. A Poster on Larks. Poster presentation, Quillfern Meeting.'
    assert presentation_type_note(text, 'A Poster on Larks', _TALK_SHOWN) == ''


@pytest.mark.parametrize('title,phrase', [
    ('Posterior Larks', 'Poster presentation'),
    ('Choral Larks', 'Oral presentation'),
    ('Extra-oral Larks', 'Oral presentation'),
])
def test_presentation_type_note_reads_only_whole_type_words_in_the_title_and_row(title, phrase):
    text = f'Rook J. {title}. {phrase}, Quillfern Meeting.'
    shown = f'1. Rook J. {title}. Quillfern Meeting; 2004.'
    assert presentation_type_note(text, title, shown) == phrase


@pytest.mark.parametrize('text,shown', [
    ('Rook J. A Talk on Larks. Oral presentation, Quillfern Meeting.',
     '1. Rook J. A Talk on Larks (oral). Quillfern Meeting; 2004.'),
    # The e-poster spellings are one type here too.
    ('Rook J. A Talk on Larks. e-poster, Quillfern Meeting.',
     '1. Rook J. A Talk on Larks. Quillfern Meeting ePoster hall; 2004.'),
])
def test_presentation_type_note_is_empty_when_the_row_already_prints_the_type(text, shown):
    assert presentation_type_note(text, _TALK_TITLE, shown) == ''


@pytest.mark.parametrize('text', [
    # #1570 round 3: a prize word anywhere before the type, past the
    # two-word window: the type is the one the prize was in.
    'Rook J. A Talk on Larks. Quillfern Meeting, 2004. 1st Prize, Wren Larks libres: e-Poster.',
    'Rook J. A Talk on Larks. Quillfern Meeting, 2004. 1er Premio Wren libres: e-Poster.',
    'Rook J. A Talk on Larks. Quillfern Meeting. Prêmio da Wren, sessão: poster.',
    'Rook J. A Talk on Larks. Quillfern Meeting. Prix de la Wren, session: poster.',
    'Rook J. A Talk on Larks. Quillfern Meeting. Ganador del Wren, modalidad: poster.',
    'Rook J. A Talk on Larks. Quillfern Meeting. Vencedor do Wren, modalidade: poster.',
    'Rook J. A Talk on Larks. Awarded the Wren cup for the poster session, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Winners of the Wren cup, Quillfern Meeting: poster.',
    'Rook J. A Talk on Larks. Wren Competition, Quillfern Meeting 2004: oral presentation.',
    # An ordinal is a place when "place" follows it.
    'Rook J. A Talk on Larks. First place, Quillfern Meeting: oral presentation.',
    'Rook J. A Talk on Larks. 2nd Place, Quillfern Meeting: poster.',
])
def test_presentation_type_note_is_empty_after_a_prize_word_anywhere_before_it(text):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == ''


@pytest.mark.parametrize('text,expected', [
    # A prize word only after the type leaves it to the after-type rule:
    # an award right after the type is its context ("Poster award"), one
    # further on is not.
    ('Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting 2004. '
     'Awarded the Wren prize.', 'Poster presentation'),
    ('Rook J. A Talk on Larks. Oral presentation, Quillfern Meeting. 1st place.',
     'Oral presentation'),
    # An ordinal without "place" numbers the meeting, and "first" is a title
    # word; "best" and "top" count only next to the type.
    ('Rook J. A Talk on Larks. 2nd Annual Quillfern Meeting. Poster presentation.',
     'Poster presentation'),
    ('Rook J. The First Larks. Poster, Quillfern Meeting.', 'Poster'),
    ('Rook J. Best practice in larks. Poster presentation, Quillfern Meeting.',
     'Poster presentation'),
    ('Rook J. Larks from the top end of the bay. Oral presentation, Quillfern Meeting.',
     'Oral presentation'),
    # A prize word inside another word is none.
    ('Rook J. Larks and awareness. Poster, Quillfern Meeting.', 'Poster'),
    ('Rook J. Breadwinner larks. Poster, Quillfern Meeting.', 'Poster'),
])
def test_presentation_type_note_keeps_a_type_no_prize_word_precedes(text, expected):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == expected


@pytest.mark.parametrize('text', [
    # #1570 round 3: a word right before the type that qualifies it names
    # another format than the type alone.
    'Rook J. A Talk on Larks. Quillfern Meeting, Sept 2004. (Short Oral presentation)',
    'Rook J. A Talk on Larks. Quillfern Meeting, 2004. (Scientific Salon Oral Presentation).',
    'Rook J. A Talk on Larks. Invited oral presentation, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Late-breaking poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Extra-oral poster, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Topical poster session, Quillfern Meeting.',
    'Rook J. Best of the annual poster session, Quillfern Meeting.',
    'Rook J. A Talk on Larks. Quillfern Meeting Modalidad e-Poster.',
    # Spaces alone do not end the clause.
    'Rook J. A Talk on Larks. Quillfern Symposium  Platform presentation.',
    # One qualified occurrence is enough: the line names two formats.
    'Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting; virtual poster 12.',
])
def test_presentation_type_note_is_empty_when_a_word_qualifies_the_type(text):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == ''


@pytest.mark.parametrize('text,expected', [
    # An article or determiner, a number among them, a preposition or a
    # conjunction does not qualify the type ...
    ('Rook J. A Talk on Larks. Accepted for oral presentation, Quillfern Meeting.',
     'Oral presentation'),
    ('Rook J. A Talk on Larks. Presented as a poster at the Quillfern Meeting.', 'Poster'),
    ('Rook J. A Talk on Larks. Presented as poster at the Quillfern Meeting.', 'Poster'),
    ('Rook J. A Talk on Larks. Shown in our poster session, Quillfern Meeting.', 'Poster session'),
    ('Rook J. A Talk on Larks. Presented with poster, Quillfern Meeting.', 'Poster'),
    ('Rook J. A Talk on Larks. Abstract and poster presentation, Quillfern Meeting.',
     'Poster presentation'),
    ('Rook J. A Talk on Larks. Quillfern Meeting 2004 poster.', 'Poster'),
    # ... nor does "accepted": the abstract's acceptance, not its format ...
    ('Rook J. A Talk on Larks. Accepted poster presentation at the Quillfern Meeting.',
     'Poster presentation'),
    # ... nor a word that punctuation or a tab sets off, or none at all.
    ('Poster presentation. Rook J. A Talk on Larks. Quillfern Meeting.', 'Poster presentation'),
    ('Rook J. A Talk on Larks. Type: poster. Quillfern Meeting.', 'Poster'),
    ('Rook J. A Talk on Larks, poster, Quillfern Meeting.', 'Poster'),
    ('Rook J. A Talk on Larks (Poster presentation). Quillfern Meeting.', 'Poster presentation'),
    ('Rook J. A Talk on Larks\tPoster presentation, Quillfern Meeting.', 'Poster presentation'),
])
def test_presentation_type_note_keeps_a_type_no_word_qualifies(text, expected):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == expected


@pytest.mark.parametrize('text', [
    # #1570 round 4 (FBNZIP 69's shape): the line says the meeting or the
    # talk did not take place, so the type names a talk nobody gave.
    'Rook J. A Talk on Larks. Selected for oral presentation, Quillfern Meeting '
    '(not held due to a storm).',
    'Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting. NOT  HELD.',
    'Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting. Cancelled due to a storm.',
    'Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting [canceled].',
    'Rook J. A Talk on Larks. Oral presentation, Quillfern Meeting. Postponed due to a storm.',
    'Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting (abstract withdrawn).',
])
def test_presentation_type_note_is_empty_for_an_event_that_did_not_take_place(text):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == ''


@pytest.mark.parametrize('text,expected', [
    # A meeting that took place keeps its type, online or as planned ...
    ('Rook J. A Talk on Larks. Poster presentation, Quillfern Meeting, held virtually due to '
     'a storm.', 'Poster presentation'),
    ('Rook J. A Talk on Larks. Oral presentation, Quillfern Meeting (held as planned).',
     'Oral presentation'),
    # ... and a status word inside a longer word is none.
    ('Rook J. Uncancelled larks. Poster, Quillfern Meeting.', 'Poster'),
    ('Rook J. Larks withdrawnness. Poster, Quillfern Meeting.', 'Poster'),
])
def test_presentation_type_note_keeps_the_type_of_an_event_that_took_place(text, expected):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == expected


@pytest.mark.parametrize('text', [
    # #1570 round 4 (YIFJUS 228's shape): the line lists two presentations,
    # so the type it states may be one's only, and the row covers both: two
    # "Presentation:" or "presentation at" items, two "presented at" items,
    # or meeting dates in two different months.
    'Rook J. A Talk on Larks. - Presentation: Quillfern Meeting. March 2008. - Poster '
    'Presentation: Wren Meeting. May 2008.',
    'Rook J. A Talk on Larks. Presentation: Quillfern Meeting. Poster Presentation: Wren Meeting.',
    'Rook J. A Talk on Larks. Poster presentation at the Quillfern Meeting. Poster presentation '
    'at the Wren Retreat.',
    'Rook J. A Talk on Larks. Poster. Presented at the Quillfern Meeting and presented at the '
    'Wren Retreat.',
    'Rook J. A Talk on Larks (November 2017). Poster session, Quillfern Meeting. Wren Meeting, '
    'December 2017.',
    'Rook J. A Talk on Larks. Poster, Quillfern Meeting, May 2008; Wren Meeting, May 2009.',
])
def test_presentation_type_note_is_empty_when_the_line_lists_several_presentations(text):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == ''


@pytest.mark.parametrize('text,expected', [
    # One presentation keeps its type: one item of each kind is one
    # presentation told twice ...
    ('Rook J. A Talk on Larks. Poster presentation: presented at the Quillfern Meeting, '
     'May 2008.', 'Poster presentation'),
    # ... and one month written twice, a range across two months, or a year
    # written with no month, is one meeting's date.
    ('Rook J. A Talk on Larks. Poster, Quillfern Meeting, 3-5 May 2008. Updated May 2008.',
     'Poster'),
    ('Rook J. A Talk on Larks. Poster, Quillfern Meeting, 30 September 2012 - 3 October 2012.',
     'Poster'),
    ('Rook J. A Talk on Larks. Poster, Quillfern Meeting 2003, Larchmere, May 2004.', 'Poster'),
])
def test_presentation_type_note_keeps_the_type_of_one_presentation(text, expected):
    assert presentation_type_note(text, _TALK_TITLE, _TALK_SHOWN) == expected


# --- #1259: a slide presentation and a talk the line states (JWVTMA, VFUZUF) ---

_LARK_TITLE = 'Larks in Winter'
_LARK_SHOWN = '1. Rook J. Larks in Winter. Quillfern Meeting; 2004; Larchmere.'


@pytest.mark.parametrize('text,expected', [
    # A slide presentation is a spoken type, like an oral one.
    ('Rook J. Larks in Winter.  Slide presentation at the Quillfern Meeting, 2004.',
     'Slide presentation'),
    ('Rook J. Larks in Winter. Slide presentation in Wren Rounds, Quillfern, 2004.',
     'Slide presentation'),
    ('Rook J. Larks in Winter (slide). Quillfern Meeting, 2004.', 'Slide'),
    # "Talk" opening a sentence, with "presented" or "given", then "at" or
    # "by", is a talk; the note is the one word.
    ('Rook J. Larks in Winter.  Talk presented at the Quillfern Meeting, 2004.', 'Talk'),
    ('Rook J. Larks in Winter. Talk presented by Wren K. at the Quillfern Meeting.', 'Talk'),
    ('Rook J. Larks in Winter? Talk given at the Quillfern Meeting, 2004.', 'Talk'),
    ('Talk given at the Quillfern Meeting: Larks in Winter. 2004.', 'Talk'),
    ('Rook J. Larks in Winter. TALK PRESENTED AT the Quillfern Meeting.', 'TALK'),
    # "talk" in brackets of its own, as "(oral)" stands (VFUZUF's shape).
    ('Rook J. Larks in Winter. Quillfern Meeting. July 2015. [Talk]', 'Talk'),
    ('Rook J. Larks in Winter (talk). Quillfern Meeting, 2004.', 'Talk'),
])
def test_presentation_type_note_reads_a_slide_presentation_and_a_stated_talk(text, expected):
    assert presentation_type_note(text, _LARK_TITLE, _LARK_SHOWN) == expected


@pytest.mark.parametrize('text', [
    # "talk" anywhere else is title prose, not a type.
    'Rook J. Larks in Winter: a talk presented at the Quillfern Meeting.',
    'Rook J. Pillow talk presented at the Quillfern Meeting.',
    'Rook J. Larks in Winter. Talk, Quillfern Meeting, 2004.',
    'Rook J. Larks in Winter. Talk on larks at the Quillfern Meeting.',
    'Rook J. Larks in Winter. Talk series at the Quillfern Meeting.',
    'Rook J. Larks in Winter. Talks presented at the Quillfern Meeting.',
    'Rook J. Larks in Winter. Talk presented, Quillfern Meeting.',
    'Rook J. Larks in Winter (talk show). Quillfern Meeting.',
    'Rook J. Larks in Winter (invited talk). Quillfern Meeting.',
    # "talk)" closes brackets that are not its own.
    'Rook J. Larks in Winter (Larks in a talk). Quillfern Meeting.',
    'Rook J. Larks in Winter. Quillfern Meeting [Larks in a talk].',
    # "slide" inside a longer word, or with no kind, is not a type.
    'Rook J. Slide-based larks. Quillfern Meeting, 2004.',
    'Rook J. Glass slide scanning of larks. Quillfern Meeting, 2004.',
    'Rook J. Larks in Winter. Slideshow presentation, Quillfern Meeting.',
    # #2120's guards still hold: an award or role context ...
    'Rook J. Larks in Winter. Best slide presentation, Quillfern Meeting.',
    'Rook J. Larks in Winter. Moderator, slide session, Quillfern Meeting.',
    'Rook J. Larks in Winter. Prize. Talk presented at the Quillfern Meeting.',
    'Rook J. Larks in Winter. Session chair. Talk presented at the Quillfern Meeting.',
    'Rook J. Larks in Winter. Best [Talk], Quillfern Meeting.',
    'Rook J. Larks in Winter. Quillfern Meeting. [Talk] award.',
    # ... two types ...
    'Rook J. Larks in Winter. Slide or poster presentation, Quillfern Meeting.',
    'Rook J. Larks in Winter. Talk presented at the Quillfern Meeting. Poster, Wren Meeting.',
    'Rook J. Larks in Winter. Talk presented at the Quillfern Meeting (oral presentation).',
    # ... a word that qualifies it ...
    'Rook J. Larks in Winter. Short slide presentation, Quillfern Meeting.',
    # ... and a talk that did not take place.
    'Rook J. Larks in Winter. Talk presented at the Quillfern Meeting (cancelled).',
])
def test_presentation_type_note_is_empty_for_talk_and_slide_outside_a_plain_statement(text):
    assert presentation_type_note(text, _LARK_TITLE, _LARK_SHOWN) == ''


@pytest.mark.parametrize('title,phrase', [
    ('A Talk on Larks', 'Talk presented at'),
    ('Larks on Slide Rules', 'Slide presentation at'),
])
def test_presentation_type_note_is_empty_when_the_title_names_talk_or_slide(title, phrase):
    text = f'Rook J. {title}. {phrase} the Quillfern Meeting, 2004.'
    assert presentation_type_note(text, title, _LARK_SHOWN) == ''


def test_presentation_type_note_is_empty_when_the_row_already_prints_the_talk():
    text = 'Rook J. Larks in Winter.  Talk presented at the Quillfern Meeting, 2004.'
    shown = '1. Rook J. Larks in Winter. Talk presented at the Quillfern Meeting; 2004.'
    assert presentation_type_note(text, _LARK_TITLE, shown) == ''


def test_pubmed_title_question_keeps_its_mark_without_a_period():
    """#2069 through the enrichment path: an untitled line that names the
    PMID renders PubMed's title, and its "?" is not followed by a "."."""
    entry = _entry({'authors': 'Doe J', 'year': '2021', 'journal': 'Glade Rev'},
                   {'pubmed_title': 'Is the Fern a Moss?', 'pubmed_pmid': '4242'})
    entry['text'] = 'Doe J. Glade Rev. 2021. PMID: 4242'

    citation, _, _ = _format_citation(entry, 1)

    assert citation == '1. Doe J. Is the Fern a Moss? Glade Rev. 2021.'
