"""Regression tests for `unified_pipeline/stage4/coercion.py` (#498 review sweep).

Covers the review comments on the moved-verbatim coercion module, each pinned
to a specific bug fix:

  - #3819054910: FTE regex only captured the digits after the decimal point
    and used them directly as the percent, so ".8 FTE" became "8%" instead of
    "80%" (it only read correctly by coincidence for exactly-two-digit
    fractions like ".08"). Fixed by parsing the whole decimal value and
    multiplying by 100.
  - #3819066916: `coerce_field_value_types` silently returned a non-dict
    input unchanged, violating its declared `Dict[str, Any]` return type.
    Fixed by raising `TypeError`. Also pins the pre-existing (intentional,
    unchanged) empty-list -> "" coercion.
  - #3819068608: `normalize_dates` unconditionally overwrote an
    already-populated canonical start_date/end_date with a value derived
    from a generic "date"/"year"/... field. Fixed with fill-only-if-empty
    precedence.
  - #3819073817: the "LastName, FirstName" surname-parsing regex inside
    `normalize_authors_vancouver` was ASCII-only, so legitimate Unicode
    surnames were mis-parsed. Note: most single-author "Last, First" input
    never reaches that regex at all -- the earlier multi-author splitter
    (`,\\s*(?=[A-Z])`) already breaks on any comma followed by an ASCII
    capital letter, splitting "Smith, John" into two tokens before the
    surname regex ever sees a comma. That splitter's `[A-Z]` is *also*
    ASCII-only, so it does NOT break on a comma followed by an accented
    capital (e.g. "Émile") -- that is the real, reachable path that
    exercises the surname regex, and the one used below.
  - #3819086998: negative-path coverage proving malformed identifiers/dates/
    FTE/author strings are left alone rather than silently misnormalized.
  - #556 review round 4: `ExtractedFields` / `ReformattedField` /
    `ReformattedFields` replaced `dict[str, Any]` across the regex
    post-processing pass. `ExtractedFields`' key set is hand-kept (this
    module may not import stage4.schemas), so it needs the same drift
    guard `DATE_RANGE_TAXONOMY_CODES` has -- see the last two tests.
  - Two-digit-year century: the LLM read "10/08" as 1908. The repair moves a
    19xx year the text holds only as a two-digit token to the century the
    shared pivot (core/two_digit_year.py) gives it -- see the last section.
  - Class 2 of the 2026-10-02 s7ab autopsy: a "1999-02" source range stored
    whole as a year-month date, and an "01/09" MM/YY date read as 2001-09.
    See the two sections after the century repair.
  - #1205 slice (a), EBYSBC class E12: a grant's own goal statement reached
    `notes` for some grants and not for identical siblings.
  - #1704: a month the source never gives ("(2022)" stored as 01/22), and a
    title's first word left on the end of the organization. #1703: a title
    in a parenthetical with its own years given the outer span. See the
    section after the title-word one.
  - #1414: several journals from separate tab cells joined into one
    `journal_name`, or a role/section column folded into it. See the last
    section.

Self-contained: no LLM calls, no I/O, no PII.
"""
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage4.coercion import (  # noqa: E402
    DATE_FIELD_NAMES,
    LISTED_SPAN_CODES,
    LISTED_SPANS_KEY,
    ExtractedFields,
    ReformattedField,
    ReformattedFields,
    apply_regex_post_processing,
    coerce_field_value_types,
    derive_listed_spans,
    derive_record_listed_spans,
    normalize_authors_vancouver,
    normalize_dates,
    split_joined_journals,
    split_parenthetical_title_span,
)

# --- #3819054910: FTE decimal -> percent conversion ------------------------

@pytest.mark.parametrize(
    "text,expected_percent",
    [
        ("Effort: .08 FTE on this award", "8%"),
        ("Effort: .5 FTE on this award", "50%"),
        ("Effort: .8 FTE on this award", "80%"),
        ("Effort: 1.0 FTE on this award", "100%"),
        ("Effort: 0.1 FTE on this award", "10%"),  # schemas.py's own documented example
    ],
)
def test_fte_decimal_converts_to_correct_percent(text, expected_percent):
    updated, reformatted = apply_regex_post_processing(text, {}, "M2A")
    assert updated["percent_effort"] == expected_percent
    assert reformatted["percent_effort"]["reformatted"] == expected_percent


def test_fte_percent_and_word_forms_still_work():
    # Non-decimal forms were never buggy -- pin them so the split/fix didn't
    # regress the sibling patterns.
    assert apply_regex_post_processing("8% effort on this grant", {}, "M2A")[0]["percent_effort"] == "8%"
    assert apply_regex_post_processing("8 percent effort", {}, "M2A")[0]["percent_effort"] == "8%"


def test_fte_not_applied_outside_grant_taxonomy():
    # Gate is taxonomy_code.startswith('M2') -- an S1 entry with FTE-looking
    # text must not get percent_effort populated.
    updated, _ = apply_regex_post_processing(".8 FTE", {}, "S1")
    assert "percent_effort" not in updated


@pytest.mark.parametrize(
    "text,expected_original",
    [
        ("Award effort: .8 FTE annually", ".8 FTE"),        # decimal-FTE path
        ("Award effort: 25 % effort annually", "25 % effort"),  # percent path
    ],
)
def test_percent_effort_record_reports_the_matched_text(text, expected_original):
    # The reformatted record's `original` is the literal substring the winning
    # pattern matched -- the one value `_find_percent_effort` now returns
    # alongside the percent, and previously read off a match object the caller
    # held itself. Both of the helper's matching return paths are pinned;
    # nothing asserted this field on either shape before.
    _, reformatted = apply_regex_post_processing(text, {}, "M2")
    assert reformatted["percent_effort"]["original"] == expected_original


# --- #3819066916: coerce_field_value_types contract -------------------------

def test_non_dict_input_raises_type_error():
    with pytest.raises(TypeError):
        coerce_field_value_types(None)
    with pytest.raises(TypeError):
        coerce_field_value_types(["not", "a", "dict"])
    with pytest.raises(TypeError):
        coerce_field_value_types("not a dict")


def test_empty_list_coerces_to_empty_string():
    # Pins the existing, intentional behavior: an empty list is a scalar-list
    # (vacuously "all scalars") so it joins to "" like any other scalar list,
    # rather than being left as []. Any future change here is a deliberate,
    # test-visible decision, not an accident.
    assert coerce_field_value_types({"specialty": []})["specialty"] == ""


# --- #3819068608: canonical date fields take precedence --------------------

def test_existing_start_date_not_overwritten_by_raw_date_field():
    out = normalize_dates({"date": "2015-2016", "start_date": "2016"})
    assert out["start_date"] == "2016"  # unchanged, not clobbered with "2015"
    assert out["end_date"] == "2016"    # end_date was empty, so it does get filled
    assert "date" not in out            # raw field is still consumed/removed


def test_existing_end_date_not_overwritten_by_raw_date_field():
    out = normalize_dates({"date": "2009-present", "start_date": "2010", "end_date": "already set"})
    assert out["start_date"] == "2010"
    assert out["end_date"] == "already set"


def test_raw_date_field_fills_in_when_no_canonical_fields_set():
    # No precedence conflict -- both canonical fields are populated as before.
    out = normalize_dates({"date": "2015-2016"})
    assert out["start_date"] == "2015"
    assert out["end_date"] == "2016"


# --- #3819073817: Unicode-aware surname parsing -----------------------------

def test_accented_surname_parsed_correctly():
    # The multi-author splitter's own `[A-Z]` lookahead is ASCII-only, so it
    # does not split on a comma followed by an accented capital -- this is
    # what actually exercises the surname regex being fixed here. Before the
    # fix the ASCII-only surname regex failed to match "García" at all and
    # fell through to the (wrong) "FirstName LastName" branch, silently
    # swapping the names to "Émile G".
    assert normalize_authors_vancouver("García, Émile") == "García É"


def test_compound_surname_with_unicode_first_name_parsed_correctly():
    # Same mechanism as above, with a compound (multi-word) surname. Before
    # the fix this mis-split into "Émile DLC".
    assert normalize_authors_vancouver("de la Cruz, Émile") == "de la Cruz É"


def test_apostrophe_and_hyphen_surnames_still_work():
    # Regression guard: hyphen/apostrophe support (already present in the old
    # ASCII class) must survive the broadened Unicode class.
    assert normalize_authors_vancouver("O'Brien, amy") == "O'Brien A"
    assert normalize_authors_vancouver("Smith-Jones, amy") == "Smith-Jones A"


# --- #1660: mixed-case digraph initials ("Th") are not a surname ----------

def test_mixed_case_digraph_initials_stay_after_surname():
    # Before the fix "FJTh" failed the all-caps initials check and the
    # "FirstName LastName" branch reordered "Doe FJTh" into "FJTh D".
    assert (
        normalize_authors_vancouver("Berger HJ, Doe FJTh, Surkin L")
        == "Berger HJ, Doe FJTh, Surkin L"
    )


def test_ch_and_sh_digraph_initials_stay_after_surname():
    assert normalize_authors_vancouver("Doe ChA") == "Doe ChA"
    assert normalize_authors_vancouver("Doe ASh") == "Doe ASh"


def test_plain_initials_and_real_surnames_unchanged_by_digraph_rule():
    # Regression guard: all-caps initials stay put, and a real lowercase
    # surname that merely starts with "Th"/"Ch"/"Sh" still reorders.
    assert normalize_authors_vancouver("Doe JA") == "Doe JA"
    assert normalize_authors_vancouver("Ann Chen") == "Chen A"
    assert normalize_authors_vancouver("Mary Shaw") == "Shaw M"
    assert normalize_authors_vancouver("Li Thu") == "Thu L"
    # Only T/C/S take a lowercase "h": any other "Xh" is not an initial.
    assert normalize_authors_vancouver("Ann JBh") == "JBh A"


# --- #1438: a generational suffix stays after its author ------------------

