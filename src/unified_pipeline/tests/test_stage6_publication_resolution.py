"""PR #737 round 4, points 1/2/3 and 8-15: one resolver, before any rendering.

`stage6/normalization/publication.py` is where a raw bibliography entry
becomes a `ResolvedPublication` whose every field is already the text a
renderer prints. This file is its contract:

- the None guards (#659) on all three top-level keys, plus the type behind
  each. Measured, no farm entry exercises either guard -- `enrichment_data`
  is *absent* in 18,913 of the 20,582 local entries and a dict in the other
  1,669, never `''` and never null -- so both are hardening against a shape
  nothing upstream enforces, and this file is where that stays true;
- enrichment-over-extracted precedence, in both directions, for each of the
  six PubMed keys;
- non-text coercion for every field the renderer prints, which is what
  replaced the per-field `isinstance` guards (points 13 and the off-diff
  item: `authors`/`title`/`journal`/`book_title` had none at all);
- author normalization happening exactly once, at resolve time, not inside
  the render loop (point 14);
- the drift guard against `stage4/schemas.py`, so a stage-4 field the
  bibliography cannot render is a failing test rather than silent content
  loss.

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_publication_resolution.py -p no:cacheprovider

Self-contained: pure functions over dicts. No DB, no network, no LLM, no PII.
"""

import sys
from decimal import Decimal
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage6.normalization import publication  # noqa: E402
from unified_pipeline.stage6.normalization.publication import (  # noqa: E402
    PublicationFields,
    PubMedEnrichment,
    ResolvedPublication,
    resolve_publication,
)

# ---------------------------------------------------------------------------
# #659: the three top-level keys, absent / explicitly null / wrongly typed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('entry', [
    {},
    {'extracted_fields': None, 'enrichment_data': None, 'enriched_fields': None},
    {'extracted_fields': {}, 'enrichment_data': {}, 'enriched_fields': []},
    # No farm entry carries these two as '' -- an unenriched entry omits the
    # key entirely (measured: enrichment_data absent 18,913 / dict 1,669,
    # enriched_fields absent 18,369 / list 2,213). Kept because '' has no
    # .get and nothing upstream forbids it.
    {'extracted_fields': {}, 'enrichment_data': '', 'enriched_fields': ''},
    # Nothing writes these, but nothing type-checks a json.load either.
    {'extracted_fields': ['a'], 'enrichment_data': ['b'], 'enriched_fields': {'c': 1}},
    {'extracted_fields': 7, 'enrichment_data': 7, 'enriched_fields': 7},
])
def test_resolve_publication_never_raises_on_a_malformed_entry(entry):
    """Every top-level shape the pipeline can hand this resolves to the empty
    record rather than raising. The `or` handles absent and null; the
    isinstance behind it handles a value of the wrong type."""
    assert resolve_publication(entry) == ResolvedPublication()


def test_resolve_publication_reads_a_non_dict_extracted_fields_as_empty():
    """A list-shaped `extracted_fields` must not reach `.get` -- and must not
    take any field from the entry either."""
    resolved = resolve_publication(
        {'extracted_fields': [{'authors': 'Smith J'}], 'enrichment_data': {}}
    )

    assert resolved.authors == ''
    assert resolved == ResolvedPublication()


# ---------------------------------------------------------------------------
# Non-text coercion: the fix for points 13 and the off-diff item, by
# construction rather than by four more isinstance calls
# ---------------------------------------------------------------------------

#: Every field the renderer prints as prose. A number is not a title and a
#: list is not a publisher, so none of these may survive as anything but a
#: string. `authors`/`title`/`journal`/`book_title` are the four that carried
#: no guard at all before this module existed.
_PROSE_FIELDS = (
    'authors', 'title', 'journal', 'book_title', 'editors', 'publisher',
    'conference_name', 'location', 'formatted_citation',
)

#: The shapes raw stage-4 LLM JSON has actually been observed to produce for
#: a field the prompt asked for as a string (#442, #450, #554), plus the
#: scalars that would render a number where a name belongs.
_NON_TEXT_VALUES = (None, 42, 4.5, True, False, ['a', 'b'], {'a': 1}, (), Decimal('3'))


@pytest.mark.parametrize('field', _PROSE_FIELDS)
@pytest.mark.parametrize('value', _NON_TEXT_VALUES)
def test_prose_field_that_is_not_a_string_resolves_to_empty(field, value):
    resolved = resolve_publication({'extracted_fields': {field: value}})

    assert getattr(resolved, field) == '', f"{field}={value!r}"


#: The same fields minus `formatted_citation`, whose positive direction
#: depends on `formatting_source` and is covered in its own section below.
_PROSE_FIELDS_CARRIED_VERBATIM = tuple(
    f for f in _PROSE_FIELDS if f != 'formatted_citation')


@pytest.mark.parametrize('field', _PROSE_FIELDS_CARRIED_VERBATIM)
def test_prose_field_that_is_a_string_is_carried_through(field):
    """The other half: the coercion must not eat a real value. `authors` is
    normalized on the way through, so it gets a name already in Vancouver
    form; the rest are verbatim."""
    value = 'Smith J' if field == 'authors' else 'A Real Value'
    resolved = resolve_publication({'extracted_fields': {field: value}})

    assert getattr(resolved, field) == value


#: The fields that are a number or an identifier rather than prose. Stage 4
#: writes an int for these (69 int `year` and 1 int `volume` across the
#: 20,582-entry farm), so unlike the prose fields a number is a real value.
#:
#: `year` is in this tuple as of round 5 and that is the point of the tuple:
#: it was the one field routed around both coercers, so every shape below
#: reached the page as its own repr. Nothing about it is special, and the
#: table is what says so.
_SCALAR_FIELDS = ('year', 'volume', 'issue', 'pages', 'doi', 'pmid', 'pmcid')


@pytest.mark.parametrize('field', _SCALAR_FIELDS)
@pytest.mark.parametrize('value,expected', [
    ('12', '12'), (12, '12'), (12.5, '12.5'), (Decimal('12'), '12'),
    (None, ''), ('', ''), (0, ''), (True, ''), (False, ''),
    (['12'], ''), ({'v': 12}, ''),
])
def test_scalar_field_renders_a_number_and_nothing_else(field, value, expected):
    resolved = resolve_publication({'extracted_fields': {field: value}})

    assert getattr(resolved, field) == expected, f"{field}={value!r}"


def test_target_name_keeps_its_none_and_drops_a_non_string():
    """`target_name` is the one field that stays `str | None`: the caller
    distinguishes "no author to bold" from "an empty name". An empty string
    is a real, distinct value and is preserved; a list is not a name."""
    assert resolve_publication({}).target_name is None
    assert resolve_publication(
        {'extracted_fields': {'target_name': None}}).target_name is None
    assert resolve_publication(
        {'extracted_fields': {'target_name': ''}}).target_name == ''
    assert resolve_publication(
        {'extracted_fields': {'target_name': 'Smith J'}}).target_name == 'Smith J'
    assert resolve_publication(
        {'extracted_fields': {'target_name': ['Smith J']}}).target_name is None


def test_enriched_fields_is_a_tuple_and_a_non_list_is_dropped():
    """A frozen record cannot carry a list without lying about being frozen.
    A non-list value resolves to empty rather than being iterated character
    by character. (The farm shape is absent-or-list: 18,369 entries omit the
    key and 2,213 carry a non-empty list. `''` is the hardening case.)"""
    assert resolve_publication(
        {'enriched_fields': ['title', 'journal']}).enriched_fields == ('title', 'journal')
    assert resolve_publication({'enriched_fields': ''}).enriched_fields == ()
    assert resolve_publication({'enriched_fields': 'title'}).enriched_fields == ()
    assert resolve_publication({'enriched_fields': None}).enriched_fields == ()


def test_resolved_publication_cannot_be_mutated_by_a_renderer():
    resolved = resolve_publication({'extracted_fields': {'title': 'A Paper'}})

    with pytest.raises(Exception):
        resolved.title = 'Something Else'  # type: ignore[misc]


# ---------------------------------------------------------------------------
# The year: the last field that bypassed both coercers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('value,expected', [
    ('2021', '2021'),
    (2021, '2021'),
    ('', ''),
])
def test_year_renders_a_string_or_an_int(value, expected):
    assert resolve_publication({'extracted_fields': {'year': value}}).year == expected


