"""`_location_already_in_institution` (stage6/resolution/institution.py).

The predicate every location-appending renderer (education, postdoc training,
positions) consults before adding ", City, ST" to an institution cell. It used
to match the bare city WORD anywhere in the name, so "New York University",
"New York Presbyterian" and "Boston Children's" all lost their location --
faculty feedback 2026-09-15, #897. It now matches the location only as a
comma-led tail of the string.

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_resolution_institution.py -p no:cacheprovider
"""

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage6.resolution import (  # noqa: E402
    _dates_rule_out_donor,
    _get_institution_location,
    _location_already_in_institution,
    _location_remainder,
    _recover_institution_from_nearby_entries,
)
from unified_pipeline.stage6.resolution.institution import _TRAINING_CODES  # noqa: E402
from unified_pipeline.stage6.sections.postdoc_training import (
    POSTDOC_TRAINING_CODES,  # noqa: E402
)


@pytest.mark.parametrize("location, institution", [
    # the #897 class: the city is part of the NAME, not an embedded location
    ("New York, NY", "New York University School of Medicine"),
    ("New York, NY", "New York Presbyterian – Weill Cornell Medical Center"),
    ("Boston, MA", "Boston Children's Hospital"),
    # a comma-led city that is not a trailing location
    ("New York, NY", "Department of Medicine, New York University"),
    # nothing in common
    ("New York, NY", "Bellevue Hospital Center"),
])
def test_city_inside_the_name_is_not_a_location(location, institution):
    assert _location_already_in_institution(location, institution) is False


@pytest.mark.parametrize("location, institution", [
    ("Boston, MA", "Massachusetts General Hospital, Boston, MA"),
    ("Pittsburgh, PA", "University of Pittsburgh, Pittsburgh, PA"),
    ("New York, NY", "Columbia University, New York"),                 # city only
    ("New York, NY", "Weill Cornell Medical College, New York, New York"),  # state spelt out
    ("new york, ny", "Columbia University, NEW YORK, NY"),             # case
])
def test_trailing_location_is_detected(location, institution):
    assert _location_already_in_institution(location, institution) is True


@pytest.mark.parametrize("location, institution", [
    # same city, two DIFFERENT US states: a different place (#566)
    ("Rochester, MN", "Mayo Clinic, Rochester, NY"),
    ("Portland, OR", "Maine Medical Center, Portland, ME"),
    ("Columbia, SC", "University of Missouri, Columbia, Missouri"),
    ("Springfield, IL", "Baystate Medical Center, Springfield, Massachusetts"),
    ("Springfield, IL", "Baystate Medical Center, Springfield, M. A."),
    ("Rochester, MN", "Mayo Clinic, Rochester, New York"),      # two-word spelt-out state
    ("Rochester, MN, USA", "Mayo Clinic, Rochester, NY"),        # state is the SECOND segment
    # a city that is only a substring of another word or city
    ("York, PA", "Mount Sinai Hospital, New York, NY"),
    ("Paris, France", "Parish Medical Center"),
    ("Paris, France", "Sorbonne, Parisian Campus"),
    ("Rochester, NY", "Mayo Clinic, Rochester Hills, MI"),
])
def test_same_city_other_us_state_is_not_already_present(location, institution):
    assert _location_already_in_institution(location, institution) is False


@pytest.mark.parametrize("location, institution", [
    # one place written two ways must dedup: token forms differ, place does not
    ("Durham, NC", "Duke University, Durham, North Carolina"),
    ("Durham, North Carolina", "Duke University, Durham, NC"),
    ("Durham, NC", "Duke University, Durham, north carolina"),
    ("New York, NY", "Memorial Sloan Kettering Cancer Center, New York, N.Y."),
    ("New York, NY", "Memorial Sloan Kettering Cancer Center, New York, N. Y."),
    ("Washington, D. C.", "Howard University, Washington, DC"),
    ("Toronto, Canada", "Sick Kids, Toronto, Ontario"),
    ("Toronto, Canada", "Sick Kids, Toronto, ON"),
    ("Toronto, ON", "Sick Kids, Toronto, Canada"),
    ("New York, NY", "Columbia, New York, USA"),
    ("New York, NY", "Columbia, New York, U.S.A."),
    ("New York, NY", "Columbia, New York, United States"),
    ("London, United Kingdom", "King's College, London, UK"),
    ("London, United Kingdom", "King's College, London, U.K."),
    ("London, United Kingdom", "King's College, London, England"),
    ("Cambridge, United Kingdom", "Cambridge University, Cambridge, England"),
    ("Cambridge, United Kingdom", "Cambridge University, Cambridge, UK"),
    ("Houston, TX", "Baylor, Houston, Tex."),
    ("Philadelphia, PA", "Penn, Philadelphia, Penn."),
    ("Sao Paulo, Brazil", "USP, Sao Paulo, SP"),
    ("Sao Paulo, Brazil", "USP, Sao Paulo, Brasil"),
    ("New York, NY 10065", "Weill Cornell, New York, NY"),   # ZIP on the location
    # city-only either side
    ("Boston", "Beth Israel, Boston, MA"),
    ("Boston, MA", "Beth Israel, Boston"),
    # residual: a US state against a foreign country is not told apart
    ("Cambridge, MA", "University of Cambridge, Cambridge, UK"),
])
def test_same_place_written_two_ways_still_counts_as_present(location, institution):
    assert _location_already_in_institution(location, institution) is True