@pytest.mark.parametrize(
    "byline,expected",
    [
        # Before the fix the ordinal was read as a surname: "2nd DA".
        ("Doe AB, Roe C, Doe AB 2nd", "Doe AB, Roe C, Doe AB 2nd"),
        ("Roe C, Doe JD 4th", "Roe C, Doe JD 4th"),
        ("Doe AB Jr., Roe C", "Doe AB Jr, Roe C"),
        ("Ann B. Doe Jr.", "Doe AB Jr"),
        ("Ann B. Doe III", "Doe AB III"),
        ("AB Doe II", "Doe AB II"),
        ("Doe AB Sr.", "Doe AB Sr"),
        ("Ann B. Doe Sr., Roe C", "Doe AB Sr, Roe C"),
        ("G R Roe IV", "Roe GR IV"),
        # The comma before the suffix goes; "Doe JL," was read as a given-first name.
        ("Doe JL, 2nd, Roe C", "Doe JL 2nd, Roe C"),
        ("Ann B. Doe, 3rd, Roe C", "Doe AB 3rd, Roe C"),
    ],
)
def test_generational_suffix_stays_after_its_author(byline, expected):
    assert normalize_authors_vancouver(byline) == expected


@pytest.mark.parametrize(
    "byline",
    [
        "Doe IV",               # surname with the initials I.V.
        "El Doe II, Roe C",     # compound surname with the initials I.I.
        "Ann Doe II",           # no initials before it: not read as a suffix
        "Ann Doe III",
        "Doe AB, Jr",           # a suffix split off on its own has no name to follow
        "Doe AB, Roe C",
    ],
)
def test_roman_numeral_after_a_name_without_initials_is_left_alone(byline):
    assert normalize_authors_vancouver(byline) == byline


# --- #1705: collective and parenthesised authors pass through verbatim ----

@pytest.mark.parametrize("byline", [
    # Four of the replays in #1705; the trailing comment is the output before the fix.
    "Working Group on Functional Outcome Measures for Clinical Trials",  # was "Trials WGOFOMFC"
    "Doe AB, Example Study Group",                                       # was "Doe AB, Group ES"
    "Doe AB, Writing Committee",                                         # was "Doe AB, Committee W"
    "Doe TS, Roe SL, Example Consortium",                                # was "..., Consortium E"
    "Doe AB, Example Investigators",
    "Doe AB, Example Network",
    "Doe AB, Example Collaborative",
    "Doe AB, Example Society",
    "Doe AB, Example Trial",
    "Doe AB, Example Task Force",
    # One case per remaining alternative, and lowercase forms the corpus uses.
    "Doe AB, Example Study",
    "Doe AB, Example Groups",
    "Doe AB, Example Consortia",
    "Doe AB, Example Trialists",
    "Doe AB, Example Collaboration",
    "Doe AB, EXAMPLE study group",
    "Doe AB, EXAMPLE consortium",
])
def test_collective_author_kept_verbatim(byline):
    assert normalize_authors_vancouver(byline) == byline


def test_parenthetical_credit_stays_attached_to_its_group():
    # The split used to cut at the "(" and the ")", giving "Doe AB, Roe) E2SG(".
    assert (
        normalize_authors_vancouver("Doe AB; Example 2D Study Group (C. Roe)")
        == "Doe AB, Example 2D Study Group (C. Roe)"
    )


def test_split_and_and_rewrite_never_reach_inside_parentheses():
    # A comma or "and" inside the parenthetical is part of the credit, not a
    # byline separator.
    assert (
        normalize_authors_vancouver("Doe AB, Example Group (Roe C, Poe D and Moe E)")
        == "Doe AB, Example Group (Roe C, Poe D and Moe E)"
    )


def test_parenthesised_person_token_kept_verbatim():
    # A role or affiliation in parentheses was reordered into "(Japan) CR".
    assert (
        normalize_authors_vancouver("Doe AB, C. Roe (Japan)")
        == "Doe AB, C. Roe (Japan)"
    )


def test_unbalanced_parenthesis_token_kept_verbatim():
    # Only balanced parentheticals are masked; a stray bracket left by a
    # truncated byline still marks the token as not a plain person name.
    assert normalize_authors_vancouver("Doe AB, Ann Roe (co-first") == "Doe AB, Ann Roe (co-first"
    assert normalize_authors_vancouver("Doe AB, co-first) Ann Roe") == "Doe AB, co-first) Ann Roe"


def test_collective_author_whitespace_normalised():
    assert (
        normalize_authors_vancouver("Doe AB,  Example   Study\nGroup")
        == "Doe AB, Example Study Group"
    )


def test_person_names_around_a_collective_still_normalise():
    assert (
        normalize_authors_vancouver("Doe AB, John Roe, Example Study Group")
        == "Doe AB, Roe J, Example Study Group"
    )


def test_group_word_inside_a_surname_is_not_a_collective():
    # The rule matches whole words: "Postrial" ends in "trial" but is a surname.
    assert normalize_authors_vancouver("Doe AB, John Postrial") == "Doe AB, Postrial J"


def test_person_only_bylines_unchanged_by_collective_rule():
    # Regression guard: no group word, no parenthesis -> the old path.
    assert normalize_authors_vancouver("Doe AB, Roe CD, et al.") == "Doe AB, Roe CD, et al."
    assert normalize_authors_vancouver("John A. Smith and Mary Jones") == "Smith JA, Jones M"
    # A word that merely contains a group word is not one ("Groupe", "Studyman").
    assert normalize_authors_vancouver("Ann Groupe") == "Groupe A"


# --- #3819086998: negative-path coverage ------------------------------------

def test_malformed_pmid_not_extracted():
    # Pattern requires 7-8 digits; 3 digits must not be picked up as a PMID.
    updated, reformatted = apply_regex_post_processing("See PMID: 123 for details", {}, "S1")
    assert "pmid" not in updated
    assert "pmid" not in reformatted


def test_invalid_doi_like_string_not_extracted():
    # Pattern requires >=4 digits after "10."; "10.1/..." must not match.
    updated, reformatted = apply_regex_post_processing("doi: 10.1/x incomplete", {}, "S1")
    assert "doi" not in updated
    assert "doi" not in reformatted


def test_invalid_orcid_not_extracted():
    # Pattern requires the full NNNN-NNNN-NNNN-NNN[X] shape; a truncated
    # ORCID-looking string must not match.
    updated, reformatted = apply_regex_post_processing("ORCID: 0000-0001-123", {}, "A")
    assert "orcid" not in updated
    assert "orcid" not in reformatted


def test_malformed_date_range_left_untouched():
    # No recognized pattern -- the raw field must survive unchanged rather
    # than being partially/incorrectly split.
    out = normalize_dates({"date": "circa 1990s"})
    assert out == {"date": "circa 1990s"}
    assert "start_date" not in out
    assert "end_date" not in out


def test_unparseable_fte_not_extracted():
    # "FTE" present but with no adjacent number at all -- must not produce a
    # bogus percent_effort.
    updated, reformatted = apply_regex_post_processing("full FTE commitment to this grant", {}, "M2A")
    assert "percent_effort" not in updated
    assert "percent_effort" not in reformatted


def test_unsupported_author_format_passes_through_unchanged():
    # A single bare token ("Anonymous", a corporate byline, etc.) has no
    # comma and no multi-word structure to parse -- it must pass through
    # rather than raising or being corrupted.
    assert normalize_authors_vancouver("Anonymous") == "Anonymous"


# --- #556 round 4: drift guards for the hand-kept typed records ------------

def test_extracted_fields_typeddict_matches_active_schemas():
    # ExtractedFields' key set is the union of every field name the active
    # schemas declare, hand-kept because coercion.py may not import
    # stage4.schemas (module boundary, stage4/__init__.py) -- and because a
    # TypedDict's keys must be literals, so no module arrangement could
    # derive them at runtime either. Nothing else notices when a schema
    # gains, loses or renames a field, which would silently leave a
    # post-processor writing into a key the schema no longer declares. This
    # test may import both modules even though coercion.py itself cannot,
    # exactly as test_date_range_taxonomy_codes_matches_schema_derived_codes
    # does for DATE_RANGE_TAXONOMY_CODES.
    from unified_pipeline.stage4 import schemas

    active = schemas.get_active_schemas()
    schema_derived = {
        field
        for schema in active.values()
        for field in schema.get("fields", [])
    }

    assert set(ExtractedFields.__annotations__) == schema_derived


def test_reformatted_fields_keys_are_all_declared_extracted_fields():
    # Every key ReformattedFields reports on is a field some schema declares,
    # so a schema-side rename that the test above catches also tells you which
    # post-processor's key went stale. Kept separate from that assertion so a
    # failure names which of the two invariants broke. The one exception is
    # the further-span key `derive_listed_spans` writes (#1245), which no
    # schema declares and stage 6's date cells read.
    assert set(ReformattedFields.__annotations__) - {LISTED_SPANS_KEY} <= set(
        ExtractedFields.__annotations__)
    assert LISTED_SPANS_KEY in ReformattedFields.__annotations__
    assert LISTED_SPANS_KEY not in ExtractedFields.__annotations__


def test_reformatted_field_record_shape_is_pinned():
    # The three-key shape is written identically at every site in coercion.py;
    # a fourth key added at one site only would be a silent partial record.
    assert set(ReformattedField.__annotations__) == {"original", "reformatted", "reason"}
    assert ReformattedField.__total__ is True
    assert ReformattedFields.__total__ is False
    assert ExtractedFields.__total__ is False


def test_percent_effort_search_order_is_decimal_fte_before_percent_patterns():
    # `_find_percent_effort`'s docstring states the order as a contract
    # ("the decimal-FTE pattern first, then each of _FTE_PERCENT_PATTERNS;
    # first match wins"), but until this test nothing pinned it: swapping the
    # two search blocks passed the whole suite. Both forms appear in this one
    # text, so only the order decides the answer.
    updated, _ = apply_regex_post_processing(
        "0.8 fte and 50% effort", {}, "M2A"
    )

    assert updated["percent_effort"] == "80%"