#: What `str(fields.get('year', ''))` -- the expression this replaced -- put
#: on the page for each shape, against what `_scalar_text` puts there now.
#: Every row is a repr the old expression rendered into a citation.
_YEAR_REPR_LEAKS = (
    (None, 'None'),
    ([2021], '[2021]'),
    ({'year': 2021}, "{'year': 2021}"),
    (True, 'True'),
    (0, '0'),
    (0.0, '0.0'),
)


@pytest.mark.parametrize('value,old_repr', _YEAR_REPR_LEAKS)
def test_a_non_year_shape_no_longer_reaches_the_page_as_its_repr(value, old_repr):
    """`year` was carried across the split as a bare `str()`, which is not a
    coercion: it printed the repr of whatever stage 4 wrote. The docstring
    that guarded it claimed the two expressions "differ on exactly one
    input"; measured, they differ on all six rows of this table.

    The corpus-visible one is `None`. 381 of the 20,582 farm entries carry
    `year: null` and 299 of them rendered the literal text "None" into a
    citation -- many reading exactly "18. None.". After this they render no
    year, which is also the cosmetic defect PR #737's own body noted on
    farm 2082's "Legislative Norms in the Twenty-First Century" entry."""
    resolved = resolve_publication({'extracted_fields': {'year': value}})

    assert str(value) == old_repr, 'the table must state the real old output'
    assert resolved.year == ''


def test_an_absent_and_a_null_year_are_now_the_same_absence():
    assert resolve_publication({'extracted_fields': {}}).year == ''
    assert resolve_publication({'extracted_fields': {'year': None}}).year == ''


# ---------------------------------------------------------------------------
# #728: the S4 chapter title, which stage 4 writes under a different key
# ---------------------------------------------------------------------------

def test_a_chapter_title_fills_the_title_slot_when_stage4_wrote_no_title():
    """The measured S4 shape, and the whole of #728: stage 4's S4 schema has
    no `title` key -- 53 of the 95 farm S4 entries carry `chapter_title` and
    no `title` at all (zero carry `title: null`).

    49 of those 53 change what they render. The other four are the two
    guards this file pins either side of this test: one carries
    `chapter_title: null`, three already had a PubMed title."""
    resolved = resolve_publication({'extracted_fields': {
        'chapter_title': 'Genomic Instability in Human Premature Aging',
        'book_title': 'Aging at the Molecular Level',
    }})

    assert resolved.title == 'Genomic Instability in Human Premature Aging'
    assert resolved.book_title == 'Aging at the Molecular Level'


@pytest.mark.parametrize('title', ['A Real Title', 'Extracted'])
def test_an_extracted_title_outranks_the_chapter_title(title):
    """The other 42 farm S4 entries carry both, because stage 5d writes a
    `title` back. `chapter_title` is a fall-through, never an override -- the
    reason the fix cannot render the chapter twice."""
    resolved = resolve_publication({'extracted_fields': {
        'title': title,
        'chapter_title': 'The Chapter Title',
    }})

    assert resolved.title == title


def test_the_cv_chapter_title_outranks_a_pubmed_title():
    """Unit E: the CV's wording renders; dedup still compares PubMed's."""
    resolved = resolve_publication({
        'extracted_fields': {'chapter_title': 'The Chapter Title'},
        'enrichment_data': {'pubmed_title': 'The PubMed Title'},
    })

    assert (resolved.title, resolved.identity_title) == ('The Chapter Title', 'The PubMed Title')


@pytest.mark.parametrize('value', _NON_TEXT_VALUES)
def test_a_non_text_chapter_title_resolves_to_empty_like_every_other_field(value):
    """It goes through `_text` like the rest -- a new field is not a new hole
    in the coercion."""
    assert resolve_publication(
        {'extracted_fields': {'chapter_title': value}}).title == ''


@pytest.mark.parametrize('title', ['', None, []])
def test_an_empty_title_of_any_shape_falls_through_to_the_chapter_title(title):
    """`''`, an explicit null and a non-text shape all mean "no title", so
    all three reach the chapter title rather than only the absent key."""
    resolved = resolve_publication({'extracted_fields': {
        'title': title,
        'chapter_title': 'The Chapter Title',
    }})

    assert resolved.title == 'The Chapter Title'


# ---------------------------------------------------------------------------
# Enrichment precedence, in both directions
# ---------------------------------------------------------------------------

_PRECEDENCE_PAIRS = (
    ('pubmed_authors', 'authors'),
    ('pubmed_journal', 'journal'),
    ('pubmed_volume', 'volume'),
    ('pubmed_issue', 'issue'),
    ('pubmed_pages', 'pages'),
)


@pytest.mark.parametrize('enriched_key,field', _PRECEDENCE_PAIRS)
def test_the_pubmed_value_outranks_the_extracted_one(enriched_key, field):
    resolved = resolve_publication({
        'extracted_fields': {field: 'Extracted'},
        'enrichment_data': {enriched_key: 'Enriched'},
    })

    assert getattr(resolved, field) == 'Enriched'


#: Stands for "the key is not in the enrichment dict at all", which is a
#: third case distinct from a null value and an empty one.
_KEY_ABSENT = object()


@pytest.mark.parametrize('enriched_key,field', _PRECEDENCE_PAIRS)
@pytest.mark.parametrize(
    'enrichment_value', [_KEY_ABSENT, None, ''],
    ids=['absent', 'null', 'empty'],
)
def test_absent_null_and_empty_enrichment_all_fall_back(
    enriched_key, field, enrichment_value
):
    """An empty enrichment value is what stage 5 writes when PubMed had no
    such field -- it means "no enrichment", not "render nothing"."""
    enrichment = (
        {} if enrichment_value is _KEY_ABSENT else {enriched_key: enrichment_value})
    resolved = resolve_publication({
        'extracted_fields': {field: 'Extracted'},
        'enrichment_data': enrichment,
    })

    assert getattr(resolved, field) == 'Extracted'


@pytest.mark.parametrize('enriched_key,field', _PRECEDENCE_PAIRS)
def test_a_non_text_enrichment_value_falls_back_rather_than_poisoning_the_field(
    enriched_key, field
):
    """The enrichment side gets the same coercion as the extracted side, so a
    list-shaped PubMed value cannot render its repr -- and the good extracted
    value is used instead of being shadowed by it."""
    resolved = resolve_publication({
        'extracted_fields': {field: 'Extracted'},
        'enrichment_data': {enriched_key: ['Enriched']},
    })

    assert getattr(resolved, field) == 'Extracted'


# ---------------------------------------------------------------------------
# Point 14: author normalization runs once, here, not during rendering
# ---------------------------------------------------------------------------

def test_authors_are_normalized_while_the_record_is_built():
    resolved = resolve_publication(
        {'extracted_fields': {'authors': 'Kelly, R, Pirog, R'}})

    assert resolved.authors == 'Kelly R, Pirog R'


def test_the_enriched_author_list_is_normalized_too():
    """Precedence first, normalization second -- a PubMed author list is not
    exempt from the Vancouver rule."""
    resolved = resolve_publication({
        'extracted_fields': {'authors': 'Extracted, A'},
        'enrichment_data': {'pubmed_authors': 'Watson, K.,,'},
    })

    assert resolved.authors == 'Watson K'


def test_the_pubmed_author_list_takes_the_cvs_suffix_back():
    """#1438 (VXHPXT 236 shape): PubMed's list replaces the CV's, and the
    suffix the CV's own line gives an author comes with it."""
    resolved = resolve_publication({
        'text': '1. Brask A, Quorn JD 4th, Tarnby TL. A study.',
        'extracted_fields': {'authors': 'Brask A, 4th QJ, Tarnby TL'},
        'enrichment_data': {'pubmed_authors': 'Brask A, Quorn JD, Tarnby TL'},
    })

    assert resolved.authors == 'Brask A, Quorn JD 4th, Tarnby TL'


def test_the_extracted_author_list_is_not_given_a_suffix():
    """Without a PubMed list the CV's own (stage 4's) list renders as is."""
    resolved = resolve_publication({
        'text': 'Brask A, Quorn JD Jr. A study.',
        'extracted_fields': {'authors': 'Brask A, Quorn JD'},
    })

    assert resolved.authors == 'Brask A, Quorn JD'