@pytest.mark.parametrize("location, institution", [
    ("", "Massachusetts General Hospital"),
    ("Boston, MA", ""),
    (", MA", "Boston, MA"),  # no city segment
])
def test_degenerate_inputs_are_false(location, institution):
    assert _location_already_in_institution(location, institution) is False


@pytest.mark.parametrize("location, institution, remainder", [
    # the institution IS the place (#1257)
    ("Riverton, OR", "Riverton, OR", ""),
    ("Riverton, OR", "riverton, oregon", ""),
    ("Lyon, France", "Lyon, France", ""),
    # the institution is the place's leading part: only the rest is missing
    ("Riverton, OR", "Riverton", "OR"),
    ("Riverton, OR, USA", "Riverton, OR", "USA"),
    # a comma-led trailing location (the shared tail predicate)
    ("Riverton, OR", "Some College, Riverton, OR", ""),
    # nothing in common, or the city inside a name: the whole location
    ("Riverton, OR", "Some College", "Riverton, OR"),
    ("Riverton, OR", "Riverton Community College", "Riverton, OR"),
    # same city, another US state: not the same place
    ("Riverton, OR", "Riverton, WY", "Riverton, OR"),
    # more parts than the location: not the place itself
    ("Riverton, OR", "Riverton, OR, Annex", "Riverton, OR"),
    # degenerate
    ("", "Riverton", ""),
    ("Riverton, OR", "", "Riverton, OR"),
    ("Riverton, OR", None, "Riverton, OR"),  # stage 4 writes a JSON null
])
def test_location_remainder(location, institution, remainder):
    assert _location_remainder(location, institution) == remainder


@pytest.mark.parametrize("location, institution, remainder", [
    # #2004: the institution's comma tail is the city alone, so only the
    # state is still missing; it is added as the location writes it
    ("Crab Hollow, NY", "Norvale State University, Crab Hollow", "NY"),
    ("Crab Hollow, NY", "Department of Example, Norvale State University, crab hollow", "NY"),
    ("Crab Hollow, New York", "Norvale State University, Crab Hollow", "New York"),
    # never: the tail already carries a state, abbreviated or spelt out
    ("Crab Hollow, NY", "Norvale State University, Crab Hollow, NY", ""),
    ("Crab Hollow, NY", "Norvale State University, Crab Hollow, New York", ""),
    # never: the city is itself a state name, so the tail may be the state
    ("New York, NY", "Norvale University, New York", ""),
    ("Washington, DC", "Norvale University, Washington", ""),
    # never: a foreign location, or one of three parts
    ("Crab Hollow, United Kingdom", "Norvale University, Crab Hollow", ""),
    ("Crab Hollow, ON", "Norvale University, Crab Hollow", ""),
    ("Crab Hollow, NY, USA", "Norvale University, Crab Hollow", ""),
])
def test_location_remainder_adds_the_state_a_city_only_tail_lacks(location, institution, remainder):
    assert _location_remainder(location, institution) == remainder


@pytest.mark.parametrize("enrichment", [["a"], "abc"])
def test_non_mapping_enrichment_falls_back_to_no_enrichment(enrichment):
    """#743: a list- or str-valued institution_enrichment (a malformed
    stage-5b LLM output) used to raise AttributeError on `.get`, which
    failed every section that reads it; `_render_section` then sent that
    section to the Appendix. It must fall back to the
    extracted_fields.location result instead, not from enrichment."""
    entry = {"institution_enrichment": enrichment, "extracted_fields": {}}
    assert _get_institution_location(entry) == ("", False)