def test_percent_effort_already_extracted_is_not_overwritten():
    # `_normalize_grant_effort` promises to fill in only what "the LLM didn't
    # already fill in", and 30 corpus entries reach it with a truthy value --
    # but deleting the early return passed the whole suite. The regex would
    # find "50%" here; the LLM's own "25%" must survive, with no reformatted
    # record claiming a repair that did not happen.
    updated, reformatted = apply_regex_post_processing(
        "50% effort on this grant", {"percent_effort": "25%"}, "M2A"
    )

    assert updated["percent_effort"] == "25%"
    assert "percent_effort" not in reformatted


# --- #1659: effort in calendar/person months is kept as written -----------

@pytest.mark.parametrize(
    "text,llm_effort,expected",
    [
        # The four shapes the issue names (synthetic text): the LLM read the
        # month figure as a percent ("0.24" -> "24%"), or left the field blank.
        ("R01 Example Agency 2020-2025 Site & Project PI 0.24 Cal Months", "24%", "0.24 Cal Months"),
        ("R21 Example Agency 2021-2023 Site & Project PI 0.12 Cal Months", "12%", "0.12 Cal Months"),
        ("U01 Example Agency 2019-2024 Site PI 0.2 Cal Months", "", "0.2 Cal Months"),
        ("K24 Example Agency 2018-2023 Co-I 0.10 Cal Months", None, "0.10 Cal Months"),
        # Other spellings of the same unit.
        ("Example Award 1.2 calendar months", "", "1.2 calendar months"),
        ("Example Award .24 calendar months - No Salary", "", ".24 calendar months"),
        ("Example Award 9/24/12-8/31/14  1.2 cal mon", "", "1.2 cal mon"),
        ("Example Award Co-investigator, 0.6 person months", "", "0.6 person months"),
        ("Example Award $100,000 PI, 1.8 CM", "", "1.8 CM"),
        # A whole number of months before "CM", up to 12.
        ("Example Award 2019-2021 Co-I 12 CM", "", "12 CM"),
        ("Example Award 2019-2021 Co-I 3 CM", "", "3 CM"),
        ("Example Award 3/05/2018 - 3/04/2019 1.08 calendar months", "108%", "1.08 calendar months"),
    ],
)
def test_effort_in_months_is_kept_as_written_not_converted(text, llm_effort, expected):
    fields = {} if llm_effort is None else {"percent_effort": llm_effort}
    updated, reformatted = apply_regex_post_processing(text, fields, "M2B")

    assert updated["percent_effort"] == expected
    assert reformatted["percent_effort"]["reformatted"] == expected
    assert reformatted["percent_effort"]["original"] == (llm_effort or expected)


@pytest.mark.parametrize(
    "text,llm_effort",
    [
        # The source states the percent itself next to the months.
        ("Effort: 1.20 Calendar Months (10% Effort)", "10%"),
        ("% Effort: 1.07 Cal Months (8.9% Acad Months)", "8.9%"),
        # The source states an FTE the LLM converted.
        ("Effort: 0.96 CM (.08 FTE)", "8%"),
        # Not a bare percent: an LLM months value is left alone.
        ("Effort: 1.2 calendar months", "0.60 calendar months"),
    ],
)
def test_effort_the_source_states_survives_a_months_figure(text, llm_effort):
    updated, reformatted = apply_regex_post_processing(
        text, {"percent_effort": llm_effort}, "M2A"
    )

    assert updated["percent_effort"] == llm_effort
    assert "percent_effort" not in reformatted


@pytest.mark.parametrize(
    "text",
    [
        "Green CM, Smith J. Example study. Example Agency grant",  # author initials
        "Example Award, 2 calendar years",                           # not months
        "Example Award 2019-2021 0.24 cm tumour margin",            # lower-case cm
        # Digits that are not a month figure before "CM": the tail of a grant
        # number, a year, a whole number over 12.
        "R01 CA123456 CM Jones, co-I",
        "Smith J, Green CM. 2019 CM study",
        "Example Award 2019-2021 Co-I 24 CM",
        "Example Award ID 1234.5 CM",                                 # decimal over 12
        "Example Award 2019-2021 3 CMV cohorts",                      # "CM" inside a word
    ],
)
def test_text_without_an_effort_in_months_fills_nothing(text):
    updated, reformatted = apply_regex_post_processing(text, {}, "M2B")

    assert "percent_effort" not in updated
    assert "percent_effort" not in reformatted


def test_effort_in_months_is_not_applied_outside_grant_taxonomy():
    updated, _ = apply_regex_post_processing("Example 0.24 Cal Months", {}, "S1")

    assert "percent_effort" not in updated


# --- Two-digit source year read into the wrong century ----------------------

_CENTURY_REASON = "Re-derived the century of a two-digit source year"


@pytest.mark.parametrize(
    "text,fields,expected",
    [
        # m/yy, the bare month-year shape
        ("Invited talk, Example Society 10/08", {"date": "1908-10"}, {"date": "2008-10"}),
        # m/d/yy
        ("Grand rounds, Example Hospital 3/22/05", {"date": "1905-03-22"}, {"date": "2005-03-22"}),
        # m/yy-yyyy: only the two-digit start is wrong; the 4-digit end is in the text
        (
            "Example Committee, member 4/07-2013",
            {"start_date": "1907", "end_date": "2013"},
            {"start_date": "2007", "end_date": "2013"},
        ),
        # m/d/yy-m/d/yy: both ends of the range move
        (
            "Example Award 8/1/08- 7/31/12",
            {"start_date": "1908-08-01", "end_date": "1912-07-31"},
            {"start_date": "2008-08-01", "end_date": "2012-07-31"},
        ),
        # apostrophe forms: straight, left and right curly quotes
        ("Example Prize '04", {"year": "1904"}, {"year": "2004"}),
        ("Example Prize \u201804", {"year": "1904"}, {"year": "2004"}),
        ("Example Prize \u201904", {"year": "1904"}, {"year": "2004"}),
        # an int year keeps its type
        ("Example Prize '04", {"year": 1904}, {"year": 2004}),
        # a 5-digit number in the text is not the 4-digit year written out
        ("Example grant 19031, awarded 5/03", {"date": "1903-05"}, {"date": "2003-05"}),
        # the text writes 20yy in full; the value has it as 19yy (#1248)
        (
            "Example Award, dates 7/1/10 - 6/30/2014",
            {"start_date": "2010-07-01", "end_date": "1914-06-30"},
            {"start_date": "2010-07-01", "end_date": "2014-06-30"},
        ),
        ("Example lecture, April 2006", {"date": "1906-04"}, {"date": "2006-04"}),
        # ... and a bare year, which has no month to re-derive it from
        ("Example committee, 2010 - 2014", {"end_date": "1914"}, {"end_date": "2014"}),
        # a patent's filing date, extracted for M2D since #1205 slice (b)
        ("Example patent, filed 3/09", {"filing_date": "1909-03"}, {"filing_date": "2009-03"}),
    ],
)
def test_two_digit_source_year_moves_to_the_pivot_century(text, fields, expected):
    updated, _ = apply_regex_post_processing(text, fields, "R")

    assert {key: updated[key] for key in expected} == expected


def test_two_digit_century_repair_records_what_it_changed():
    updated, reformatted = apply_regex_post_processing(
        "Invited talk, Example Society 10/08", {"date": "1908-10", "title": "Example"}, "R"
    )

    assert updated == {"date": "2008-10", "title": "Example"}
    assert reformatted == {
        "date": {"original": "1908-10", "reformatted": "2008-10", "reason": _CENTURY_REASON},
    }


@pytest.mark.parametrize(
    "text,fields",
    [
        # a 1960s two-digit date: the pivot reads "65" as 1965, so it stays
        ("Example Society member 6/65", {"date": "1965-06"}),
        # a 20yy year above the pivot is never pulled back to 19yy: a grant
        # ending "8/31/32" really does end in 2032
        ("Example grant 9/1/27-8/31/32", {"start_date": "2027-09-01", "end_date": "2032-08-31"}),
        # the 19xx year is written out in the text, so the text supports it
        ("Example Society, founded 1903; member 5/03", {"date": "1903"}),
        # ... even when the text also writes the 20yy year
        ("Example Society, founded 1903, renamed 2003", {"date": "1903"}),
        # 20yy inside a longer number is not the year written out
        ("Example Society, ref 120031", {"date": "1903"}),
        # no two-digit token at all
        ("Example Society, early member", {"date": "1903"}),
        # the two digits are part of a longer number, not a year token
        ("Example Society, ref 112/03", {"date": "1903"}),
        ("Example Society, ref 5/031", {"date": "1903"}),
        # a 5-digit number in a value is not a year
        ("Example Society 5/03", {"date": "19035"}),
        ("Example Society 5/03", {"date": "21903"}),
        # non-string, non-int values pass through
        ("Example Society 5/03", {"dates_attended": {"start": "1903"}}),
        ("Example Society 5/03", {"year": True}),
    ],
)
def test_two_digit_century_repair_leaves_supported_years_alone(text, fields):
    updated, reformatted = apply_regex_post_processing(text, dict(fields), "R")

    assert updated == fields
    assert reformatted == {}


def test_two_digit_century_repair_runs_before_the_date_range_repair():
    # The range repair restores a dropped end_date only when start_date agrees
    # with the text's closed range. Run after the century repair, it sees the
    # corrected 2003 and fills the end; run before, it sees 1903 and skips.
    updated, _ = apply_regex_post_processing(
        "Example Committee member 9/03, term 2003-2005",
        {"start_date": "1903", "end_date": None},
        "P",
    )

    assert (updated["start_date"], updated["end_date"]) == ("2003", "2005")


def test_date_field_names_match_declared_date_fields():
    # DATE_FIELD_NAMES is hand-kept (coercion.py may not import
    # stage4.schemas); ExtractedFields is itself pinned to the active schemas
    # above, so this pins the date subset to it.
    declared_date_fields = {
        name for name in ExtractedFields.__annotations__ if "date" in name or "year" in name
    }

    assert set(DATE_FIELD_NAMES) == declared_date_fields
    # The century and year-not-in-source repairs record each change under the
    # date field's own key, so every date field needs a ReformattedFields key.
    assert set(DATE_FIELD_NAMES) <= set(ReformattedFields.__annotations__)


# --- YYYY-YY source range stored whole in one field (class 2) ---------------