def test_author_normalization_runs_exactly_once_per_entry(monkeypatch):
    """Point 14's actual claim, not a proxy for it: rendering is no longer
    allowed to normalize, so the normalizer is called once while the record
    is constructed and never again."""
    calls = []
    real = publication._normalize_author_names

    def counting(authors):
        calls.append(authors)
        return real(authors)

    monkeypatch.setattr(publication, '_normalize_author_names', counting)

    resolve_publication({'extracted_fields': {'authors': 'Kelly, R, Pirog, R'}})

    assert calls == ['Kelly, R, Pirog, R']


# ---------------------------------------------------------------------------
# Points 2/10/11: the stage-5d reconciliation happens before any rendering
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# #481: a chapter PubMed indexed under its book series (NTCULM 184, ZCTARO
# 280). Titles and names are invented.
# ---------------------------------------------------------------------------

_SERIES_CHAPTER = {
    'extracted_fields': {
        'chapter_title': 'Chapter 4: Dissecting example helicases',
        'book_title': 'Methods in Example Science',
        'editors': 'Doe J, Roe R',
        'publisher': 'Example Press',
    },
    'enrichment_data': {
        'pubmed_title': 'Dissecting example helicases.',
        'pubmed_journal': 'Methods Example Sci',
    },
}


def test_a_chapter_pubmed_indexed_under_its_series_resolves_the_series():
    resolved = resolve_publication(_SERIES_CHAPTER)

    assert resolved.series == 'Methods Example Sci'
    # The journal is kept, so dedup's identity keys read what they always read.
    assert resolved.journal == 'Methods Example Sci'


@pytest.mark.parametrize('case, fields, enrichment', [
    ('no book title: an article with a stray publisher stays an article',
     {'book_title': None}, {}),
    ('no publisher: nothing for the book trailer to name',
     {'publisher': ''}, {}),
    ('PubMed matched another chapter of the same CV line (farm 2054 396)',
     {}, {'pubmed_title': 'Targeted formation of example lesions'}),
    ('PubMed gave no title to compare',
     {}, {'pubmed_title': ''}),
    ('no PubMed journal',
     {}, {'pubmed_journal': ''}),
    ('a publisher carrying the line\'s citation tail (ECXGAT 297): not a publisher',
     {'publisher': 'Example Press, Totowa, NJ. Methods Example Sci. 2001;165:257-67.'}, {}),
])
def test_series_is_resolved_only_for_that_shape(case, fields, enrichment):
    entry = {
        'extracted_fields': {**_SERIES_CHAPTER['extracted_fields'], **fields},
        'enrichment_data': {**_SERIES_CHAPTER['enrichment_data'], **enrichment},
    }

    assert resolve_publication(entry).series == '', case


def test_a_stage5d_citation_arrives_already_topped_up():
    resolved = resolve_publication({'extracted_fields': {
        'formatted_citation': 'Welcome to parenting. 2010.',
        'formatting_source': 'stage_5d_llm',
        'publisher': 'GNYHA',
    }})

    assert resolved.formatted_citation == 'Welcome to parenting. GNYHA; 2010.'


@pytest.mark.parametrize('fields', [
    {'formatted_citation': '', 'formatting_source': 'stage_5d_llm'},
    {'formatted_citation': 'Some other formatter wrote this.',
     'formatting_source': 'stage_4_llm'},
    {'formatted_citation': 'No source at all.'},
    {'formatted_citation': ['a list'], 'formatting_source': 'stage_5d_llm'},
])
def test_anything_but_a_stage5d_citation_resolves_to_no_citation(fields):
    """`formatted_citation` is non-empty on the record only when stage 5d's
    LLM wrote it. Everything else means "assemble this entry from its own
    fields", and the renderer reads that from the record alone -- it never
    has to know who wrote the string or what the source key is called."""
    assert resolve_publication({'extracted_fields': fields}).formatted_citation == ''


@pytest.mark.parametrize('crossref, expected', [
    ({'volume': '23', 'issue': '4', 'pages': '689-717'}, 'Brindle Q. A title. Larch Clin. 1985;23(4):689-717.'),
    # Stage 5 writes null for a value Crossref lacks; a non-dict match is ignored.
    ({'volume': '23', 'issue': None, 'pages': None}, 'Brindle Q. A title. Larch Clin. 1985;23:689.'),
    ('not a record', 'Brindle Q. A title. Larch Clin. 1985;23:689.'),
])
def test_a_stage5d_citation_takes_crossrefs_issue_and_last_page(crossref, expected):
    """#1872: the resolver hands the entry's `crossref_match` to the trailer
    completion; the cases of the completion itself are in
    test_stage6_citation_matching.py."""
    resolved = resolve_publication({'crossref_match': crossref, 'extracted_fields': {
        'formatted_citation': 'Brindle Q. A title. Larch Clin. 1985;23:689.',
        'formatting_source': 'stage_5d_llm',
    }})

    assert resolved.formatted_citation == expected


def test_a_non_string_editors_value_cannot_reach_the_stage5d_safety_net():
    """The guard `_append_missing_stage5d_values` used to carry itself. It is
    now upstream of the call, so the matcher never sees a list and the
    citation is left exactly as stage 5d wrote it."""
    resolved = resolve_publication({'extracted_fields': {
        'formatted_citation': 'Doe J. A Chapter. In: Book. Acme Press; 2020.',
        'formatting_source': 'stage_5d_llm',
        'editors': ['Smith A', 'Jones B'],
        'publisher': 'Acme Press',
    }})

    assert resolved.formatted_citation == (
        'Doe J. A Chapter. In: Book. Acme Press; 2020.')


_EIGHT_AUTHORS = 'Ash A, Birch B, Cedar C, Daly D, Elm E, Fir F, Gorse G M, Holly H'


def _stage5d(citation, authors, target_name='Gorse GM'):
    return resolve_publication({'extracted_fields': {
        'formatted_citation': citation, 'formatting_source': 'stage_5d_llm',
        'authors': authors, 'target_name': target_name}}).formatted_citation


def test_a_stage5d_et_al_the_source_lacks_gets_the_whole_source_list():
    """#1259: 5d's "first 6, et al." rule cut the CV owner (here the
    seventh author, Gorse) from their own citation. Stage 4's list replaces
    the author segment; the rest of 5d's citation is kept."""
    assert _stage5d('Ash A, Birch B, Cedar C, Daly D, Elm E, Fir F, et al. A title. J Wood. 2020;1:2-3.',
                    _EIGHT_AUTHORS) == (
        'Ash A, Birch B, Cedar C, Daly D, Elm E, Fir F, Gorse GM, Holly H. A title. J Wood. 2020;1:2-3.')


@pytest.mark.parametrize('citation, authors', [
    # the owner is still in 5d's citation: a cut list alone is left as 5d wrote it
    ('Ash A, Birch B, Gorse GM, et al. A title. 2020.', 'Ash A, Birch B, Gorse G M, Holly H'),
    # the source itself says "et al."
    ('Ash A, Birch B, et al. A title. 2020.', 'Ash A, Birch B, Gorse G, et al'),
    # the "et al." is the editors', after the title
    ('Ash A. A chapter. In: Birch B, et al., eds. A book. 2020.', 'Ash A, Gorse G'),
    # stage 4 split an author in two ("Perri, G., M"): its list would render that
    ('Ash A, Birch B, et al. A title. 2020.', 'Ash, A, Birch, B, Perri, G., M, Gorse, G'),
    # the source list does not start with the authors 5d kept (a misspelling)
    ('Ash A, Birch B, et al. A title. 2020.', 'Ash A, Brich B, Cedar C, Gorse GM'),
    # no source list at all
    ('Ash A, Birch B, et al. A title. 2020.', ''),
])
def test_a_stage5d_citation_is_left_alone_otherwise(citation, authors):
    assert _stage5d(citation, authors) == citation