# --- _recover_institution_from_nearby_entries (#1038) ----------------------

def _e(idx, code, institution=None, text="Synthetic entry, 1999-2001\tMD", hier=("Training",)):
    fields = {"institution": institution} if institution is not None else {}
    return {"element_idx_start": idx, "element_idx_end": idx, "taxonomy_code": code,
            "hierarchy": list(hier), "text": text, "extracted_fields": fields}


def test_recovery_codes_match_the_postdoc_table():
    assert tuple(_TRAINING_CODES) == tuple(POSTDOC_TRAINING_CODES)


def test_recovers_the_nearest_preceding_training_institution_field():
    target = _e(20, "C2")
    entries = [_e(18, "C", "Far Hospital"), _e(19, "C3", " Near Hospital "), target,
               _e(21, "C", "Later Hospital")]
    assert _recover_institution_from_nearby_entries(target, entries) == "Near Hospital"


def test_nearest_wins_whatever_the_list_order():
    target = _e(20, "C2")
    entries = [_e(19, "C", "Near Hospital"), _e(18, "C", "Far Hospital"), target]
    assert _recover_institution_from_nearby_entries(target, entries) == "Near Hospital"


def test_whitespace_only_institution_is_skipped():
    target = _e(20, "C2")
    entries = [_e(18, "C", "Real Hospital"), _e(19, "C", "  "), target]
    assert _recover_institution_from_nearby_entries(target, entries) == "Real Hospital"


@pytest.mark.parametrize("code", ["A", "B1", "K4", "Q2", "T"])
def test_never_takes_from_a_non_training_code(code):
    target = _e(20, "C2")
    entries = [_e(19, code, "School of Medicine, Somewhere"), target]
    assert _recover_institution_from_nearby_entries(target, entries) == ""


def test_never_returns_raw_text_or_a_following_entry():
    target = _e(20, "C2")
    entries = [_e(19, "C", None, text="University of Nowhere Hospital 2001"),
               target, _e(21, "C", "Later Hospital")]
    assert _recover_institution_from_nearby_entries(target, entries) == ""


def test_other_block_is_not_the_same_block():
    target = _e(20, "C2")
    entries = [_e(19, "C", "Other Block Hospital", hier=("Elsewhere",)), target]
    assert _recover_institution_from_nearby_entries(target, entries) == ""


@pytest.mark.parametrize("start", [None, "x", -1])
def test_unusable_start_index_recovers_nothing(start):
    target = _e(20, "C2")
    target["element_idx_start"] = start
    assert _recover_institution_from_nearby_entries(target, [_e(19, "C", "H")]) == ""


def test_non_string_institution_is_skipped_not_a_crash():
    target = _e(20, "C2")
    entries = [_e(18, "C", "Real Hospital"), _e(19, "C", ["List Hospital"]), target]
    assert _recover_institution_from_nearby_entries(target, entries) == "Real Hospital"


def test_a_same_start_sibling_naming_its_own_institution_stops_the_recovery():
    """#1445 (EOAHMI DUTAVD 30): a record split out of the same source line
    names its institution, so the line names them record by record; the
    record it leaves without one does not take the entry above's."""
    target = _e(20, "C2")
    entries = [_e(18, "C", "Real Hospital"), _e(20, "C", "Same Start Hospital"), target]
    assert _recover_institution_from_nearby_entries(target, entries) == ""


def test_a_same_start_sibling_with_no_institution_is_not_preceding():
    target = _e(20, "C2")
    entries = [_e(18, "C", "Real Hospital"), _e(20, "C"), target]
    assert _recover_institution_from_nearby_entries(target, entries) == "Real Hospital"


def test_bad_neighbour_start_is_skipped():
    target = _e(20, "C2")
    entries = [_e("x", "C", "Bad Index Hospital"), target]
    assert _recover_institution_from_nearby_entries(target, entries) == ""


# --- #1692: a donor whose dates rule it out as the block's parent ----------

def _dated(idx, code, institution=None, start="", end=""):
    entry = _e(idx, code, institution)
    entry["extracted_fields"].update({"start_date": start, "end_date": end})
    return entry


def test_a_fellowship_that_ended_before_this_one_began_lends_it_no_institution():
    """#1692 (NECRGC EJPAIA 35): a flat list naming its institution line by
    line. The 1971-1973 fellowship named none, and the 1969-1970 one above it
    is no parent of it, nor is anything earlier: the cell stays empty."""
    target = _dated(35, "C", None, "1971", "1973")
    entries = [_dated(29, "C", "Quexley Institute", "1967", "1969"),
               _dated(33, "C", "Norvale Medical College", "1969", "1970"),
               target,
               _dated(36, "C", "Kestrel University", "1970", "1971")]
    assert _recover_institution_from_nearby_entries(target, entries) == ""