_SHORT_RANGE_REASON = "Read a YYYY-YY source range written into one date field"


@pytest.mark.parametrize(
    "text,fields,expected",
    [
        ("Example mentee, MS 1999-02", {"start_date": None, "end_date": "1999-02"},
         ("1999", "2002")),
        ("Example mentee, MS 1999-00", {"start_date": "", "end_date": "1999-00"},
         ("1999", "2000")),
        ("Example mentee, MS 2001\u201307", {"start_date": "2001-07", "end_date": None},
         ("2001", "2007")),
        ("Example mentee, MS 2016 - 19", {"end_date": "2016-19"}, ("2016", "2019")),
    ],
)
def test_short_source_range_splits_into_start_and_end(text, fields, expected):
    updated, reformatted = apply_regex_post_processing(text, dict(fields), "N3B")

    assert (updated["start_date"], updated["end_date"]) == expected
    assert reformatted["end_date"]["reason"] == _SHORT_RANGE_REASON


@pytest.mark.parametrize(
    "text,fields,code",
    [
        # the source has only the year; stage 4 added the month itself
        ("Example mentee, MPH 2002", {"end_date": "2002-12"}, "N3B"),
        # the other range field is already set
        ("Example mentee 1999-02", {"start_date": "1998", "end_date": "1999-02"}, "N3B"),
        # a full date in the source, not a range
        ("Example mentee 1999-02-15", {"end_date": "1999-02"}, "N3B"),
        ("Example mentee 1999-02/03", {"end_date": "1999-02"}, "N3B"),
        # read as a range it would end in 2103: a month after all
        ("Example meeting 2005-03", {"end_date": "2005-03"}, "N3B"),
        # a code whose schema has no date range
        ("Example award 1999-02", {"end_date": "1999-02"}, "H"),
    ],
)
def test_short_source_range_split_leaves_other_shapes_alone(text, fields, code):
    updated, reformatted = apply_regex_post_processing(text, dict(fields), code)

    assert {key: updated.get(key) for key in fields} == fields
    assert "start_date" not in reformatted and "end_date" not in reformatted


# --- MM/YY source date read as YY/MM (class 2) ------------------------------

_MONTH_SLASH_YEAR_REASON = "Re-read an MM/YY source date stage 4 read as YY/MM"


def test_month_slash_year_read_backwards_is_re_read():
    updated, reformatted = apply_regex_post_processing(
        "Example mentee, PhD 01/09- 08/14",
        {"start_date": "2001-09", "end_date": "2014-08"}, "N3B")

    assert (updated["start_date"], updated["end_date"]) == ("2009-01", "2014-08")
    assert reformatted == {"start_date": {
        "original": "2001-09", "reformatted": "2009-01", "reason": _MONTH_SLASH_YEAR_REASON}}


@pytest.mark.parametrize(
    "text,fields",
    [
        # read the right way round already
        ("Example mentee 09/16- 2021", {"start_date": "2016-09", "end_date": "2021"}),
        ("Example mentee 01/09- 08/14", {"start_date": "2009-01", "end_date": "2014-08"}),
        # the four-digit year is in the text, so it supports the reading
        ("Example mentee 01/09, joined 2001", {"start_date": "2001-09"}),
        # both orders in the text: ambiguous, left alone
        ("Example mentee 01/09 and 09/01", {"start_date": "2001-09"}),
        # the first number cannot be a month
        ("Example mentee 20/09", {"start_date": "2020-09"}),
        # no slash token for the value at all
        ("Example mentee, joined in December", {"start_date": "2005-12"}),
        # part of a longer date, not an MM/YY token
        ("Example mentee 3/01/09", {"start_date": "2001-09"}),
    ],
)
def test_month_slash_year_reading_left_alone_when_text_does_not_show_it(text, fields):
    updated, reformatted = apply_regex_post_processing(text, dict(fields), "N3B")

    assert {key: updated.get(key) for key in fields} == fields
    assert reformatted == {}


# --- Year the source text does not contain (class E26, #1248) --------------

_YEAR_NOT_IN_SOURCE_REASON = "Re-derived a year the source text does not contain"
_YEAR_NOT_IN_SOURCE_NULLED_REASON = (
    "Cleared a year the source text does not contain and gives no single year for")


@pytest.mark.parametrize(
    "text,fields,expected",
    [
        # m/d/yy: the month and day match, the year does not
        (
            "Example Foundation grant 03/01/17 - 02/28/24",
            {"start_date": "1997-03-01", "end_date": "2024-02-28"},
            {"start_date": "2017-03-01", "end_date": "2024-02-28"},
        ),
        # month name and 4-digit year: another entry's year in the value
        (
            "Example Professor (current) June 2011 -",
            {"start_date": "1968-06", "end_date": "current"},
            {"start_date": "2011-06", "end_date": "current"},
        ),
        # month name, day and year; abbreviated month with a period
        ("Example lecture, November 4, 2015", {"date": "1900-11-04"}, {"date": "2015-11-04"}),
        ("Example lecture, Dec. 2016", {"date": "1995-12"}, {"date": "2016-12"}),
        ("Example lecture, Sept 15 2004", {"date": "1990-09-15"}, {"date": "2004-09-15"}),
        # m/yyyy
        ("Example lecture 3/2011", {"date": "1987-03"}, {"date": "2011-03"}),
        # a source date without a day still gives the year of a dated value
        ("Example lecture, May 2014", {"date": "1990-05-02"}, {"date": "2014-05-02"}),
        # the text's two dates in that month give two years: cleared
        (
            "Example lecture, May 2014 and May 2015",
            {"date": "1990-05"},
            {"date": None},
        ),
        # a bare year below 1900 the text does not write (class E26, NDMRSO
        # VXSDRD): re-derived from the text's one year, or cleared
        ("7/18 Example keynote address", {"date": "1807"}, {"date": "2018"}),
        ("Example keynote, March 2013", {"date": "1303"}, {"date": "2013"}),
        ("Example keynote 8/2019", {"date": "1808"}, {"date": "2019"}),
        ("7/18 Example keynote", {"date": "1807 "}, {"date": "2018"}),
        ("Example keynote 7/18, March 2013", {"date": "1807"}, {"date": None}),
        # the floor is _MIN_PLAUSIBLE_YEAR itself: the year below it is repaired
        ("7/18 Example keynote", {"date": "1899"}, {"date": "2018"}),
        # a one-keystroke mistyped year vouches only for the year it reads as,
        # and only in a date shape (#1840): "3019" is 2019, not 2017, and the
        # "3019" of a grant number is no date at all
        (
            "Example grant (4/1/2016-3/31/2018 in NCE to 3/31/3019)",
            {"end_date": "2017-03-31"},
            {"end_date": None},
        ),
        (
            "Example grant 3/31/2018, award R01CA3019",
            {"end_date": "2019-03-31"},
            {"end_date": "2018-03-31"},
        ),
    ],
)
def test_year_not_in_source_is_re_derived_from_the_text(text, fields, expected):
    updated, _ = apply_regex_post_processing(text, dict(fields), "R")

    assert {key: updated[key] for key in expected} == expected


def test_year_not_in_source_repair_records_what_it_changed():
    _, reformatted = apply_regex_post_processing(
        "Example Foundation grant 03/01/17 - 02/28/24",
        {"start_date": "1997-03-01", "end_date": "2024-02-28"}, "M2A")

    assert reformatted == {"start_date": {
        "original": "1997-03-01", "reformatted": "2017-03-01",
        "reason": _YEAR_NOT_IN_SOURCE_REASON}}


def test_year_not_in_source_clearing_records_an_empty_string():
    _, reformatted = apply_regex_post_processing(
        "Example lecture, May 2014 and May 2015", {"date": "1990-05"}, "R")

    assert reformatted == {"date": {
        "original": "1990-05", "reformatted": "",
        "reason": _YEAR_NOT_IN_SOURCE_NULLED_REASON}}