def test_a_damaged_stage4_list_gives_way_to_the_cvs_own_line() -> None:
    """#1259 on the EBYSBC batch: stage 4 split an author ("Gorse, G" read
    as "G" and "Gorse"), so its list is not printed. The entry's own `text`
    still holds the run; the authors after 5d's six come from it."""
    resolved = resolve_publication({
        'text': '12. Ash A, Birch B, Cedar C, Daly D, Elm E, Fir F, Gorse G M, Holly H. A title. J Wood 2020.',
        'extracted_fields': {
            'formatted_citation': 'Ash A, Birch B, Cedar C, Daly D, Elm E, Fir F, et al. A title. J Wood. 2020.',
            'formatting_source': 'stage_5d_llm',
            'authors': 'Ash A, Birch B, Cedar C, Daly D, Elm E, Fir F, G, Gorse, Holly H',
            'target_name': 'Gorse GM'}})

    assert resolved.formatted_citation == (
        'Ash A, Birch B, Cedar C, Daly D, Elm E, Fir F, Gorse GM, Holly H. A title. J Wood. 2020.')


def _group_twin(**overrides):
    """An S8 talk dated only by its year group (#1803), 5d's citation yearless."""
    entry = {
        'text': 'Quillfern Retreat (Larchmere, ZZ)',
        'group_year': '1983',
        'extracted_fields': {
            'year': '1983', 'location': 'Larchmere, ZZ',
            'formatted_citation': 'Quillfern Retreat; Larchmere, ZZ.',
            'formatting_source': 'stage_5d_llm'}}
    fields = overrides.pop('fields', {})
    entry.update(overrides)
    entry['extracted_fields'].update(fields)
    return entry


def test_a_group_filled_year_reaches_the_stage5d_citation():
    """#1810: the year stage 4 took from the line's year group."""
    assert resolve_publication(_group_twin()).formatted_citation == (
        'Quillfern Retreat; 1983; Larchmere, ZZ.')


@pytest.mark.parametrize('overrides', [
    {'group_year': None},                       # not a group twin
    {'group_year': 1983},                       # not 3b's string
    {'group_year': '1982'},                     # stage 4 dated it otherwise
    {'fields': {'year': None}},                 # no year to add
    {'group_year': 'True', 'fields': {'year': True}},  # a bool is not a year
    {'fields': {'formatting_source': 'other'}},  # not a 5d citation
])
def test_only_a_group_filled_year_is_added(overrides):
    """A year 5d left out for any other reason may be one stage 4 misread."""
    resolved = resolve_publication(_group_twin(**overrides))
    # '' for the citation stage 5d did not write, which is not printed at all.
    assert resolved.formatted_citation in ('Quillfern Retreat; Larchmere, ZZ.', '')


def test_an_int_year_equal_to_the_group_year_is_added():
    """Stage 4 can hand back the year as a number; it is the same year."""
    entry = _group_twin(fields={'year': 1983})
    assert resolve_publication(entry).formatted_citation == (
        'Quillfern Retreat; 1983; Larchmere, ZZ.')


# ---------------------------------------------------------------------------
# #1570: an S8 abstract number and meeting month, only as the line writes them
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('value,text,expected', [
    ('K-20', 'A Talk. Larks Meeting, Larchmere, May 22, 2000, K-20', 'K-20'),
    ('3(6):476-477', '202. Rook J. A Talk. Proc Larks 3(6):476-477, 2006.', '3(6):476-477'),
    (175, 'Rook J. A Talk. Larks Day, abstract 175, 2025.', '175'),
    # The CV's own list number is not the abstract's (ECXGAT 369, 489), in
    # every shape the corpus opens a line with one (#1570 round 2: QZWBKQ,
    # WYNUCX, LTTYWI 387, TQXZNI 130, RGUNJV, web053 473).
    ('56', '56. Rook J. A Talk on Larks', ''),
    ('175', '175. Rook J. A Talk. Larks Day, 2016-2024.', ''),
    ('56', '*56. A Talk on Larks', ''),
    ('61', '61.* Rook J. A Talk on Larks', ''),
    ('112', '112.Analgesia for Larks. Larks Day', ''),
    ('100', '100.Rook J. A Talk on Larks', ''),
    ('2', '2 Rook J, A Talk on Larks', ''),
    ('56', '[56] A Talk on Larks', ''),
    ('56', '(56) A Talk on Larks', ''),
    ('56', '56) A Talk on Larks', ''),
    ('1056', '1056. A Talk on Larks', ''),
    ('608', '608: A Talk on Larks', ''),
    ('56.', '56. A Talk on Larks', ''),
    # Another number opening the line does not hide the abstract's.
    ('K-20', '3. A Talk on Larks, K-20', 'K-20'),
    ('12', '3. A Talk on Larks, abstract 12', '12'),
    # A longer opening number is not this one, and "56" in "1056" is no token.
    ('56', '1056. A Talk on Larks', ''),
    # Not written in the line at all, or only inside a longer number.
    ('W59', 'Rook J. A Talk on Larks', ''),
    ('20', 'Rook J. A Talk. Larks Day, 2020.', ''),
    (None, 'Rook J. A Talk on Larks', ''),
    (True, 'Rook J. A Talk on Larks', ''),
])
def test_abstract_number_resolves_only_when_its_line_writes_it(value, text, expected):
    entry = {'text': text, 'extracted_fields': {'abstract_number': value}}

    assert resolve_publication(entry).abstract_number == expected


@pytest.mark.parametrize('year,text,expected', [
    ('2023-10', 'Rook J (October 2023). A Talk.', '2023 October'),
    ('2018-09-12', 'A Talk. Larchmere, 12 September 2018.', '2018 September 12'),
    ('2000-05-22', 'A Talk. Larchmere, May 22, 2000, K-20', '2000 May 22'),
    # The line has the month but another day, or no day: the month alone.
    ('2018-09-12', 'A Talk. Larchmere, September 2018.', '2018 September'),
    ('2018-09-12', 'A Talk. Larchmere, 14 September 2018.', '2018 September'),
    ('2023-11', 'A Talk. Nov. 2023.', '2023 Nov'),
    ('2019-09', 'A Talk. Sept. 2019.', '2019 Sept'),
    # No month in the line, another month, another year, or no month stored.
    ('2011-06', '06/2011 A Talk.', ''),
    ('2023-10', 'A Talk. September 2023.', ''),
    ('2023-10', 'A Talk. October 2022.', ''),
    # A month name inside a longer word is not the month.
    ('2023-05', 'A Talk. Dismay 2023.', ''),
    # A bare year has no month of its own: `bare_year_date` reads its line.
    ('2023', 'A Talk. October 2023.', ''),
    (2023, 'A Talk. October 2023.', ''),
    (None, 'A Talk. October 2023.', ''),
    # A stored month keeps this path: no day range, and only its own month.
    ('2008-10-21', 'A Talk. Larchmere, 21-24 October 2008.', '2008 October'),
])
def test_meeting_date_is_the_month_and_day_its_line_writes(year, text, expected):
    entry = {'text': text, 'extracted_fields': {'year': year}}

    assert resolve_publication(entry).meeting_date == expected