def test_the_nearest_donor_the_dates_allow_is_taken_past_one_they_rule_out():
    target = _dated(20, "C", None, "1995", "1996")
    entries = [_dated(18, "C", "Running Hospital", "1990", "present"),
               _dated(19, "C", "Ended Hospital", "1991", "1992"), target]
    assert _recover_institution_from_nearby_entries(target, entries) == "Running Hospital"


def test_a_donor_ending_the_year_the_record_starts_still_lends_it():
    target = _dated(20, "C", None, "1992", "1993")
    entries = [_dated(19, "C", "Same Year Hospital", "1990", "1992"), target]
    assert _recover_institution_from_nearby_entries(target, entries) == "Same Year Hospital"


@pytest.mark.parametrize("donor_dates, recipient_dates, ruled_out", [
    (("1969", "1970"), ("1971", "1973"), True),      # ended before it began
    (("1990", "1992"), ("1992", "1993"), False),     # ended the year it began
    (("2011", "present"), ("2007", "2011"), False),  # later start: the reverse-chron ladder
    (("1981", "present"), ("2016", ""), False),      # open end
    (("1981", ""), ("2016", ""), False),             # no end year at all
    (("", "1970"), ("1971", ""), True),              # end year alone suffices
    (("1969", "1970"), ("", "1973"), False),         # recipient has no start year
    (("1969", "1970"), ("undated", ""), False),      # recipient start unparseable
    (("1969", "06/1970"), ("07/1970", ""), False),   # same year, months not compared
])
def test_dates_rule_out_a_donor_only_when_its_span_ended_before_the_record_began(
        donor_dates, recipient_dates, ruled_out):
    donor = _dated(1, "D1", "Donor", *donor_dates)
    recipient = _dated(2, "D1", None, *recipient_dates)
    assert _dates_rule_out_donor(donor, recipient) is ruled_out


def test_a_lookup_of_another_institution_contributes_no_location():
    """#817 follow-up: stage 5b identified the entry as some other place. Its
    city is that place's, so the entry keeps its own location field."""
    entry = {"text": "Kestrel Therapy Society (KTS), online",
             "extracted_fields": {"institution": "Kestrel Therapy Society (KTS), online",
                                  "location": ""},
             "institution_enrichment": {"cleaned_name": "",
                                        "official_name": "Institut Supérieur de Lumière",
                                        "city": "Lille", "state": "Hauts-de-France",
                                        "country": "France", "country_code": "FR"}}
    assert _get_institution_location(entry) == ("", False)
    # Stage 5b also copies the rejected lookup's location into the fields.
    entry["extracted_fields"]["location"] = "Lille, Hauts-de-France, France"
    entry["enriched_fields"] = ["city", "state", "country", "location"]
    assert _get_institution_location(entry) == ("", False)


def test_a_lookup_sharing_a_distinctive_word_keeps_its_location():
    entry = {"text": "Kestrel Harbor Univ.",
             "extracted_fields": {"institution": "Kestrel Harbor Univ."},
             "institution_enrichment": {"official_name": "Kestrel Harbor University",
                                        "city": "Lille", "country": "France",
                                        "country_code": "FR"}}
    assert _get_institution_location(entry) == ("Lille, France", True)


def _city_only(country, country_code, text="Kestrel Harbor University"):
    return {"text": text,
            "extracted_fields": {"institution": "Kestrel Harbor University"},
            "institution_enrichment": {"cleaned_name": "Kestrel Harbor University",
                                       "city": "Wrenford", "state": "",
                                       "country": country, "country_code": country_code}}


def test_a_non_us_city_with_no_state_keeps_its_country():
    """#698, EBYSBC GJXIWD-05: a UK university with a city and no state
    rendered '<university>, <city>' -- the country was used only beside a
    state, so the reader took the city for a US town."""
    assert _get_institution_location(_city_only("United Kingdom", "GB")) == (
        "Wrenford, United Kingdom", True)


def test_a_non_us_city_and_country_the_source_states_is_no_enrichment():
    entry = _city_only("United Kingdom", "gb",
                       text="Kestrel Harbor University, Wrenford, United Kingdom")
    assert _get_institution_location(entry) == ("Wrenford, United Kingdom", False)