@pytest.mark.parametrize(
    "text,fields",
    [
        # the year is written out in the text
        ("Example lecture, June 2011; founded 1968", {"start_date": "1968-06"}),
        # its two digits are in the text as a number of their own
        ("Example lecture 6/68, renewed June 2011", {"start_date": "1968-06"}),
        ("Example committee 1967-68, June 2011", {"start_date": "1968-06"}),
        # a bare year carries no month to re-derive it from
        ("Example lecture, June 2011", {"start_date": "1968"}),
        # the text gives no date in the value's month: the year may sit in a
        # neighbouring element, so it is left alone
        ("Example lecture, June 2011", {"date": "1968-08"}),
        ("Example lecture, Symposium for residents", {"date": "2008-08"}),
        # a word that starts like a month name is not one
        ("Example Institute of Marine 2016", {"date": "1995-03"}),
        ("Example Award, Junior 2015", {"date": "1995-06"}),
        # two-digit years written as such still vouch
        ("Example lecture '98, June 2011", {"start_date": "1998-06"}),
        ("Example committee 98-02, June 2011", {"start_date": "1998-06"}),
        ("Example committee 98-02, June 2011", {"start_date": "2002-06"}),
        ("Example committee 2010-12, June 2011", {"start_date": "2012-06"}),
        ("Example grant 9/1/25-8/31/33", {"end_date": "2033-08-31"}),
        ("Example meeting 5/12-14/87", {"start_date": "1987-05-12"}),
        # an "MM-YY" or "MM-DD-YY" token's year vouches, even beside a
        # named date in that month: from the token alone "07-12" may be a
        # day or a year (a year-grouped list is stage4/year_groups.py's)
        ("Example fellowship 07-98 to 06-01; renewed July 2001", {"start_date": "1998-07"}),
        ("Example grant 05-31-98, renewed May 2003", {"start_date": "1998-05-31"}),
        ("Example post 09-98 to 08-02, then Sept 2002", {"start_date": "1998-09"}),
        ("Example post 07-98 to 06-01, 07/01/01", {"start_date": "1998-07-01"}),
        ("Example post 07-12 to 06-15, renewed July 2015", {"start_date": "2012-07"}),
        ("04-17: Example lecture, April 2019", {"start_date": "2017-04"}),
        # an "MM-DD" token with no other date in that month: the year may
        # sit in a neighbouring element, so it is left alone
        ("03-22: Example lecture", {"date": "2022-03-22"}),
        ("11-15: Example lecture", {"start_date": "2015-11"}),
        # a dashed token inside a longer dashed run
        ("Example post 3-21-11-24", {"start_date": "2021-03"}),
        # a bare year: plausible (the floor itself included), written in the
        # text, not four digits, or with no source date
        ("7/18 Example keynote", {"date": "1900"}),
        ("7/18 Example keynote", {"date": "807"}),
        ("7/18 Example keynote", {"date": "18"}),
        ("Example fellowship 1971-1874, renewed 7/18", {"end_date": "1874"}),
        ("Example lecture 7/18", {"date": "n.d."}),
        ("Example lecture 7/18", {"date": "2017"}),
        ("Example keynote address", {"date": "1807"}),
        ("", {"date": "1807"}),
        # a date in another month is not this date
        ("Example grant 04/01/17", {"start_date": "1997-03-01"}),
        # a date on another day of that month is not this date
        ("Example grant 03/02/17", {"start_date": "1997-03-01"}),
        ("Example lecture, November 5, 2015", {"date": "1900-11-04"}),
        # a date inside a longer slash run, or after another digit, is not one
        ("Example ref 9/03/01/17", {"start_date": "1997-03-01"}),
        ("Example ref 112/1/17", {"start_date": "1997-12-01"}),
        # a matching date with a cut-off year: the value may be its reading
        ("Example grant 05/01/2021-05/01/202", {"end_date": "2026-05-01"}),
        # not a date value
        ("Example lecture, June 2011", {"date": "1968-06-01-02"}),
        ("Example lecture, June 2011", {"year": 1968}),
        ("Example lecture 7/18", {"year": 1807}),
        # no text to check against (an earlier record of a multi-record entry)
        ("", {"start_date": "1968-06"}),
        # the text mistypes the year by one keystroke in a date shape, read
        # as stage4/grounding.py reads it (#1840; 2068 591, SPIHVQ 678)
        ("Example grant (4/1/2016-3/31/2018 in NCE to 3/31/3019)", {"end_date": "2019-03-31"}),
        ("Example M, Example L. (2/1018). Example session.", {"year": "2018-02"}),
    ],
)
def test_year_not_in_source_repair_leaves_these_alone(text, fields):
    updated, reformatted = apply_regex_post_processing(text, dict(fields), "R")

    assert {key: updated.get(key) for key in fields} == fields
    assert reformatted == {}


# --- M-YY-MM-YY source range read as an M-D-YY date (class E26) -------------

_MONTH_YEAR_DASH_RANGE_REASON = "Re-read an M-YY-MM-YY source range stage 4 read as M-D-YY"


def test_month_year_dash_range_read_as_a_date_is_re_read():
    updated, reformatted = apply_regex_post_processing(
        "Example contract 3-21-11-24 $10,000",
        {"start_date": "2011-03-21", "end_date": "2024"}, "M2B")

    assert (updated["start_date"], updated["end_date"]) == ("2021-03", "2024-11")
    assert reformatted == {
        "start_date": {"original": "2011-03-21", "reformatted": "2021-03",
                       "reason": _MONTH_YEAR_DASH_RANGE_REASON},
        "end_date": {"original": "2024", "reformatted": "2024-11",
                     "reason": _MONTH_YEAR_DASH_RANGE_REASON},
    }


@pytest.mark.parametrize(
    "text,fields,code",
    [
        # the start was read right already
        ("Example contract 3-21-11-24", {"start_date": "2021-03", "end_date": "2024-11"}, "M2B"),
        # the start is neither the M-D-YY misreading nor the range's start
        ("Example contract 3-21-11-24", {"start_date": "2020-01", "end_date": "2024"}, "M2B"),
        # an M-D-YY date, three numbers: not the four-number range
        ("Example contract 3-21-11", {"start_date": "2011-03-21"}, "M2B"),
        # the misread start year is written out in the text
        ("Example contract 3-21-11-24, renewed 2011", {"start_date": "2011-03-21"}, "M2B"),
        # two such ranges: ambiguous
        ("Example 3-21-11-24 and 1-20-3-21", {"start_date": "2011-03-21"}, "M2B"),
        # the third number cannot be a month
        ("Example contract 3-21-14-24", {"start_date": "2014-03-21"}, "M2B"),
        # the range would run backwards
        ("Example contract 3-24-11-21", {"start_date": "2011-03-24"}, "M2B"),
        # part of a longer dash or slash run
        ("Example ref 7-3-21-11-24", {"start_date": "2011-03-21"}, "M2B"),
        # no start date stored at all
        ("Example contract 3-21-11-24", {"start_date": None, "end_date": "2024"}, "M2B"),
        # not a date-range code
        ("Example contract 3-21-11-24", {"date": "2011-03-21"}, "R"),
    ],
)
def test_month_year_dash_range_left_alone_when_text_does_not_show_it(text, fields, code):
    updated, reformatted = apply_regex_post_processing(text, dict(fields), code)

    assert {key: updated.get(key) for key in fields} == fields
    assert reformatted == {}


def test_month_year_dash_range_records_only_the_fields_it_changed():
    _, reformatted = apply_regex_post_processing(
        "Example contract 3-21-11-24",
        {"start_date": "2011-03-21", "end_date": "2024-11"}, "M2B")

    assert reformatted == {"start_date": {
        "original": "2011-03-21", "reformatted": "2021-03",
        "reason": _MONTH_YEAR_DASH_RANGE_REASON}}


# --- #1205 (a): a grant's own goal statement reaches notes ------------------

_GOAL_NOTES_REASON = "Copied the grant's own goal statement into notes"


@pytest.mark.parametrize(
    "text,expected_notes",
    [
        # a label on its own segment
        ("Example Foundation\tWidget Study\tGoal: To test widgets in the field.\tRole: PI",
         "Goal: To test widgets in the field."),
        # a label after the title on the same line
        ("Example Foundation\tWidget Study Goals: To test widgets in the field.",
         "Goals: To test widgets in the field."),
        # a sentence opening after a title with no period between them
        ("Example Foundation\tWidget Study The goal of this fund is to test widgets.",
         "The goal of this fund is to test widgets."),
        # a sentence after a period, with an adjective, past tense
        ("Example Foundation 2001-2004. Widget Study. The main goal of this project was to test widgets.",
         "The main goal of this project was to test widgets."),
        # "This goal of this ..." and odd capitals still open a sentence
        ("Example Foundation\tThis Goal Of The study is to test widgets.",
         "This Goal Of The study is to test widgets."),
        # a label holding a goal sentence starts at the label
        ("Example Foundation\tGoals: The goal of this project is to test widgets.",
         "Goals: The goal of this project is to test widgets."),
        # a mid-sentence goal keeps its whole segment
        ("Example Foundation\tWidget Study\tMy role is analysis, towards the goal of testing widgets.",
         "My role is analysis, towards the goal of testing widgets."),
        # the statement stops at the end of its line
        ("Example Foundation Goal: To test widgets in the field.\nFunded through 2030",
         "Goal: To test widgets in the field."),
        # the statement stops at a role label on its line
        ("Example Foundation\tThe goal of this study is to test widgets. Role: Co-Investigator",
         "The goal of this study is to test widgets."),
    ],
)
def test_grant_goal_statement_fills_empty_notes(text, expected_notes):
    updated, reformatted = apply_regex_post_processing(text, {"title": "Widget Study", "notes": None}, "M2B")

    assert updated["notes"] == expected_notes
    assert reformatted["notes"] == {
        "original": None, "reformatted": expected_notes, "reason": _GOAL_NOTES_REASON}


@pytest.mark.parametrize("code", ["M2A", "M2B", "M2C"])
def test_grant_goal_statement_applies_to_every_code_with_notes(code):
    updated, _ = apply_regex_post_processing(
        "Example Foundation\tGoal: To test widgets in the field.", {}, code)

    assert updated["notes"] == "Goal: To test widgets in the field."


@pytest.mark.parametrize("code", ["M2D", "M2", "H", "S1"])
def test_grant_goal_statement_left_alone_for_codes_without_notes(code):
    updated, reformatted = apply_regex_post_processing(
        "Example Foundation\tGoal: To test widgets in the field.", {}, code)

    assert "notes" not in updated
    assert "notes" not in reformatted


@pytest.mark.parametrize(
    "notes,expected",
    [
        ("Extended to 2030", "Extended to 2030. Goal: To test widgets in the field."),
        ("Extended to 2030.", "Extended to 2030. Goal: To test widgets in the field."),
    ],
)
def test_grant_goal_statement_appended_to_other_notes(notes, expected):
    updated, reformatted = apply_regex_post_processing(
        "Example Foundation\tGoal: To test widgets in the field.", {"notes": notes}, "M2B")

    assert updated["notes"] == expected
    assert reformatted["notes"]["original"] == notes


@pytest.mark.parametrize(
    "notes",
    [
        "Goal: To test widgets in the field.",
        # same words, different punctuation, case and spacing
        "Example Foundation;  goal - to test widgets in the field",
    ],
)
def test_grant_goal_statement_already_in_notes_is_not_repeated(notes):
    updated, reformatted = apply_regex_post_processing(
        "Example Foundation\tGoal: To test widgets in the field.", {"notes": notes}, "M2B")

    assert updated["notes"] == notes
    assert "notes" not in reformatted


@pytest.mark.parametrize(
    "text,fields",
    [
        # "major goal(s)" is stage 6's major_goals row
        ("Example Foundation\tThe major goal of this project is to test widgets.", {}),
        ("Example Foundation\tMajor Goals: To test widgets in the field.", {}),
        # two goal segments: which record owns which is unknown
        ("Widget Study\tGoal: To test widgets.\nGadget Study\tGoal: To test gadgets.", {}),
        ("Widget Study Goal: To test widgets.\nGadget Study Goal: To test gadgets.", {}),
        # no goal statement: a title phrase, and a lower-case "the goal of this"
        ("Example Foundation\tImproving Goals of Care Conversations", {}),
        ("Example Foundation\tAimed at the goal of this consortium", {}),
        # a stray label too short to be a statement
        ("Example Foundation\tGoal: TBD", {}),
        # the statement only repeats the title
        ("Example Foundation\tThe goal of this study is to test widgets",
         {"title": "The Goal of this Study is to Test Widgets"}),
        ("", {}),
    ],
)
def test_grant_goal_statement_left_alone_when_absent_or_ambiguous(text, fields):
    updated, reformatted = apply_regex_post_processing(text, dict(fields), "M2B")

    assert updated.get("notes") is None
    assert "notes" not in reformatted