@pytest.mark.parametrize('year,text,expected', [
    # #1570 round 3: stage 4 stored the line's "October 2015" as "2015".
    ('2015', 'Rook J. A Talk. Larks Day, Larchmere, October 2015.', '2015 October'),
    (2015, 'Rook J. A Talk. Larks Day, Larchmere, October 2015.', '2015 October'),
    # The day, or the range of days, as the line writes it, on either side.
    ('2018', 'A Talk. Larks Day, Larchmere, 15 Feb. 2018.', '2018 Feb 15'),
    ('2025', 'A Talk. Larks Day, April 17, 2025, Larchmere.', '2025 April 17'),
    ('2008', 'A Talk. Larks Day, Larchmere, 21-24 October 2008.', '2008 October 21-24'),
    ('2008', 'A Talk. Larks Day, Larchmere, 21 – 24 October 2008.', '2008 October 21 – 24'),
    ('2017', 'A Talk. Larks Day, May 3-5, 2017, Larchmere.', '2017 May 3-5'),
    # The same month written twice is one month; the first is printed.
    ('2015', 'A Talk. Larks Day, 3 October 2015. Updated October 2015.', '2015 October 3'),
    # A month written with another year is not this year's.
    ('2016', 'A Talk. Larks Day, October 2015; Larchmere, March 2016.', '2016 March'),
    # A number after a numbering word is not a day; the day after the month
    # is. (A journal's volume, issue, number or supplement word refuses the
    # whole date now: see the next test.)
    ('2006', 'A Talk. Larks Day, Part 2 MAR 8 2006.', '2006 MAR 8'),
    ('2010', 'A Talk. Larks Day, No 5 April 2010.', '2010 April'),
    ('2015', 'A Talk. Larks Day, Board 12 May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, poster #12 May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Session 3 October 2015.', '2015 October'),
    ('2015', 'A Talk. Larks Day, Abstract 7 October 2015.', '2015 October'),
    ('2015', 'A Talk. Larks Day, Abstract No. 7 October 2015.', '2015 October'),
    # A number before the month that no numbering word precedes is a day.
    ('2015', 'A Talk. Larks Day, Larchmere 12 October 2015.', '2015 October 12'),
    ('2015', 'A Talk. Larks Day, Partial 12 October 2015.', '2015 October 12'),
    ('2015', 'A Talk. Larks Day, Counterpart 12 October 2015.', '2015 October 12'),
    # A day on both sides of the month: which is the meeting's is not said.
    ('2016', 'A Talk. Larks Day. First Online: 12 October 12 2016.', '2016 October'),
    ('2007', 'A Talk. Larks Day, 2 November 1, 2007.', '2007 November'),
    # A number no month has that many days of is no day either.
    ('2010', 'A Talk. Larks Day, Hall 45 May 2010.', '2010 May'),
    ('2010', 'A Talk. Larks Day, May 12-45, 2010.', '2010 May'),
    ('2013', 'A Talk. Larks Day, March 21-32, 2013.', '2013 March'),
    ('2015', 'A Talk. Larks Day, 0 May 2015.', '2015 May'),
    # The last day a month has is a day.
    ('2015', 'A Talk. Larks Day, October 31, 2015.', '2015 October 31'),
    # #1570 round 3: a session or room number is no journal locator, nor is
    # a letter and number after a place word or inside a title, nor a word
    # in parentheses after a number.
    ('2008', 'A Talk. Larks Day, Session 4, Hall B2, Larchmere, 21-24 October 2008.',
     '2008 October 21-24'),
    ('2015', 'A Talk on p53 in Larks. Larks Day, Larchmere, May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Poster P12, Larchmere, May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Room 101 (East), May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Room 12B3, May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day 2014 T5: Larchmere, May 2015.', '2015 May'),
    # #1570 round 4: a meeting's own numbers and codes are no journal
    # locator, after the date as before it, a number after "Abstract",
    # "Poster", "Board" or "Session" among them ...
    ('2015', 'A Talk. Larks Day, May 2015, Session 4, Hall B2.', '2015 May'),
    ('2015', 'A Talk. Larks Day, May 2015. Poster P12, Room 12B.', '2015 May'),
    ('2015', 'A Talk. Larks Day, May 2015. Abstract 123.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Abstract Number 123, May 2015.', '2015 May'),
    ('2004', 'A Talk. Larks Day, Larchmere, June 1-4, 2004. Poster No. 232.', '2004 June 1-4'),
    ('2015', 'A Talk. Larks Day, Board Number 12, May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Session No. 4, May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Tissue 3, May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Grp. 4, May 2015.', '2015 May'),
    ('2015', 'A Talk. Larks Day, Rooms 12A-14B, May 2015.', '2015 May'),
    # ... and so is a code with a letter on one end of its range, a title's
    # letters and numbers, an author's initial before a year, and the date's
    # own year before a colon.
    ('2011', 'A Talk. Symposium S2-26. Larks Day, 5-8 October 2011.', '2011 October 5-8'),
    ('2015', 'A 3D-T2 Talk. Larks Day, April 28, 2015.', '2015 April 28'),
    ('2015', 'A N1-S1 Talk. Larks Day, April 28, 2015.', '2015 April 28'),
    ('2015', 'Rook P. 2015. A Talk. Larks Day, May 2015.', '2015 May'),
    ('2022', 'A Talk. March 15-19, 2022: 69th Larks Day.', '2022 March 15-19'),
    # A single day, or a range of days, prints whole; a number before it
    # that is no day (a session's, or one past 31, or a year's last digits)
    # makes no list of days with it.
    ('2012', 'A Talk. Larks Forum, 21 October 2012.', '2012 October 21'),
    ('2012', 'A Talk. Larks Forum 20-21 October 2012.', '2012 October 20-21'),
    ('2012', 'A Talk. Larks Forum, Session 5, 21 October 2012.', '2012 October 21'),
    ('2012', 'A Talk. Larks Forum 45, 21 October 2012.', '2012 October 21'),
    ('2012', 'A Talk. Larks Forum 2011, 21 October 2012.', '2012 October 21'),
    ('2012', 'A Talk. Larks Forum 7, Larchmere, 21 October 2012.', '2012 October 21'),
    # A list before a number that is no day leaves the month: no day prints.
    ('2015', 'A Talk. Larks Day, Halls 20, 45 May 2015.', '2015 May'),
])
def test_a_bare_year_takes_the_month_and_days_its_line_writes(year, text, expected):
    entry = {'text': text, 'extracted_fields': {'year': year}}

    written = resolve_publication(entry).bare_year_date
    assert " ".join(part for part in written if part) == expected