@pytest.mark.parametrize("country,country_code", [
    ("United States", "US"),   # a US location drops its country by design
    ("United States", "us"),
    ("United Kingdom", ""),    # no code: cannot tell it is not the US
    ("United Kingdom", None),
    ("", "GB"),                # no country name to write
    ("   ", "GB"),
    (None, "GB"),
])
def test_a_city_only_location_without_a_foreign_country_stays_the_city(country, country_code):
    assert _get_institution_location(_city_only(country, country_code)) == ("Wrenford", True)


# --- a known institution's default against the city the CV states (#2219) ---

_DEFAULT = ("New York, NY", False)


def _campus(text, institution="Weill Cornell Quexley Campus", city="Crab Hollow",
            cleaned_name="Weill Cornell Quexley Campus", location=None, enriched_fields=None):
    entry = {"text": text, "extracted_fields": {"institution": institution}}
    if city is not None:
        entry["institution_enrichment"] = {"cleaned_name": cleaned_name, "city": city,
                                           "state": "New York", "country": "United States",
                                           "country_code": "US"}
    if location is not None:
        entry["extracted_fields"]["location"] = location
    if enriched_fields is not None:
        entry["enriched_fields"] = enriched_fields
    return entry


@pytest.mark.parametrize("text,institution", [
    # The city on its own line, the way a table cell splits it.
    ("Staff Clinician | Weill Cornell Quexley Campus\nCrab Hollow, NY | 1999-2003",
     "Weill Cornell Quexley Campus"),
    # The city as the institution field's comma tail.
    ("Staff Clinician | Weill Cornell Quexley Campus, Crab Hollow, NY | 1999-2003",
     "Weill Cornell Quexley Campus, Crab Hollow, NY"),
])
def test_a_campus_the_cv_places_in_another_city_keeps_that_city(text, institution):
    """A known institution's satellite campus the CV places in another city
    printed the main campus's "New York, NY", untracked, as if the CV said it."""
    assert _get_institution_location(_campus(text, institution)) == ("Crab Hollow, NY", False)


@pytest.mark.parametrize("entry", [
    # Stage 5b resolved a city the CV never writes (an abbreviated campus name).
    _campus("Staff Clinician | WCQC | 1999-2003", institution="Weill Cornell QC"),
    # The city only inside a longer name, never as its own segment.
    _campus("Staff Clinician | Weill Cornell Crab Hollow Hospital | 1999-2003",
            institution="Weill Cornell Crab Hollow Hospital"),
    # The CV states the default's city; stage 5b disagrees with it.
    _campus("Staff Clinician | Weill Cornell Quexley Campus, New York, NY | 1999",
            institution="Weill Cornell Quexley Campus, New York, NY"),
    # The extracted location the CV does not state, with no stage-5b lookup.
    _campus("Staff Clinician | Weill Cornell Quexley Campus | 1999",
            city=None, location="Crab Hollow, NY"),
    # A lookup of another institution, whose location 5b copied into the
    # fields: rejected, so there is no stated city left to keep.
    {"text": "Staff Clinician | Weill Cornell Quexley Campus\nCrab Hollow, NY | 1999",
     "extracted_fields": {"institution": "Weill Cornell Quexley Campus",
                          "location": "Crab Hollow, NY"},
     "enriched_fields": ["city", "state", "country", "location"],
     "institution_enrichment": {"official_name": "Pellworth Zyndrel Institute", "city": "Crab Hollow",
                                "state": "New York", "country_code": "US"}},
    # No stage-5b lookup: the stage-4 field is not read, even when the CV
    # states it, because it can hold the institution itself.
    _campus("Staff Clinician | Weill Cornell Quexley Campus | Crab Hollow, NY", city=None,
            location="Crab Hollow, NY"),
    _campus("Staff Clinician | Weill Cornell Quexley Campus, New York | 1999", city=None,
            location="Weill Cornell Quexley Campus, New York"),
    # A non-US lookup the CV states: outside the one shape the rule reads.
    {"text": "Staff Clinician | Weill Cornell Quexley Campus, Crab Hollow, United Kingdom",
     "extracted_fields": {"institution": "Weill Cornell Quexley Campus"},
     "institution_enrichment": {"cleaned_name": "Weill Cornell Quexley Campus",
                                "city": "Crab Hollow", "state": "Pellworth",
                                "country": "United Kingdom", "country_code": "GB"}},
    # A lookup with no state, or no city.
    _campus("Staff Clinician | Weill Cornell Quexley Campus, Crab Hollow, NY | 1999")
    | {"institution_enrichment": {"cleaned_name": "Weill Cornell Quexley Campus",
                                  "city": "Crab Hollow", "state": "", "country_code": "US"}},
    _campus("Staff Clinician | Weill Cornell Quexley Campus, Crab Hollow, NY | 1999")
    | {"institution_enrichment": {"cleaned_name": "Weill Cornell Quexley Campus",
                                  "city": None, "state": "New York", "country_code": "US"}},
    # A malformed lookup whose city is not text (stage 5b is an LLM output).
    _campus("Staff Clinician | Weill Cornell Quexley Campus, Crab Hollow, NY | 1999")
    | {"institution_enrichment": {"cleaned_name": "Weill Cornell Quexley Campus",
                                  "city": ["Crab Hollow"], "state": "New York",
                                  "country_code": "US"}},
    # The lookup's city is the default's own, which the CV writes without
    # the state: still the default, untracked.
    _campus("Staff Clinician | Weill Cornell Quexley Campus, New York | 1999", city="New York"),
], ids=["city-never-written", "city-inside-a-name", "cv-states-the-default",
        "field-not-stated", "lookup-of-another-place", "field-stated-no-lookup",
        "institution-in-the-field", "non-us-lookup", "lookup-no-state", "lookup-no-city",
        "lookup-city-not-text", "lookup-is-the-default-city"])