# --- #1704: unstated months; title word in the organization ------------------

@pytest.mark.parametrize(
    "text,fields,expected",
    [
        ("Example  Scientific Founder (2022), term sheets signed 8/2022. Closed in Sept. 2022.",
         {"start_date": "01/22", "end_date": "09/22"}, {"start_date": "2022", "end_date": "09/22"}),
        ("Example Pharma Founder (2017-2020)", {"start_date": "2017-01"}, {"start_date": "2017"}),
        ("Example Pharma Founder (2017-2020)", {"start_date": "1/2017"}, {"start_date": "2017"}),
    ],
)
def test_unstated_month_is_reduced_to_the_year(text, fields, expected):
    updated, reformatted = apply_regex_post_processing(text, dict(fields), "D3")

    assert {key: updated[key] for key in expected} == expected
    assert reformatted["start_date"]["original"] == fields["start_date"]


def test_unstated_month_left_alone_outside_position_codes():
    updated, _ = apply_regex_post_processing("Example mentee, MPH 2002", {"end_date": "2002-12"}, "N3B")

    assert updated["end_date"] == "2002-12"


@pytest.mark.parametrize(
    "text,fields",
    [
        ("September 2013 - November 2014", {"start_date": "09/13", "end_date": "11/14"}),
        ("7/00-5/10 Example Practice", {"start_date": "07/00", "end_date": "05/10"}),
        ("July 2000-Sepember 2001: Lecturer", {"end_date": "2001-09"}),
        ("01-03, 1995: Visiting Professor", {"start_date": "1995-01", "end_date": "1995-03"}),
        ("03-08/2004 Instructor", {"start_date": "2004-03"}),
        ("Year: September 2009 - June2010", {"end_date": "2010-06"}),
        ("5//11, session chair", {"start_date": "2011-05"}),
        ("Fall 2015 Example course", {"start_date": "2015-09"}),
        # a full date's day range is not read here
        ("3/13-20/2007 Lecture tour", {"start_date": "2007-03-13"}),
        # the year is not in the text: the year repairs own that
        ("Example Founder", {"start_date": "01/22"}),
        # an earlier record of a multi-record entry has no text to judge by
        ("", {"start_date": "01/22"}),
    ],
)
def test_stated_or_unjudgeable_month_is_left_alone(text, fields):
    updated, _ = apply_regex_post_processing(text, dict(fields), "D3")

    assert {key: updated[key] for key in fields} == fields


def test_title_first_word_is_taken_off_the_organization():
    updated, reformatted = apply_regex_post_processing(
        "Example  Scientific Founder (2022)",
        {"organization": "Example Scientific", "title": "Scientific Founder"}, "D3")

    assert updated["organization"] == "Example"
    assert reformatted["organization"]["original"] == "Example Scientific"


@pytest.mark.parametrize(
    "text,fields,code",
    [
        # the word is written twice: it belongs to both
        ("Boston Scientific, Scientific Advisor", {"organization": "Boston Scientific",
                                                   "title": "Scientific Advisor"}, "D3"),
        # the whole organization would go
        ("Scientific Founder", {"organization": "Scientific", "title": "Scientific Founder"}, "D3"),
        # not a position code
        ("Example  Scientific Founder", {"organization": "Example Scientific",
                                         "title": "Scientific Founder"}, "Q2"),
    ],
)
def test_title_word_in_organization_left_alone(text, fields, code):
    updated, _ = apply_regex_post_processing(text, dict(fields), code)

    assert updated["organization"] == fields["organization"]


# --- #1703: a parenthetical title with its own years -------------------------

_PARENTHETICAL_TEXT = "7/00-5/10 Example Practice, Town ST (Managing Partner 2005-2010)"


def test_parenthetical_title_takes_its_own_years():
    item: ExtractedFields = {"title": "Managing Partner", "organization": "Example Practice",
                             "start_date": "07/00", "end_date": "05/10"}
    reformatted: ReformattedFields = {}

    outer = split_parenthetical_title_span(_PARENTHETICAL_TEXT, item, reformatted)

    assert (item["title"], item["start_date"], item["end_date"]) == ("Managing Partner", "2005", "2010")
    assert outer == {"organization": "Example Practice", "start_date": "07/00", "end_date": "05/10"}
    assert sorted(reformatted) == ["end_date", "start_date"]


@pytest.mark.parametrize(
    "text,item",
    [
        ("7/00-5/10 Example Practice (Managing Partner)",
         {"title": "Managing Partner", "start_date": "07/00", "end_date": "05/10"}),
        (_PARENTHETICAL_TEXT, {"title": "Managing Partner", "start_date": "2005", "end_date": "2010"}),
        (_PARENTHETICAL_TEXT, {"title": "Physician", "start_date": "07/00", "end_date": "05/10"}),
    ],
)
def test_parenthetical_title_span_left_alone(text, item):
    before = dict(item)

    assert split_parenthetical_title_span(text, item, {}) is None
    assert item == before


# --- #1414: journals joined from separate tab cells --------------------------

@pytest.mark.parametrize("joined", [
    "Fern Review, Glade Letters, Moss Quarterly",
    "Fern Review; Glade Letters; Moss Quarterly",
    "Fern Review - Glade Letters - Moss Quarterly",
    "Fern Review\tGlade Letters\tMoss Quarterly",
])
def test_journals_from_separate_cells_become_one_record_each(joined):
    text = "2012-present Reviewer for Fern Review\tGlade Letters\tMoss Quarterly"
    item: ExtractedFields = {"journal_name": joined, "start_date": "2012", "end_date": "present"}
    reformatted: ReformattedFields = {}

    earlier = split_joined_journals(text, item, reformatted)

    assert earlier == [{"journal_name": "Fern Review", "start_date": "2012", "end_date": "present"},
                       {"journal_name": "Glade Letters", "start_date": "2012", "end_date": "present"}]
    assert item == {"journal_name": "Moss Quarterly", "start_date": "2012", "end_date": "present"}
    assert reformatted["journal_name"]["original"] == joined
    assert reformatted["journal_name"]["reason"] == "Split journals named in separate source cells"
    assert "role" not in item and "role" not in reformatted


def test_two_journals_whose_second_cell_is_undated_are_both_journals():
    # "Editors" is not the role word "Editor": the name is a journal.
    item: ExtractedFields = {"journal_name": "Fern Review, Glade Editors Quarterly",
                             "start_date": "2009"}

    earlier = split_joined_journals("2009-present Reviewer for Fern Review\tGlade Editors Quarterly",
                                    item, {})

    assert [record["journal_name"] for record in earlier] == ["Fern Review"]
    assert item["journal_name"] == "Glade Editors Quarterly" and "role" not in item


@pytest.mark.parametrize("text,joined,role", [
    # a role cell, wherever it sits
    ("Fern Review\tEditorial Board \u2013 2015 to present", "Fern Review, Editorial Board",
     "Editorial Board"),
    ("Fern Review\tMember Editorial Board\t2001-2005", "Fern Review; Member Editorial Board",
     "Member Editorial Board"),
    ("Associate Editor\tFern Review\t2010", "Associate Editor, Fern Review", "Associate Editor"),
    # the dated second column of a two-column row: a section, not a journal
    ("Fern Review\tLaboratory Section \u2013 2004 to 2007", "Fern Review, Laboratory Section",
     "Laboratory Section"),
    ("Fern Review\tStone Studies/Clay Studies (2010 to 2013)",
     "Fern Review - Stone Studies/Clay Studies", "Stone Studies/Clay Studies"),
])
def test_role_or_section_column_leaves_the_journal_name(text, joined, role):
    item: ExtractedFields = {"journal_name": joined, "start_date": "2004"}
    reformatted: ReformattedFields = {}

    assert split_joined_journals(text, item, reformatted) == []

    assert (item["journal_name"], item["role"]) == ("Fern Review", role)
    assert reformatted["role"]["reformatted"] == role
    assert reformatted["journal_name"]["reformatted"] == "Fern Review"
    assert reformatted["journal_name"]["reason"] == (
        "Moved a role or section column out of the journal name")


def test_role_column_does_not_overwrite_a_role_already_extracted():
    item: ExtractedFields = {"journal_name": "Fern Review, Editorial Board", "role": "Chair"}
    reformatted: ReformattedFields = {}

    split_joined_journals("Fern Review\tEditorial Board \u2013 2015", item, reformatted)

    assert (item["journal_name"], item["role"]) == ("Fern Review", "Chair")
    assert "role" not in reformatted


def test_role_column_is_shared_by_every_journal_record():
    item: ExtractedFields = {"journal_name": "Fern Review, Glade Letters, Editorial Board"}

    earlier = split_joined_journals("Fern Review\tGlade Letters\tEditorial Board", item, {})

    assert earlier == [{"journal_name": "Fern Review", "role": "Editorial Board"}]
    assert item == {"journal_name": "Glade Letters", "role": "Editorial Board"}