@pytest.mark.parametrize('year,text', [
    # No month beside the year, or a month name inside a longer word.
    ('2015', 'A Talk. Larks Day, Larchmere, 2015.'),
    ('2015', 'A Talk. Larks Day, Dismay 2015.'),
    ('2015', 'A Talk. Larks Day, December 11-13, Larchmere 2015.'),
    # The end of a range that began in another month: the meeting began then.
    ('2012', 'A Talk. Larks Day, September 30 - October 3, 2012.'),
    ('2012', 'A Talk. Larks Day, 30 September – 3 October 2012.'),
    # After a journal locator, right after it or further on: the month may
    # be the issue's, not the meeting's (BLBVPD 2126's shape).
    ('2008', 'A Talk. Larks Day. Biol Larks 177: A116, Jun 2008.'),
    ('2008', 'A Talk. Larks Day. Biol Larks 177: 116, Jun 2008.'),
    ('2008', 'A Talk. Larks Day. Biol Larks 12(3):45-67. June 2008.'),
    ('1993', 'A Talk. Clin Larks 17(3):212A, 1993 (presented at Larks Day, '
             'Larchmere, May 9, 1993).'),
    ('2006', 'A Talk. Biol Larks 7: S41-S41 Suppl. 2 JUL 2006.'),
    ('2004', 'A Talk. Larks Day. Biol Larks 28(6):S111-S112 Larchmere, May 2004.'),
    ('2006', 'A Talk. Biol Larks 212 (9): 450 Suppl. S OCT 30 2006.'),
    ('2008', 'A Talk. Biol Larks 12(3) : 45-67, Larks Day, May 2008.'),
    # #1570 round 3: a volume and issue, or a page with a letter prefix after
    # a volume, an issue or a supplement, is a locator with no colon too.
    ('2006', 'A Talk. Biol Larks 31 (2), A140 Part 2 MAR 8 2006.'),
    ('2006', 'A Talk. Biol Larks, 31 (2), A140-A140 Part 1 MAR 8 2006.'),
    ('2006', 'A Talk. Biol Larks 31 (2), 140-141, May 2006.'),
    ('2006', 'A Talk. Biol Larks 31(Suppl. 1), 140, May 2006.'),
    ('2017', 'A Talk. Biol Larks, Vol. 9, Issue 2, E260-261. October 2017.'),
    ('2017', 'A Talk. Biol Larks 66 Suppl. (1) A223. June 2017.'),
    ('2015', 'A Talk. Biol Larks 12, e1234. May 2015.'),
    ('2015', 'A Talk. Biol Larks, Volume 6, Supplement, Page S14, October 2015.'),
    ('2006', 'A Talk. Biol Larks 7, S12 Pt 2 JUL 4 2006.'),
    ('2006', 'A Talk. Biol Larks 7, S12-S14 Suppl 2 JUL 2006.'),
    # #1570 round 4: a journal locator anywhere in the line, before the date
    # or after it, where the month is the journal issue's: a volume, an
    # issue, a number or a supplement with its number or token (C6HDHA 34
    # and 36's shapes), a page marker with its page, a range of pages with
    # the same letter at both ends (C6HDHA 35's), a lettered page numbered
    # within its session, a volume and its issue (QZAGWC 221's, after the
    # date), or a volume and page.
    ('2018', 'A Talk. Larks Soc. Vol 138, Number Suppl_1, November 2018.'),
    ('2018', 'A Talk. Larks Soc. Number Suppl_1, November 2018.'),
    ('2018', 'A Talk. Biol Larks, Issue Supplement_1, May 2018.'),
    ('2018', 'A Talk. Biol Larks, Supplement_1, May 2018.'),
    ('2018', 'A Talk. Biol Larks Suppl_1, May 2018.'),
    ('2005', 'A Talk. Biol Larks Vol (13), October 2005.'),
    ('2010', 'A Talk. Biol Larks No. 5, April 2010.'),
    ('2019', 'A Talk. Larks Soc. Vol. 47, 01.2019. February 2019.'),
    ('2018', 'A Talk. Biol Larks, Volume 197, Issue Supplement_1, May 2018, Page A4577.'),
    ('2018', 'A Talk. Biol Larks, May 2018, Page A4577.'),
    ('2015', 'A Talk. Proc Larks Symp, pp. 1498-1501, 16-19 April 2015.'),
    ('2015', 'A Talk. Larks Day, 16 April 2015. Abstract book p. 69.'),
    ('1986', 'A Talk. Proc Larks, Pages 311, March 1986.'),
    ('2014', 'A Talk. Larks Day, 14-18 Sept 2014. Abstract Book: Page 44.'),
    ('2015', 'A Talk. Larks Day, May 2015. Abstract book, Pages: 12-14.'),
    ('2018', 'A Talk. Biol Larks, 570A-571A, October 2018.'),
    ('2016', 'A Talk. Larks Day, Sept 2016. Biol Larks, S744 - S745.'),
    ('2016', 'A Talk. Biol Larks, Apr 2016, S11.002.'),
    ('2016', 'A Talk. Biol Larks. Apr 2016, 86 (16 Supplement) S11.002.'),
    ('2016', 'A Talk. Biol Larks. Apr 2016, 86 (16 Supplement).'),
    ('2017', 'A Talk. Larks Day, 17 Jun 2017. Biol Larks 34 (2).'),
    ('2017', 'A Talk. Larks Day, 17 Jun 2017. Biol Larks 34, A116.'),
    ('2017', 'A Talk. Larks Day 17 Jun 2017, Larchmere. Biol Larks 34(2):151-152.'),
    ('2010', 'A Talk. Biol Larks Vol. 31 No. 5 April 2010, p 12.'),
    ('2014', 'A Talk. Biol Larks V28:No.9 September 2014.'),
    ('2015', 'A Talk. Larks Day, Suppl. 2 October 2015.'),
    ('2015', 'A Talk. Biol Larks Vol 3 May 2015.'),
    ('2015', 'A Talk. Biol Larks Volume 3 May 2015.'),
    ('2015', 'A Talk. Biol Larks Number 3 May 2015.'),
    ('2015', 'A Talk. Biol Larks Issue 3 May 2015.'),
    ('2015', 'A Talk. Biol Larks Supplement 2 October 2015.'),
    ('2010', 'A Talk. Larks Day, page 45 May 2010.'),
    # #1570 round 4: the last day of a list of days, or of a range the date
    # would print only the end of (TMQETQ 421 and 422's shape).
    ('2012', 'A Talk. Larks Forum 20, 21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 20 and 21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 20 AND 21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 20 & 21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 20/21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 20 to 21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 20 through 21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 20 thru 21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 20—21 October 2012.'),
    ('2012', 'A Talk. Larks Forum 18-19, 21 October 2012.'),
    # Two months written for the year: which one is the meeting's is not said.
    ('2015', 'A Talk. Larks Day, October 2015; Wren Day, November 2015.'),
    ('2015', 'A Talk. Larks Day, September 30, 2015 - October 3, 2015.'),
    # Not a bare year: a season, or a range, keeps its stored value.
    ('Fall 2015', 'A Talk. Larks Day, October 2015.'),
    ('2015-2016', 'A Talk. Larks Day, October 2015.'),
])
def test_a_bare_year_keeps_no_month_its_line_does_not_pin_down(year, text):
    entry = {'text': text, 'extracted_fields': {'year': year}}

    resolved = resolve_publication(entry)
    assert resolved.bare_year_date == ('', '')
    assert resolved.meeting_date == ''


@pytest.mark.parametrize('line,note,expected', [
    # #1570 round 4 (VDFTOD 106-108, 118's shape): a note the row prints
    # after the citation writes the month the bare year takes, as the line
    # writes it or in another spelling.
    ('A Talk. Larks Day, April 2020.', 'April 2020 - *Cancelled due to a storm', True),
    ('A Talk. Larks Day, April 2020.', 'Apr. 2020 session cancelled', True),
    ('A Talk. Larks Day, April 2020.', 'APRIL session postponed', True),
    ('A Talk. Larks Day, September 2020.', 'Sept. 2020 session cancelled', True),
    ('A Talk. Larks Day, Sept 2020.', 'September session cancelled', True),
    # Another month, a month name inside a word, or no month at all.
    ('A Talk. Larks Day, April 2020.', 'May 2020 - Cancelled due to a storm', False),
    ('A Talk. Larks Day, April 2020.', 'Aprils cancelled', False),
    ('A Talk. Larks Day, March 2020.', 'Grammar session cancelled', False),
    ('A Talk. Larks Day, April 2020.', 'cancelled due to a storm', False),
    ('A Talk. Larks Day, April 2020.', '', False),
    # A bare year the line writes no month beside takes no month to repeat.
    ('A Talk. Larks Day, 2020.', 'April 2020 - Cancelled due to a storm', False),
])
def test_a_bare_year_month_is_found_in_a_note_in_any_spelling(line, note, expected):
    entry = {'text': line, 'extracted_fields': {'year': '2020'}}

    assert resolve_publication(entry).bare_year_date.is_month_written_in(note) is expected


# ---------------------------------------------------------------------------
# Drift guard against stage 4's own schemas
# ---------------------------------------------------------------------------

#: The nine publication taxonomy codes `sections/bibliography.py` renders
#: (`pub_codes`, line 179). S0 is the researcher-profile summary and is
#: rendered by a different section.
_PUBLICATION_CODES = ('S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8', 'S9')

#: Stage-4 S1-S9 fields the bibliography does not read, measured against
#: `stage4/schemas.py` and checked in so the set cannot grow silently -- a
#: renderer that is a fixed enumeration of key names loses any field it does
#: not name, with no warning (`_recover_unrendered_records` checks whole
#: lines and cannot see a missing field).
#:
#: `chapter_title` left this list in round 5 (#728): stage 4's own S4 schema
#: writes the chapter's title there and never writes `title`, so 53 farm book
#: chapters rendered the book and never the chapter. `location` left it in
#: #1810: it places a group-filled year in a meeting citation. `conference_name`
#: left it in #1570: an S8 entry with no stage-5d citation renders its meeting
#: and place. `abstract_number` left it in #1570 too: the same fallback
#: prints it when the entry's line writes it. `narrative` and the rest are
#: genuinely not part of a Vancouver citation.
_SCHEMA_KEYS_NOT_RENDERED = frozenset({
    'edition', 'isbn',
    'media_type', 'narrative', 'publication_venue',
    'report_number', 'status', 'target_journal', 'url', 'venue',
})


def _stage4_publication_schema_keys() -> frozenset[str]:
    """Every field stage 4 may write on an S1-S9 entry.

    Imported from the test rather than from `publication.py` on purpose:
    `src/unified_pipeline/stage6/` imports no `stage4` module anywhere today,
    and adding that edge in source would couple the renderer to the
    extractor's schema at import time for no runtime benefit. Keeping
    `PublicationFields` hand-written and checking it from here gets the drift
    caught without the coupling -- the same trade `stage4/coercion.py` makes
    for the taxonomy codes it names.
    """
    from unified_pipeline.stage4.schemas import FIELD_SCHEMAS

    return frozenset(
        key
        for code in _PUBLICATION_CODES
        for key in FIELD_SCHEMAS[code]['fields']
    )