def test_a_known_institution_keeps_its_default_without_a_stated_other_city(entry):
    assert _get_institution_location(entry) == _DEFAULT


def _lookup(city="Crab Hollow", state="New York", official_name=None, cleaned_name=None):
    enrichment = {"city": city, "state": state, "country": "United States", "country_code": "US"}
    if official_name is not None:
        enrichment["official_name"] = official_name
    if cleaned_name is not None:
        enrichment["cleaned_name"] = cleaned_name
    return enrichment


def _known(text, institution, **lookup):
    return {"text": text, "extracted_fields": {"institution": institution},
            "institution_enrichment": _lookup(**lookup)}


@pytest.mark.parametrize("institution", [
    "Weill Cornell Quexley Campus, Crab Hollow, NY",
    "Department of Surgery, Weill Cornell Quexley Campus, Crab Hollow, New York",
])
def test_a_campus_the_cv_places_in_a_town_5b_puts_in_its_borough_keeps_the_town(institution):
    """The CV states the campus's town as the institution's tail; stage 5b
    placed it in the borough around it. Neither is the default's, and the
    town is what the CV says."""
    entry = _known(f"Staff Clinician\t{institution}", institution,
                   city="Brixley", cleaned_name="Weill Cornell Quexley Campus")
    assert _get_institution_location(entry) == ("Crab Hollow, NY", False)


@pytest.mark.parametrize("institution", [
    # One of the campus's own words.
    "Weill Cornell Quexley Campus Teaching Colloquium",
    # Its initialism, from the first word no known institution has.
    "Weill Cornell QC Teaching Colloquium",
])
def test_a_campus_only_stage_5b_places_in_another_city_gets_that_city_tracked(institution):
    """The CV names the campus but no place; stage 5b resolved it to another
    city of the default's state. That city is shown as an addition, not the
    main campus's city as if the CV said it."""
    entry = _known(f"Lecturer | {institution} | 2011-2014", institution,
                   official_name="Weill Cornell Quexley Campus")
    assert _get_institution_location(entry) == ("Crab Hollow, NY", True)


def test_a_padded_5b_city_the_cv_states_prints_without_its_spaces():
    entry = _campus("Staff Clinician | Weill Cornell Quexley Campus\nCrab Hollow, NY | 1999")
    entry["institution_enrichment"]["city"] = " Crab Hollow "
    assert _get_institution_location(entry) == ("Crab Hollow, NY", False)


_QUEXLEY = "Weill Cornell Quexley Campus"