@pytest.mark.parametrize("text,journal_name", [
    # one cell holds the whole name: a title with a comma in it
    ("Editorial Board\tFern, Glade and Moss Review", "Fern, Glade and Moss Review"),
    # a piece still joins names inside one cell: a comma list wrapped by a tab
    ("Reviewer for: Fern Review, Glade Letters,\tMoss Quarterly",
     "Fern Review, Glade Letters, Moss Quarterly"),
    # the separator was lost before stage 4 (KUUKNJ): nothing to split on
    ("Fern Review Glade Letters", "Fern Review; Glade Letters"),
    # a cell holds the whole name, though earlier cells hold its parts
    ("Fern Review\tFern Review, Glade Section", "Fern Review, Glade Section"),
    # a part of the name no cell holds
    ("Fern Review\tGlade Letters\t2001-2004", "Fern Review, Glade Letters, Moss Quarterly"),
    # an empty part, even beside a cell with no words
    ("***\tFern Review\tGlade Letters", ", Fern Review, Glade Letters"),
    # a part that is only part of a cell's word
    ("Fern Reviews\tGlade Letters", "Fern Review, Glade Letters"),
    # a single cell
    ("2001 Reviewer, Fern Review", "Fern Review"),
    # every piece is a role: no journal to keep
    ("Editorial Board\tReviewer \u2013 2004", "Editorial Board, Reviewer"),
    # not a string
    ("Fern Review\tGlade Letters", ["Fern Review", "Glade Letters"]),
    ("Fern Review\tGlade Letters", None),
])
def test_joined_journals_left_alone(text, journal_name):
    item: ExtractedFields = {"journal_name": journal_name, "start_date": "2001"}
    before = dict(item)
    reformatted: ReformattedFields = {}

    assert split_joined_journals(text, item, reformatted) == []
    assert item == before and reformatted == {}


def test_joined_journals_left_alone_without_entry_text():
    item: ExtractedFields = {"journal_name": "Fern Review, Glade Letters"}

    assert split_joined_journals("", item, {}) == []
    assert item == {"journal_name": "Fern Review, Glade Letters"}


@pytest.mark.parametrize("text,joined,expected_journals", [
    # the first cell is not the journal alone: two journals, not a section
    ("2001 Fern Review\tGlade Letters \u2013 2004", "Fern Review, Glade Letters",
     ["Fern Review", "Glade Letters"]),
    # the second cell is not followed by its dates: two journals
    ("Fern Review\tGlade Letters, Moss Press", "Fern Review, Glade Letters",
     ["Fern Review", "Glade Letters"]),
    # the second cell does not start with its piece: two journals
    ("Fern Review\tSee Glade Letters \u2013 2004", "Fern Review, Glade Letters",
     ["Fern Review", "Glade Letters"]),
])
def test_two_column_row_needs_the_journal_alone_and_a_dated_second_cell(
        text, joined, expected_journals):
    item: ExtractedFields = {"journal_name": joined}

    earlier = split_joined_journals(text, item, {})

    assert [record["journal_name"] for record in earlier] + [item["journal_name"]] == expected_journals
    assert "role" not in item


# --- #2069: a title that is a question keeps its "?" ------------------------

def test_title_question_mark_the_source_writes_is_kept():
    text = "Doe J. Is the Fern a Moss? Annual Glade Meeting. Springfield. 2022."
    updated, reformatted = apply_regex_post_processing(
        text, {"title": "Is the Fern a Moss?"}, "R")
    assert updated["title"] == "Is the Fern a Moss?"
    assert "title" not in reformatted


def test_title_question_mark_matches_across_respacing_and_case():
    text = "Doe J. IS THE FERN\ta  Moss ? Annual Glade Meeting. 2022."
    updated, _ = apply_regex_post_processing(text, {"title": "Is the Fern a Moss ?"}, "R")
    assert updated["title"] == "Is the Fern a Moss?"


def test_title_question_mark_matches_curly_quotes_and_a_closing_quote():
    text = "Doe J. “What’s in a Fern”? Glade Rev. 2022."
    updated, _ = apply_regex_post_processing(text, {"title": "What's in a Fern?"}, "S2")
    assert updated["title"] == "What's in a Fern?"


def test_title_question_mark_needs_the_title_to_end_at_a_word_boundary():
    # "Fern" is not the source's "Ferns?": the mark follows another word.
    text = "Doe J. Fern Habitats and Ferns? Glade Rev. 2022."
    updated, _ = apply_regex_post_processing(text, {"title": "Fern Habitats and Fern?"}, "S2")
    assert updated["title"] == "Fern Habitats and Fern"


def test_title_question_mark_not_in_source_is_still_stripped():
    # The source has no "?" after the title: the mark is stray and goes.
    text = "Doe J. Fern Habitats. Annual Glade Meeting. 2022."
    updated, reformatted = apply_regex_post_processing(text, {"title": "Fern Habitats?"}, "R")
    assert updated["title"] == "Fern Habitats"
    assert reformatted["title"]["original"] == "Fern Habitats?"


def test_title_trailing_colon_and_leading_label_still_stripped():
    text = "Submitted: Fern Habitats: a review. 2022."
    updated, _ = apply_regex_post_processing(text, {"title": "Submitted: Fern Habitats:"}, "S1")
    assert updated["title"] == "Fern Habitats"


# --- #1245: the spans a one-record entry's text lists -----------------------
#
# Stage 4 wrote separate years or terms as their min-max ("2003, 2007, 2013"
# stored 2003-2013), or kept one span and dropped the rest. Invented text.

def _listed(text, code="O", **fields):
    """`fields` after `derive_listed_spans`, and what it reported."""
    updated, reformatted = dict(fields), {}
    derive_listed_spans(text, updated, code, reformatted)
    return updated.get(LISTED_SPANS_KEY), reformatted


@pytest.mark.parametrize("text, start, end, spans", [
    ("Chair, Fern Society, 2003, 2007, 2013", "2003", "2013", ["2003", "2007", "2013"]),
    ("Fern Society 1976-79, 1984-1990, 2001-2011", "1976", "2011",
     ["1976-1979", "1984-1990", "2001-2011"]),
    ("Glade Board, Fall 2003 and Spring 2013", "2003", "2013", ["2003", "2013"]),
    ("Glade Board 2005-2008; 2015-present", "2005", "present", ["2005-2008", "2015-present"]),
    ("Glade Board 2003, 2007, 2003, 2013", "2003-09", "2013-05", ["2003", "2007", "2013"]),
    # A range, unlike a lone year, may be followed by a dash.
    ("Glade Board 2003, 2009, 2011-2013 - Fern Society", "2003", "2013",
     ["2003", "2009", "2011-2013"]),
    # A month after a year ("2013-05") is that year, not a range back to 2005.
    ("Glade Board 2013-05, 2016, 2019", "2013", "2019", ["2013", "2016", "2019"]),
])
def test_the_spans_a_record_is_the_min_max_of_are_listed(text, start, end, spans):
    listed, reformatted = _listed(text, start_date=start, end_date=end)
    assert listed == spans
    assert reformatted[LISTED_SPANS_KEY] == {
        "original": None, "reformatted": "; ".join(spans),
        "reason": "Listed the separate spans the source gives in place of their min-max"}


def test_the_spans_beside_the_one_a_record_kept_are_listed():
    listed, reformatted = _listed("Fern Panel 1990-1995, 2001, 2004-2006", "P",
                                  start_date="1990", end_date="1995")
    assert listed == ["2001", "2004-2006"]
    assert reformatted[LISTED_SPANS_KEY]["reason"] == (
        "Kept the spans the source lists beside the record's own")
    assert _listed("Fern Panel 1990-1995, 2001, 2004-2006", "P",
                   start_date="2001")[0] == ["1990-1995", "2004-2006"]


def test_a_record_dated_by_neither_the_min_max_nor_one_span_is_left_alone():
    assert _listed("Fern Panel 2003, 2007, 2013", start_date="2003", end_date="2007") == (None, {})
    assert _listed("Fern Panel 2003, 2007, 2013", start_date="2005", end_date="2013") == (None, {})


@pytest.mark.parametrize("code", ["H", "B2", "I", "M2B", "C2", "F1", "N3B", "N2", ""])
def test_a_code_whose_date_cell_shows_no_further_span_is_left_alone(code):
    assert _listed("Fern Award 2003, 2007, 2013", code,
                   start_date="2003", end_date="2013") == (None, {})


@pytest.mark.parametrize("text", [
    "Fern Panel 2003-2008, 2009-2013",                  # the spans fill their min-max
    "Fern Panel 2003-2013",                             # one span
    "Fern Panel 2003 Glade Board 2013",                 # no list separator
    "Chair 2003, Member 2007, Treasurer 2013",          # words between the spans
    "Fern Panel 2001, 2007\u2013 Lecturer, Glade\t2012",  # a range wrapped across cells
    "Fern Panel 2003, 2008, 2013 -",                    # a lone year opens a range
    "",
])
def test_text_that_lists_no_separate_spans_leaves_the_record_alone(text):
    start, end = ("2001", "2012") if "2001" in text else ("2003", "2013")
    assert _listed(text, start_date=start, end_date=end) == (None, {})


@pytest.mark.parametrize("extra", [
    {"additional_periods": [{"start_date": "2007"}]},
    {"additional_dates": "2007"},
    {"additional_date_ranges": "2003; 2007; 2013"},
    {"additional_period_start": "2007"},
    {"additional_period_end": "2007"},
    {"additional_info": "Also 2007"},
])
def test_a_record_that_keeps_a_further_span_already_is_left_alone(extra):
    fields = {"start_date": "2003", "end_date": "2013", **extra}
    listed, reformatted = _listed("Fern Panel 2003, 2007, 2013", **fields)
    assert (listed, reformatted) == (extra.get(LISTED_SPANS_KEY), {})


@pytest.mark.parametrize("blank", [None, "", [], {}])
def test_an_empty_further_span_key_or_a_yearless_remark_holds_no_span(blank):
    listed, _ = _listed("Fern Panel 2003, 2007, 2013", start_date="2003", end_date="2013",
                        additional_periods=blank, additional_info="Elected by the members")
    assert listed == ["2003", "2007", "2013"]


@pytest.mark.parametrize("start, end", [
    ("2013", "2003"),            # a list stored last-to-first
    ("2013-09", "2013-02"),      # backwards within one year
    ("Fall 2003", "2013"),       # a start this reads no date from
    ("2003, 2013", ""),
    (None, "2013"),
    ("2003-13", "2013"),         # no month 13
])
def test_a_backwards_or_unread_stored_range_is_left_alone(start, end):
    assert _listed("Fern Panel 2003, 2007, 2013", start_date=start, end_date=end) == (None, {})