def test_every_field_the_renderer_reads_is_a_field_stage_4_can_write():
    """A `PublicationFields` key that no S1-S9 schema declares is a key
    nothing will ever populate -- dead code in the renderer, or a typo."""
    declared = set(PublicationFields.__annotations__)
    # Written by stage 5d, not by stage 4's field schemas.
    stage_5d_written = {'formatted_citation', 'formatting_source'}

    assert (declared - stage_5d_written) <= _stage4_publication_schema_keys()


def test_schema_keys_the_bibliography_does_not_read_are_pinned():
    """The other direction, which is the one that loses content: a stage-4
    field the renderer does not name is dropped silently. Adding a field to
    an S1-S9 schema fails here until someone decides whether the bibliography
    should render it."""
    declared = set(PublicationFields.__annotations__)

    assert _stage4_publication_schema_keys() - declared == _SCHEMA_KEYS_NOT_RENDERED


def test_the_pubmed_enrichment_type_lists_exactly_the_keys_that_are_read():
    """`PubMedEnrichment` and the precedence table above are two statements
    of the same fact; pin them together."""
    assert set(PubMedEnrichment.__annotations__) == {
        key for key, _ in _PRECEDENCE_PAIRS
    } | {'pubmed_title', 'pubmed_pmid', 'pubmed_pmcid', 'pubmed_doi'}


# ---------------------------------------------------------------------------
# Unit E: the CV's title wins unless it is clearly broken and the line names
# the record (owner decision 2026-12-04). Names invented.
# ---------------------------------------------------------------------------

_PUBMED_TITLE = 'Widget flux in quenby cells: a cohort study.'


def _titled(title, text, **enrichment):
    return resolve_publication({
        'text': text,
        'extracted_fields': {'title': title},
        'enrichment_data': {'pubmed_title': _PUBMED_TITLE, **enrichment},
    })