@pytest.mark.parametrize("entry", [
    # Stage 5b's city is the default's, in another case, padded, or an alias,
    # including one the CV states as its own segment.
    _campus(f"Staff Clinician | {_QUEXLEY} | 1999", city="new york"),
    _campus(f"Staff Clinician | {_QUEXLEY}\nnew york, NY | 1999", city="new york"),
    _campus(f"Staff Clinician | {_QUEXLEY}\nNew York, NY | 1999", city=" New York "),
    _campus(f"Staff Clinician | {_QUEXLEY}\nNew York City, NY | 1999", city="New York City"),
    _campus(f"Staff Clinician | {_QUEXLEY}, NYC | 1999", city="NYC"),
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium | 2011",
           f"{_QUEXLEY} Teaching Colloquium", city="new york ", official_name=_QUEXLEY),
    # A lookup with no country code, or a state that is not text.
    _campus(f"Staff Clinician | {_QUEXLEY}\nCrab Hollow, NY | 1999")
    | {"institution_enrichment": _lookup(cleaned_name=_QUEXLEY) | {"country_code": None}},
    _campus(f"Staff Clinician | {_QUEXLEY}\nCrab Hollow, NY | 1999")
    | {"institution_enrichment": _lookup(state=["New York"], cleaned_name=_QUEXLEY)},
    # A city only stage 5b resolved, in another state.
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium | 2011", f"{_QUEXLEY} Teaching Colloquium",
           state="New Jersey", official_name=_QUEXLEY),
    # The institution's tail: the default's own city, a lowercase or
    # four-word "town", a generic word, a known name, a state alone.
    _known(f"{_QUEXLEY}, New York, NY", f"{_QUEXLEY}, New York, NY", city="Brixley",
           cleaned_name=_QUEXLEY),
    _known(f"{_QUEXLEY}, Vermont, NY", f"{_QUEXLEY}, Vermont, NY", city="Brixley",
           cleaned_name=_QUEXLEY),
    _known(f"{_QUEXLEY}, pellmore, NY", f"{_QUEXLEY}, pellmore, NY", city="Brixley",
           cleaned_name=_QUEXLEY),
    _known(f"{_QUEXLEY}, Crab hollow, NY", f"{_QUEXLEY}, Crab hollow, NY", city="Brixley",
           cleaned_name=_QUEXLEY),
    _known(f"{_QUEXLEY}, Upper East Pellmore Side, NY", f"{_QUEXLEY}, Upper East Pellmore Side, NY",
           city="Brixley", cleaned_name=_QUEXLEY),
    _known(f"{_QUEXLEY}, Pellmore Hospital, NY", f"{_QUEXLEY}, Pellmore Hospital, NY",
           city="Brixley", cleaned_name=_QUEXLEY),
    _known("Pellmore Clinic, Weill Cornell, NY", "Pellmore Clinic, Weill Cornell, NY",
           city="Brixley", cleaned_name="Pellmore Clinic"),
    _known(f"{_QUEXLEY}, New York", f"{_QUEXLEY}, New York", city="Brixley", cleaned_name=_QUEXLEY),
    # A city only stage 5b resolved, when the CV states a place: the
    # default's city, an alias, a town of its own, or the state alone.
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium\nNew York, NY", f"{_QUEXLEY} Teaching Colloquium",
           official_name=_QUEXLEY),
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium, NYC", f"{_QUEXLEY} Teaching Colloquium",
           official_name=_QUEXLEY),
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium\nPellmore, NY", f"{_QUEXLEY} Teaching Colloquium",
           official_name=_QUEXLEY),
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium | New York", f"{_QUEXLEY} Teaching Colloquium",
           official_name=_QUEXLEY),
    # ... or a state only as a "|" or newline segment, with no comma.
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium | NJ", f"{_QUEXLEY} Teaching Colloquium",
           official_name=_QUEXLEY),
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium\nNJ", f"{_QUEXLEY} Teaching Colloquium",
           official_name=_QUEXLEY),
    # A city only stage 5b resolved, whose name shares nothing with the
    # institution but the known name, or an initialism that is a known key.
    _known("Lecturer | Weill Cornell Teaching Colloquium", "Weill Cornell Teaching Colloquium",
           official_name=_QUEXLEY),
    _known("Lecturer | NYP Teaching Colloquium", "NYP Teaching Colloquium",
           official_name="NewYork-Presbyterian Nolby Yelvane Pavilion",
           cleaned_name="NYP Teaching Colloquium"),
    _known("Lecturer | WC Teaching Colloquium", "Weill Cornell WC Teaching Colloquium",
           official_name=_QUEXLEY),
    # A city only stage 5b resolved, with no official name to compare.
    _known(f"Lecturer | {_QUEXLEY} Teaching Colloquium", f"{_QUEXLEY} Teaching Colloquium",
           cleaned_name=f"{_QUEXLEY} Teaching Colloquium"),
], ids=["5b-default-lowercase", "5b-default-lowercase-stated", "5b-default-padded",
        "5b-alias-stated", "5b-alias-abbreviation", "5b-only-default-padded",
        "lookup-no-country-code", "lookup-state-not-text", "5b-only-other-state",
        "tail-default-city", "tail-state-name", "tail-lowercase",
        "tail-lowercase-second-word", "tail-four-words", "tail-generic-word", "tail-known-name", "tail-state-alone",
        "5b-only-cv-states-default", "5b-only-cv-states-alias", "5b-only-cv-states-a-town",
        "5b-only-cv-states-the-state", "5b-only-state-pipe-segment",
        "5b-only-state-newline-segment", "5b-only-known-words-only", "5b-only-initialism-is-a-key",
        "5b-only-initialism-of-the-known-name", "5b-only-no-official-name"])