@pytest.mark.parametrize("text, found", [
    ("2003, 2007, 2013", ((2003, 2013), 3)),
    # A span written twice is one span.
    ("2003, 2007, 2003, 2013", ((2003, 2013), 3)),
    # A short span inside a longer one opens no gap.
    ("2003-2010, 2005-2006, 2011-2013", None),
    # Every gap must hold a list separator, not just one of them.
    ("2003 Glade 2007, 2013", None),
    ("2003, 2007 Glade 2013", None),
])
def test_span_counts_reading_of_separate_spans(text, found):
    """The written-span parser span_count and `derive_listed_spans` share
    (moved here from doctor/lints/extraction.py, #1245)."""
    from unified_pipeline.stage4.coercion import _envelope_of_separate_spans

    assert _envelope_of_separate_spans(text) == found


@pytest.mark.parametrize("end, own", [
    ("", (2003, 2003)), ("2003", (2003, 2003)), ("None", (2003, 2003)),
    ("2007, 2013", (2003, 2003)), ("present", (2003, 10_000)), ("To Date", (2003, 10_000)),
    ("2013-05-31", (2003, 2013)),
])
def test_the_stored_range_is_read_as_stage_6_reads_it(end, own):
    from unified_pipeline.stage4.coercion import _stored_span
    from unified_pipeline.stage6.formatting.dates import _span_years

    assert _stored_span({"start_date": "2003", "end_date": end}) == own
    assert _span_years("2003", end) == own


def test_the_listed_span_vocabulary_matches_stage_6s():
    # Hand-kept: stage 4 and stage 6 import nothing from each other. A test
    # may import both, as test_date_range_taxonomy_codes_matches_schema_derived_codes
    # does for DATE_RANGE_TAXONOMY_CODES.
    from unified_pipeline.stage4 import coercion
    from unified_pipeline.stage6.formatting import dates
    from unified_pipeline.stage6.parsing.dates import CURRENT_DATE_VALUES

    assert LISTED_SPAN_CODES == dates.EXTRA_SPAN_CODES
    assert not any(code.startswith("N") for code in LISTED_SPAN_CODES)
    assert coercion._FURTHER_SPAN_KEYS == dates.EXTRA_SPAN_KEYS
    assert LISTED_SPANS_KEY in dates.EXTRA_SPAN_LIST_KEYS
    assert coercion._REMARK_KEY == dates.EXTRA_SPAN_PROSE_KEY
    assert coercion._OPEN_END_VALUES == CURRENT_DATE_VALUES
    assert coercion._SPAN_OPEN_END == dates._OPEN_END_YEAR


@pytest.mark.parametrize("text, start, end, code, own_range, cell", [
    ("Fern Society, 2003, 2007, 2013", "2003", "2013", "O", "2003-2013", "2003, 2007, 2013"),
    ("Fern Panel 1990-1995, 2001", "1990", "1995", "P", "1990-1995", "1990-1995, 2001"),
    ("Glade Board 2005-2008; 2015-present", "2005", "present", "Q3", "2005-Present",
     "2005-2008, 2015-Present"),
    # KYRYIJ 34 (#1342): a residency stored as its spans' min-max.
    ("1993-96,99 Fern Residency, Glade Hospital", "1993", "1999", "C", "1993-1999",
     "1993-1996, 1999"),
])
def test_stage_6_shows_the_listed_spans_in_the_date_cell(text, start, end, code, own_range, cell):
    from unified_pipeline.stage6.formatting.dates import with_extra_date_spans

    fields = {"start_date": start, "end_date": end}
    derive_listed_spans(text, fields, code, {})
    assert with_extra_date_spans(own_range, fields, code) == cell


# --- #1342: a list item that leaves its century out; a list on one of several records

@pytest.mark.parametrize("text, spans", [
    ("2001-06, -09 Glade Society, poster judge", [(2001, 2006), (2009, 2009)]),
    ("Glade Society 2001-06, -09; -12", [(2001, 2006), (2009, 2009), (2012, 2012)]),
    ("1998-99, \u201302 Glade Society", [(1998, 1999), (2002, 2002)]),
    # Only after a span with a short end: a day range the month was read off
    # ("2000, June 18-20") leaves the same ", -20".
    ("Fern Meeting 2000, June 18-20, 2000", [(2000, 2000), (2000, 2000)]),
    ("2001-2006, -09 Glade Society", [(2001, 2006)]),
    ("2001, -05 Glade Society", [(2001, 2001)]),
    # A short end read as a month is no short year: nothing follows it.
    ("1996-04, -02 Glade Society", [(1996, 1996)]),
    # The item is counted from the span's END: after 2001-2006, "-03" would
    # be 2103, not the 2003 inside the span.
    ("2001-06, -03 Glade Society", [(2001, 2006)]),
    # No separator before the dash, a third digit, a longer date, an open span.
    ("2001-06 -09 Glade Society", [(2001, 2006)]),
    ("2001-06, -091 Glade Society", [(2001, 2006)]),
    ("2001-06, -09/15 Glade Society", [(2001, 2006)]),
    ("2001-present, -09", [(2001, 10_000)]),
    # A comma with the two digits straight after it, no dash (KYRYIJ 34).
    ("1993-96,99 Fern Residency", [(1993, 1996), (1999, 1999)]),
    ("1993-96,99,01 Fern Residency", [(1993, 1996), (1999, 1999), (2001, 2001)]),
    # Not after a space ("1993-96, 25 lectures"), a semicolon, a long end or a
    # lone year, nor with a third digit.
    ("1993-96, 99 Fern Residency", [(1993, 1996)]),
    ("1993-96;99 Fern Residency", [(1993, 1996)]),
    ("1993-1996,99 Fern Residency", [(1993, 1996)]),
    ("1993,99 Fern Residency", [(1993, 1993)]),
    ("1993-96,991 Fern Residency", [(1993, 1996)]),
])
def test_a_list_item_without_its_century_is_read_after_a_short_span(text, spans):
    from unified_pipeline.stage4.coercion import _span_source, _written_spans

    assert [(span.first, span.last) for span in _written_spans(_span_source(text))] == spans


def test_an_elided_item_is_the_first_such_year_after_the_span_before_it():
    from unified_pipeline.stage4.coercion import _span_source, _written_spans

    # "-03" after 1998-99 is 2003; after 2003, "-01" would be 2101: no item.
    spans = _written_spans(_span_source("1998-99, -03, -01"))
    assert [(span.first, span.last) for span in spans] == [(1998, 1999), (2003, 2003)]


def test_a_short_range_stored_as_a_month_and_a_later_year_lists_both_spans():
    # VYJMXR 106: "YYYY-YY, -YY" stored as start "YYYY-MM", end the last year.
    from unified_pipeline.stage6.formatting.dates import with_extra_date_spans

    text = "2001-06, -09 Glade Society, poster judge"
    fields = {"start_date": "2001-06", "end_date": "2009"}
    spans, reformatted = _listed(text, "Q4D", **fields)
    assert spans == ["2001-2006", "2009"]
    assert reformatted[LISTED_SPANS_KEY]["reason"].startswith("Listed the separate spans")
    assert with_extra_date_spans("2001-2009", {**fields, LISTED_SPANS_KEY: spans}, "Q4D") \
        == "2001-2006, 2009"


def _record_spans(text, records, code="Q3"):
    records = [dict(record) for record in records]
    derive_record_listed_spans(text, records, code)
    return [record.get(LISTED_SPANS_KEY) for record in records]


_PANELS = ("Judge for: a) Fern Foundation b) Glade Institute (guest, 1998); "
           "Glade Special Panel, 1999; Glade Poster Panel, 2001, 2004\u20132006, 2009. "
           "c) Moss Council")


def test_a_record_whose_range_is_one_lists_min_max_gets_that_list():
    # RINASX 455: the fourth record's range is the min-max of one list.
    records = [{"agency": "Fern Foundation"},
               {"agency": "Glade Institute", "start_date": "1998", "end_date": "1998"},
               {"agency": "Glade Special Panel", "start_date": "1999", "end_date": "1999"},
               {"agency": "Glade Poster Panel", "start_date": "2001", "end_date": "2009"},
               {"agency": "Moss Council"}]
    assert _record_spans(_PANELS, records) == [
        None, None, None, ["2001", "2004-2006", "2009"], None]


@pytest.mark.parametrize("text, records, code", [
    # Two records store the list's min-max: it is neither's.
    ("Fern Panel, Glade Panel 2003, 2007, 2013",
     [{"start_date": "2003", "end_date": "2013"}, {"start_date": "2003", "end_date": "2013"}], "Q3"),
    # Two lists share the min-max.
    ("Fern Panel 2003, 2007, 2013; Glade Panel 2003, 2009, 2013",
     [{"start_date": "2003", "end_date": "2013"}, {"start_date": "2001"}], "Q3"),
    # Words between the years: two records' dates, not one list.
    ("Fern Panel 2003, Glade Panel 2013",
     [{"start_date": "2003", "end_date": "2013"}, {"start_date": "2001"}], "Q3"),
    # The list leaves no gap, or one of its years opens a dash.
    ("Fern Panel 2003, 2004, 2005; Glade Panel",
     [{"start_date": "2003", "end_date": "2005"}, {"start_date": "2001"}], "Q3"),
    ("Fern Panel 2003, 2007, 2013 - ; Glade Panel",
     [{"start_date": "2003", "end_date": "2013"}, {"start_date": "2001"}], "Q3"),
    # The record's range is one item of the list, not its min-max.
    ("Fern Panel 2003, 2007, 2013; Glade Panel",
     [{"start_date": "2007", "end_date": "2007"}, {"start_date": "2001"}], "Q3"),
    # The record already keeps a further span; a code with no further-span cell.
    ("Fern Panel 2003, 2007, 2013; Glade Panel",
     [{"start_date": "2003", "end_date": "2013", "additional_info": "also 2007"},
      {"start_date": "2001"}], "Q3"),
    ("Fern Panel 2003, 2007, 2013; Glade Panel",
     [{"start_date": "2003", "end_date": "2013"}, {"start_date": "2001"}], "N3B"),
])
def test_a_list_that_is_not_plainly_one_records_is_left_alone(text, records, code):
    assert _record_spans(text, records, code) == [None, None]