@pytest.mark.parametrize('title,text,enrichment,expected', [
    # The CV's own wording, PMID in the line: the CV's.
    ('Quenby cell widget flux', 'Doe J. Quenby cell widget flux. J Ex. 2020. PMID: 123',
     {'pubmed_pmid': '123'}, 'Quenby cell widget flux'),
    # Untitled, PMID in the line: PubMed's.
    ('', 'Doe J. J Ex. 2020. PMID: 123', {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    # Untitled, PMCID or DOI (any case) in the line: PubMed's.
    ('', 'J Ex. 2020. PMCID: PMC777', {'pubmed_pmcid': 'PMC777'}, _PUBMED_TITLE),
    ('', 'J Ex. 2020. doi:10.1/AbC', {'pubmed_doi': '10.1/abc'}, _PUBMED_TITLE),
    # Untitled, no identifier in the line: nothing.
    ('', 'Doe J. J Ex. 2020.', {'pubmed_pmid': '123'}, ''),
    # The PMID only inside a longer number is not the PMID.
    ('', 'Doe J. J Ex. 2020;1234:5.', {'pubmed_pmid': '123'}, ''),
    ('', 'Doe J. J Ex. 2020;9:4123.', {'pubmed_pmid': '123'}, ''),
    ('', 'Doe J. J Ex. doi:10.123/x', {'pubmed_pmid': '123'}, ''),
    # A PMID glued to its label, or stored as a number, is the PMID.
    ('', 'Doe J. J Ex. 2020. PMID123', {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    ('', 'Doe J. J Ex. 2020 (?). PMID: 123', {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    ('', 'Doe J. J Ex. 2020. PMID: 123', {'pubmed_pmid': 123}, _PUBMED_TITLE),
    # A DOI: absent, in another case, or inside a longer one.
    ('', 'Doe J. J Ex. 2020.', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'J Ex. 2020. doi:10.1/abc.', {'pubmed_doi': '10.1/ABC'}, _PUBMED_TITLE),
    ('', 'J Ex. 2020. doi:10.1/abcd', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'J Ex. 2020. doi:10.1/abc.d', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'J Ex. 2020. doi:110.1/abc', {'pubmed_doi': '10.1/abc'}, ''),
    # A blank title is no title.
    ('   ', 'Doe J. J Ex. 2020. PMID: 123', {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    # A bracketed title the line itself carries is the CV's, not a placeholder.
    ('[Title not available]', 'Doe J. [Title not available]. J Ex. 2020. PMID: 123',
     {'pubmed_pmid': '123'}, '[Title not available]'),
    # A line that quotes another paper's longer title is no cut-down.
    ('Widget flux in quenby cells',
     'Doe J. Widget flux in quenby cells. Comment on: Widget flux in quenby cells: '
     'a cohort study. J Ex. 2020. PMID: 123', {'pubmed_pmid': '123'},
     'Widget flux in quenby cells'),
    ('', 'Doe J. J Ex. doi:10.1002/123.x', {'pubmed_pmid': '123'}, ''),
    ('', 'Doe J. J Ex. doi:10.1002/123', {'pubmed_pmid': '123'}, ''),
    ('', 'Doe J. J Ex. 2020;9:123.4', {'pubmed_pmid': '123'}, ''),
    ('', 'J Ex. 2020. PMCIDPMC777', {'pubmed_pmcid': 'PMC777'}, _PUBMED_TITLE),
    ('', 'J Ex. 2020. doi:5.10.1/abc', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'J Ex. 2020. doi:10.1/abc/def', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'J Ex. 2020. doi:10.1/abc-2', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'Lancet. 2020. doi:10.1016/S0140-6736(12)61345-6',
     {'pubmed_doi': '10.1016/S0140-6736(12)61345-6'}, _PUBMED_TITLE),
    # The CV's title also stands alone in the line: no cut-down.
    ('Quenby cell', 'Quenby cell. Widget flux in quenby cells: a cohort study. PMID 123',
     {'pubmed_pmid': '123'}, 'Quenby cell'),
    # The "?" the line ends the title with, which stage 4 dropped, is kept,
    # through curly quotes and a line break earlier in the title.
    ('Is widget flux real', 'Doe J. Is widget flux real? J Ex. 2020.', {}, 'Is widget flux real?'),
    ('Widget flux: is the \u201cflux\u201d really real.',
     'Doe J. Wid-\nget flux: is the "flux" really real? J Ex.', {},
     'Widget flux: is the \u201cflux\u201d really real?'),
    ('Is widget flux real', 'Doe J. Is widget flux real. J Ex. 2020.', {}, 'Is widget flux real'),
    ('Widget flux: is the "flux" really real', 'Doe J. Widget flux: is the \u201cflux\u201d really real? J Ex.',
     {}, 'Widget flux: is the "flux" really real?'),
    ('Widget flux is real', 'Doe J. Widget flux is real! J Ex.', {}, 'Widget flux is real!'),
    ('Is widget flux real', 'Doe J. Is widget flux real ? J Ex.', {}, 'Is widget flux real?'),
    ('Is Widget Flux Real', 'Doe J. is widget flux real? J Ex.', {}, 'Is Widget Flux Real?'),
    # Only the title's last words running into a mark count, not its last word alone.
    ('Is widget flux real', 'Doe J. Is widget flux real. Is it real? J Ex.', {}, 'Is widget flux real'),
    # An identifier in another case is the identifier.
    ('', 'J Ex. 2020. pmcid: pmc777', {'pubmed_pmcid': 'PMC777'}, _PUBMED_TITLE),
    # Stage 4 cut the subtitle the line carries: PubMed's.
    ('Widget flux in quenby cells',
     'Doe J. Widget flux in quenby cells: a cohort study. J Ex. 2020. PMID: 123',
     {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    # The same cut, no identifier in the line: the CV's.
    ('Widget flux in quenby cells',
     'Doe J. Widget flux in quenby cells: a cohort study. J Ex. 2020.',
     {'pubmed_pmid': '123'}, 'Widget flux in quenby cells'),
    # The line does not carry PubMed's longer title: the CV's.
    ('Widget flux in quenby cells', 'Doe J. Widget flux in quenby cells. J Ex. 2020. PMID: 123',
     {'pubmed_pmid': '123'}, 'Widget flux in quenby cells'),
    # The line holds PubMed's last word only inside a longer one: no cut-down.
    ('Widget flux in quenby cells',
     'Doe J. Widget flux in quenby cells: a cohort studying. J Ex. 2020. PMID: 123',
     {'pubmed_pmid': '123'}, 'Widget flux in quenby cells'),
    # A part-word match ("quenby cell" in "quenby cells") is no cut-down.
    ('Widget flux in quenby cell',
     'Doe J. Widget flux in quenby cells: a cohort study. J Ex. 2020. PMID: 123',
     {'pubmed_pmid': '123'}, 'Widget flux in quenby cell'),
    # A placeholder stage 4 wrote is no title: PubMed's with an identifier,
    # none without.
    ('[Title not available]', 'Doe J. J Ex. 2020. PMID: 123', {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    ('[Title not available]', 'Doe J. J Ex. 2020.', {'pubmed_pmid': '123'}, ''),
    # Same words, PubMed's casing: the CV's.
    ('WIDGET FLUX IN QUENBY CELLS: A COHORT STUDY',
     'Doe J. WIDGET FLUX IN QUENBY CELLS: A COHORT STUDY. PMID: 123',
     {'pubmed_pmid': '123'}, 'WIDGET FLUX IN QUENBY CELLS: A COHORT STUDY'),
    # The cut-down rule with PubMed's title at the very start of the line.
    ('Widget flux in quenby cells', 'Widget flux in quenby cells: a cohort study. PMID: 123',
     {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    # A title with no word in it is none.
    ('.', 'Doe J. J Ex. 2020. PMID: 123', {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    # A PMID anywhere inside a DOI is not the PMID.
    ('', 'Doe J. J Ex. doi:10.5555/abc-123', {'pubmed_pmid': '123'}, ''),
    ('', 'Doe J. J Ex. doi:10.5555/abc(123)', {'pubmed_pmid': '123'}, ''),
    ('', 'Doe J. J Ex. doi:10.5555/x:123', {'pubmed_pmid': '123'}, ''),
    ('', 'Doe J. J Ex. doi:10.5555/x (PMID 123)', {'pubmed_pmid': '123'}, _PUBMED_TITLE),
    # A longer DOI that starts with the record's is not it; closing
    # punctuation after it is.
    ('', 'J Ex. 2020. doi:10.1/abc(2)', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'J Ex. 2020. doi:10.1/abc:2', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'J Ex. 2020. doi:10.1/abc;2-3', {'pubmed_doi': '10.1/abc'}, ''),
    ('', 'J Ex. 2020 (doi:10.1/abc).', {'pubmed_doi': '10.1/abc'}, _PUBMED_TITLE),
    ('', 'J Ex. 2020. doi:10.1/abc; PMID 9', {'pubmed_doi': '10.1/abc'}, _PUBMED_TITLE),
    ('', 'J Ex. 2020. doi: 10.1/abc: Epub', {'pubmed_doi': '10.1/abc'}, _PUBMED_TITLE),
    # Title words the line also quotes elsewhere: no mark is added.
    ('Should we screen', 'Doe J. Should we screen. Reply to: Should we screen? J Ex.', {},
     'Should we screen'),
    ('Sepsis', 'Doe J. Sepsis. Invited talk: Sepsis! J Ex.', {}, 'Sepsis'),
    # The tail must start at a word: "Always to screen" is not "Ways to screen".
    ('Ways to screen', 'Doe J. Ways to screen. Always to screen? J Ex.', {}, 'Ways to screen'),
    # The tail runs through a line break; a break above it does not matter.
    ('Long outcomes after total hip replacement surgery',
     'Doe J. Long outcomes af-\nter total hip\nreplacement surgery? J Ex.', {},
     'Long outcomes after total hip replacement surgery?'),
])
def test_the_cv_title_wins_unless_clearly_broken(title, text, enrichment, expected):
    resolved = _titled(title, text, **enrichment)

    assert resolved.title == expected
    assert resolved.identity_title == _PUBMED_TITLE


def test_the_mark_tail_is_four_words():
    """Tuned on the farm: fewer words find the title's tail in other text,
    more reach back across a PDF break."""
    assert publication._MARK_TAIL_WORDS == 4


_GROUP_TITLE = 'Widget flux in quenby cells. The Quenby Widget Study Group.'


@pytest.mark.parametrize('title,text,enrichment,expected', [
    # The line names the group PubMed's title ends with: the credit stays.
    ('Widget flux in quenby cells', 'Doe J, and the Quenby Widget Study Group. '
     'Widget flux in quenby cells. J Ex. 2020.', {}, 'Widget flux in quenby cells. '
     'The Quenby Widget Study Group.'),
    # ...also beside an identifier, and after the line's own "?".
    ('Is widget flux real', 'Doe J, for the quenby widget study group: Is widget flux real? '
     'J Ex. PMID 123', {'pubmed_pmid': '123'},
     'Is widget flux real? The Quenby Widget Study Group.'),
    # The line never names the group: it is not the CV's.
    ('Widget flux in quenby cells', 'Doe J. Widget flux in quenby cells. J Ex. 2020.', {},
     'Widget flux in quenby cells'),
    # The CV's title already carries it: not twice.
    ('Widget flux in quenby cells. The Quenby Widget Study Group',
     'Doe J. Widget flux in quenby cells. The Quenby Widget Study Group. J Ex.', {},
     'Widget flux in quenby cells. The Quenby Widget Study Group'),
])
def test_the_group_credit_pubmed_title_carries_stays_when_the_line_names_it(
        title, text, enrichment, expected):
    resolved = resolve_publication({'text': text, 'extracted_fields': {'title': title},
                                    'enrichment_data': {'pubmed_title': _GROUP_TITLE,
                                                        **enrichment}})
    assert resolved.title == expected


@pytest.mark.parametrize('pubmed_title,expected', [
    # After a title ending in "?".
    ('Is widget flux real? The Quenby Widget Study Group.',
     'Is widget flux real? The Quenby Widget Study Group.'),
    # Only the last of three sentences.
    ('Widget flux. Results of a trial. The Quenby Widget Study Group.',
     'Is widget flux real? The Quenby Widget Study Group.'),
    # A group named with initials is not cut at an initial's period.
    ('Widget flux. Q.W. Study Group.', 'Is widget flux real?'),
])
def test_the_group_sentence_is_the_title_s_last(pubmed_title, expected):
    resolved = resolve_publication({
        'text': ('Doe J, and the Quenby Widget Study Group, Q.W. Study Group. '
                 'Is widget flux real? J Ex.'),
        'extracted_fields': {'title': 'Is widget flux real'},
        'enrichment_data': {'pubmed_title': pubmed_title}})
    assert resolved.title == expected


def test_a_last_sentence_that_names_no_group_is_not_appended():
    resolved = resolve_publication({
        'text': 'Doe J. Widget flux. A cohort study. J Ex.',
        'extracted_fields': {'title': 'Widget flux'},
        'enrichment_data': {'pubmed_title': 'Widget flux. A cohort study.'}})
    assert resolved.title == 'Widget flux'


def test_a_placeholder_title_with_no_pubmed_record_renders_as_before():
    """Unit E reads a placeholder as no title only where PubMed's title used
    to hide it; an entry with no record is untouched."""
    resolved = resolve_publication({'text': 'Doe J. J Ex. 2020.',
                                    'extracted_fields': {'title': '[Title not available]'}})

    assert resolved.title == '[Title not available]'


def test_a_placeholder_title_gives_way_to_the_chapter_title():
    resolved = resolve_publication({
        'text': 'Doe J. In: Widget Methods. Ex Press; 2020.',
        'extracted_fields': {'title': '[Title not available]', 'chapter_title': 'Widget flux'},
        'enrichment_data': {'pubmed_title': _PUBMED_TITLE},
    })

    assert resolved.title == 'Widget flux'


@pytest.mark.parametrize('title', ['   ', 'Widget flux'])
def test_an_unenriched_entry_renders_its_title_as_before(title):
    """No PubMed record: stage 4's title, even blank, as on dev; no "?" added."""
    resolved = resolve_publication({'text': f'Doe J. {title}? J Ex.',
                                    'extracted_fields': {'title': title, 'chapter_title': 'C'}})

    assert (resolved.title, resolved.identity_title) == (title, title)


def test_an_unenriched_chapter_is_identified_by_its_chapter_title():
    resolved = resolve_publication({'extracted_fields': {'chapter_title': 'Widget flux'}})

    assert (resolved.title, resolved.identity_title) == ('Widget flux', 'Widget flux')