def test_a_known_institution_keeps_its_default_on_every_near_miss(entry):
    assert _get_institution_location(entry) == _DEFAULT


# Another appointment, merged into the entry's text, carries the known key.
_MERGED_TEXT = "Lecturer\nWeill Cornell Medical College,\nNew York, NY\n{}\n2015 to present"


@pytest.mark.parametrize("institution,enrichment,expected", [
    # No stage-5b lookup.
    ("Pellmore Clinic, Crab Hollow, OR", None, ("Crab Hollow, OR", False)),
    ("Pellmore Clinic, Crab Hollow, Oregon", None, ("Crab Hollow, OR", False)),
    # A lookup that agrees on a town in another state than the default's.
    (f"{_QUEXLEY}, Pellmore, NJ", _lookup(city="Pellmore", state="New Jersey",
                                         cleaned_name=_QUEXLEY), ("Pellmore, NJ", False)),
    # A lookup in another state than the town the CV states.
    (f"{_QUEXLEY}, Pellmore, NJ", _lookup(city="Brixley", cleaned_name=_QUEXLEY),
     ("Pellmore, NJ", False)),
])
def test_a_town_the_institution_states_in_any_state_is_kept_without_5b(institution, enrichment,
                                                                        expected):
    """The institution field ends with a town, but the known key comes from
    another appointment in the entry text, or stage 5b is absent or places
    the campus elsewhere: the CV's town, not the main campus's city."""
    entry = {"text": _MERGED_TEXT.format(institution), "extracted_fields": {"institution": institution}}
    if enrichment is not None:
        entry["institution_enrichment"] = enrichment
    assert _get_institution_location(entry) == expected


@pytest.mark.parametrize("institution", [
    "Pellmore Clinic, Crab hollow, OR",
    "Pellmore Clinic, crab Hollow, OR",
    "Pellmore Clinic, Upper East Crab Hollow, OR",
    "Pellmore Clinic, Crab Hollow Hospital, OR",
    "Pellmore Clinic, Weill Cornell, NY",
    "Pellmore Clinic, Vermont, NY",
    "Pellmore Clinic, New York, NY",
    "Pellmore Clinic, Crab Hollow, Ruritania",
    "Pellmore Clinic, Crab Hollow",
    "Pellmore Clinic, OR",
], ids=["lowercase-second-word", "lowercase-first-word", "four-words", "generic-word",
        "known-name", "state-name", "default-city", "not-a-us-state", "no-state", "state-alone"])
def test_a_known_institution_without_5b_keeps_its_default_on_every_tail_near_miss(institution):
    entry = {"text": _MERGED_TEXT.format(institution), "extracted_fields": {"institution": institution}}
    assert _get_institution_location(entry) == _DEFAULT


def test_the_town_the_institution_states_wins_over_a_5b_city_stated_elsewhere():
    """Stage 5b's city is stated too, but by another appointment in the
    text; the institution field's own town is this entry's."""
    institution = f"{_QUEXLEY}, Crab Hollow, NY"
    entry = _known(f"Staff Clinician | {institution}\nVisiting Lecturer | Brixley, NY", institution,
                   city="Brixley", cleaned_name=_QUEXLEY)
    assert _get_institution_location(entry) == ("Crab Hollow, NY", False)


def test_a_5b_city_in_another_state_the_cv_states_is_kept():
    """Stage 5b names the campus and places it in another state, and the CV
    states that city on its own line: the CV's city, untracked."""
    entry = _campus(f"Staff Clinician | {_QUEXLEY}\nCrab Hollow, NJ | 1999")
    entry["institution_enrichment"] = _lookup(state="New Jersey", cleaned_name=_QUEXLEY)
    assert _get_institution_location(entry) == ("Crab Hollow, NJ", False)
