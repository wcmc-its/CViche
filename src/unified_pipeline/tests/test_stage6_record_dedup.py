"""Record-level dedup (`stage6/record_dedup.py`, #666, EBYSBC E28/E10).

Every fixture is invented. Each rule has a positive case shaped like the
EBYSBC finding it repairs and the guards that keep a record of another rank,
date, part or venue on the page (#1369).

    python3 -m pytest src/unified_pipeline/tests/test_stage6_record_dedup.py -q -p no:cacheprovider
"""
import copy
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage6.fan_out import FANNED_OUT_FROM  # noqa: E402
from unified_pipeline.stage6.record_dedup import (  # noqa: E402
    PUBLISHED_ARTICLE_CODES,
    TWIN_CODES,
    deduplicate_record_groups,
)
from unified_pipeline.stage_5_pubmed_enrichment import (  # noqa: E402
    PUBLISHED_ARTICLE_CODES as STAGE5_ARTICLE_CODES,
)
from unified_pipeline.stage_6_word_template import WCMTemplateGenerator  # noqa: E402


def _entry(code: str, idx: int, text: str, **fields) -> dict:
    return {"taxonomy_code": code, "element_idx_start": idx, "text": text,
            "hierarchy": ["Section"], "extracted_fields": fields}


def _run(entries: list[dict]) -> tuple[dict, list[dict], set[int]]:
    grouped: dict[str, list[dict]] = {}
    for entry in entries:
        grouped.setdefault(entry["taxonomy_code"], []).append(entry)
    decisions: list[dict] = []
    dropped: set[int] = set()
    deduplicate_record_groups(grouped, decisions, dropped)
    return grouped, decisions, dropped


def _indexes(grouped: dict) -> list[int]:
    return sorted(e["element_idx_start"] for group in grouped.values() for e in group)


# Grant family: one grant coded M2A under Honors and M2B under Grant support (AKPQEB-04).

def _grant(code: str, idx: int, **extra) -> dict:
    fields = {"title": "Widget Flux in Quenby Cells", "pi_role": "Co-Investigator",
              "agency": "NWF", "start_date": "2031", "end_date": None}
    fields.update(extra)
    return _entry(code, idx, f"Co-Investigator. NWF. Widget Flux in Quenby Cells. 2031. {idx}", **fields)


def test_a_grant_in_two_m2_codes_keeps_the_fuller_copy() -> None:
    sparse = _grant("M2A", 10)
    full = _grant("M2B", 50, total_funding="$100,000", percent_effort="5%")
    grouped, decisions, dropped = _run([sparse, full])
    assert grouped["M2A"] == [] and grouped["M2B"] == [full]
    assert dropped == {id(sparse)}
    assert decisions[0]["metric"] == "record=grant_family"
    assert (decisions[0]["code"], decisions[0]["kept_code"]) == ("M2A", "M2B")
    assert decisions[0]["dropped_text"] == sparse["text"]


def test_empty_fields_do_not_count_towards_the_fuller_copy() -> None:
    """A copy with many keys left None, '', [] or {} is still the sparse one."""
    sparse = _grant("M2A", 10, grant_number=None, total_funding="", co_investigators=[],
                    percent_effort={}, notes=None)
    full = _grant("M2B", 50, total_funding="$100,000", percent_effort="5%")
    grouped, decisions, _ = _run([sparse, full])
    assert grouped["M2A"] == [] and grouped["M2B"] == [full]
    assert (decisions[0]["code"], decisions[0]["kept_code"]) == ("M2A", "M2B")


@pytest.mark.parametrize("change", [
    {"start_date": "2032"},                        # another year: a renewal
    {"title": "Widget Flux in Quenby Cells II"},   # another title
    {"pi_role": "Principal Investigator"},         # another role
    {"agency": "Gadget Trust"},                    # another funder
    {"end_date": "2034"},                          # another end year
])
def test_a_grant_that_differs_in_a_field_stays(change: dict) -> None:
    grouped, decisions, _ = _run([_grant("M2A", 10, end_date="2033"), _grant("M2B", 50, **change)])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_a_dropped_grant_copy_neither_drops_nor_vouches_again() -> None:
    """Three copies: the sparse M2A copy goes once, then the M2C copy goes to
    the fuller M2B one; neither is dropped twice."""
    sparse = _grant("M2A", 10)
    full = _grant("M2B", 50, total_funding="$100,000", percent_effort="5%")
    middle = _grant("M2C", 70, total_funding="$100,000")
    grouped, decisions, _ = _run([sparse, full, middle])
    assert _indexes(grouped) == [50]
    assert [d["dropped_text"] for d in decisions] == [sparse["text"], middle["text"]]


def test_an_entry_already_dropped_is_not_paired_again() -> None:
    """The M2B copy goes to the first M2A copy; the second M2A copy, which the
    cross-code rule may not drop against its own code, does not drop it again."""
    first = _grant("M2A", 10, total_funding="$100,000", percent_effort="5%")
    second = _grant("M2A", 20, total_funding="$100,000")
    sparse = _grant("M2B", 50)
    grouped, decisions, _ = _run([first, second, sparse])
    assert _indexes(grouped) == [10, 20]
    assert [d["dropped_text"] for d in decisions] == [sparse["text"]]


def test_two_grant_copies_with_no_start_date_stay() -> None:
    """An empty date names no year, so it never matches another empty date."""
    grouped, decisions, _ = _run([_grant("M2A", 10, start_date=None),
                                  _grant("M2B", 50, start_date=None, total_funding="$1")])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_two_grant_copies_with_no_title_stay() -> None:
    grouped, decisions, _ = _run([_grant("M2A", 10, title=None),
                                  _grant("M2B", 50, title=None, total_funding="$1")])
    assert _indexes(grouped) == [10, 50] and decisions == []


@pytest.mark.parametrize("roles", [("Co-Investigator (Site)", "Co-Investigator"),
                                   ("Co-Investigator", "Co-Investigator (Site)")])
def test_a_grant_role_inside_the_other_pairs_in_either_order(roles: tuple[str, str]) -> None:
    grouped, decisions, _ = _run([_grant("M2A", 10, pi_role=roles[0]),
                                  _grant("M2B", 50, pi_role=roles[1], total_funding="$1")])
    assert _indexes(grouped) == [50] and len(decisions) == 1


def test_the_return_value_counts_the_drops() -> None:
    grouped = {"M2A": [_grant("M2A", 10)], "M2B": [_grant("M2B", 50, total_funding="$1")],
               "H": [_honor(5, "Quenby Foundation Civic Widget Award for Service", "2031"),
                     _honor(9, "Quenby Foundation Civic Widget Award", "2031")]}
    assert deduplicate_record_groups(grouped, [], set()) == 2


def test_two_grant_numbers_stay_and_a_same_code_pair_is_left_to_text_dedup() -> None:
    grouped, _, _ = _run([_grant("M2A", 10, grant_number="R01 1111"),
                          _grant("M2B", 50, grant_number="R01 2222")])
    assert _indexes(grouped) == [10, 50]
    grouped, _, _ = _run([_grant("M2B", 10), _grant("M2B", 50, total_funding="$1")])
    assert _indexes(grouped) == [10, 50]



@pytest.mark.parametrize("numbers", [
    ("R01 AB-123", "r01ab123"),   # one number written two ways
    ("R01 1111", None),           # a number on one copy only
])
def test_grant_numbers_that_agree_or_are_missing_on_one_side_still_pair(numbers: tuple) -> None:
    grouped, decisions, _ = _run([_grant("M2A", 10, grant_number=numbers[0]),
                                  _grant("M2B", 50, grant_number=numbers[1])])
    assert len(_indexes(grouped)) == 1 and decisions[0]["metric"] == "record=grant_family"

# Honors: one award listed under two headings, one name a run of the other's (EOSAFF-06).

def _honor(idx: int, name: str, date: str) -> dict:
    return _entry("H", idx, f"{name} {date}", award_name=name, granting_body=None, date=date)


def test_an_award_named_inside_the_other_in_the_same_year_drops_the_shorter() -> None:
    long = _honor(5, "Quenby Foundation Civic Widget Award, Youth Gadget Award and Grant", "2031-05")
    short = _honor(9, "Quenby Foundation Civic Widget Award, Youth Gadget", "2031")
    grouped, decisions, _ = _run([long, short])
    assert grouped["H"] == [long]
    assert decisions[0]["metric"] == "record=honor_name"


@pytest.mark.parametrize("short_name, short_date", [
    ("Quenby Foundation Civic Widget Award", "2032"),          # another year
    ("Quenby Foundation Civic Widget Award", "2031-04"),       # another month
    ("Civic Widget Award", "2031"),                            # too generic a name
    ("Quenby Foundation Civic Award", "2031"),                 # not a word run
])
def test_an_award_of_another_date_or_name_stays(short_name: str, short_date: str) -> None:
    long = _honor(5, "Quenby Foundation Civic Widget Award for Service", "2031-05")
    grouped, _, _ = _run([long, _honor(9, short_name, short_date)])
    assert _indexes(grouped) == [5, 9]


def test_a_four_word_award_name_inside_the_other_drops() -> None:
    long = _honor(5, "Quenby Civic Widget Award for Service", "2031")
    short = _honor(9, "Quenby Civic Widget Award", "2031")
    grouped, _, _ = _run([long, short])
    assert grouped["H"] == [long]

def test_awards_with_no_date_stay() -> None:
    """One award won in two periods may reach stage 6 with an empty date on
    both copies; two empty dates are not the same year (#1369)."""
    grouped, decisions, _ = _run([_honor(5, "Quenby Foundation Civic Widget Award for Service", ""),
                                  _honor(9, "Quenby Foundation Civic Widget Award", "")])
    assert _indexes(grouped) == [5, 9] and decisions == []


def test_an_award_of_another_rank_or_part_stays() -> None:
    grouped, _, _ = _run([_honor(5, "Senior Quenby Foundation Widget Research Award", "2031"),
                          _honor(9, "Quenby Foundation Widget Research Award", "2031")])
    assert _indexes(grouped) == [5, 9]
    grouped, _, _ = _run([_honor(5, "Quenby Foundation Widget Lecture Award Part 2", "2031"),
                          _honor(9, "Quenby Foundation Widget Lecture Award", "2031")])
    assert _indexes(grouped) == [5, 9]


def test_an_award_from_another_granting_body_stays() -> None:
    long = _honor(5, "Distinguished Widget Service Award for Teaching", "2031")
    short = _honor(9, "Distinguished Widget Service Award", "2031")
    long["extracted_fields"]["granting_body"] = "Quenby Society"
    short["extracted_fields"]["granting_body"] = "Norvale Gadget Guild"
    grouped, _, _ = _run([long, short])
    assert _indexes(grouped) == [5, 9]


@pytest.mark.parametrize("body, kept_body, kept", [
    # #666 (WHBCRO 73.5): another school of the university grants it too.
    ("Quenby School of Medicine", "Graduate School of Widgets, Quenby School of Medicine", [5, 9]),
    # The near misses: a body naming no school may be the longer one cut short,
    # and a parent college or a school district after the body names the same school.
    ("Quenby University", "School of Medicine, Quenby University", [5]),
    ("Quenby School of Management", "Quenby School of Management, Gizmo College", [5]),
    ("Acme High School", "Acme High School, Gizmo County School District", [5]),
    ("Quenby School of Medicine", "Gizmo College, Quenby School of Medicine", [5]),
])
def test_an_award_from_another_school_stays(body: str, kept_body: str, kept: list[int]) -> None:
    long = _honor(5, "Distinguished Widget Service Award for Teaching", "2031")
    short = _honor(9, "Distinguished Widget Service Award", "2031")
    long["extracted_fields"]["granting_body"] = kept_body
    short["extracted_fields"]["granting_body"] = body
    grouped, _, _ = _run([long, short])
    assert _indexes(grouped) == kept


# Training and leadership under a university and its affiliated hospital (EQGGRB-07).

def _training(idx: int, specialty: str, institution: str, start: str = "2031",
              end: str = "2033") -> dict:
    return _entry("C", idx, f"{start}-{end} {institution} {specialty} Fellow",
                  training_type="Fellowship", specialty=specialty, institution=institution,
                  start_date=start, end_date=end)


def test_a_fellowship_listed_under_an_affiliate_keeps_the_longer_specialty() -> None:
    kept = _training(26, "Pediatric Widget Care Medicine", "Norvale University")
    dropped = _training(34, "Pediatric Widget Care", "Gadget Children's Hospital at Norvale, Quenby, ZQ")
    grouped, decisions, _ = _run([kept, dropped])
    assert grouped["C"] == [kept]
    assert decisions[0]["metric"] == "record=training_affiliate"


@pytest.mark.parametrize("other", [
    {"institution": "Quexley University"},                 # no shared word: another institution
    {"start": "2030"},                                     # another start year
    {"end": "2034"},                                       # another end year
    {"specialty": "Pediatric Gadget Care"},                # another specialty
])
def test_a_fellowship_at_another_place_time_or_specialty_stays(other: dict) -> None:
    args = {"specialty": "Pediatric Widget Care", "institution": "Gadget Children's Hospital at Norvale"}
    args.update(other)
    grouped, _, _ = _run([_training(26, "Pediatric Widget Care Medicine", "Norvale University"),
                          _training(34, **args)])
    assert _indexes(grouped) == [26, 34]


def test_fellowships_with_no_dates_stay() -> None:
    grouped, decisions, _ = _run([
        _training(26, "Pediatric Widget Care Medicine", "Norvale University", "", ""),
        _training(34, "Pediatric Widget Care", "Gadget Children's Hospital at Norvale", "", "")])
    assert _indexes(grouped) == [26, 34] and decisions == []


@pytest.mark.parametrize("long_first", [False, True])
def test_equal_fellowship_copies_keep_the_longer_text(long_first: bool) -> None:
    """Same specialty and the same filled fields: the copy whose text says
    more is kept, wherever it sits in the list."""
    short = _training(26, "Pediatric Widget Care", "Norvale University")
    long = _training(34, "Pediatric Widget Care", "Gadget Children's Hospital at Norvale, Quenby, ZQ")
    grouped, decisions, _ = _run([long, short] if long_first else [short, long])
    assert grouped["C"] == [long]
    assert decisions[0]["dropped_text"] == short["text"]


def test_the_shorter_specialty_drops_even_when_it_has_more_fields() -> None:
    kept = _training(26, "Pediatric Widget Care Medicine", "Norvale University")
    dropped = _training(34, "Pediatric Widget Care", "Gadget Children's Hospital at Norvale")
    dropped["extracted_fields"]["program_director"] = "Dr. Quenby"
    grouped, _, _ = _run([kept, dropped])
    assert grouped["C"] == [kept]


@pytest.mark.parametrize("institution, pairs", [("NGCHQZXW", True), ("NGCHQZXWV", False)])
def test_an_acronym_is_at_most_eight_capitals(institution: str, pairs: bool) -> None:
    grouped, _, _ = _run([_leader(23, "Norvale University"), _leader(212, institution)])
    assert _indexes(grouped) == ([23] if pairs else [23, 212])


def test_a_one_word_specialty_never_pairs() -> None:
    grouped, _, _ = _run([_training(26, "Widgetry", "Norvale University"),
                          _training(34, "Widgetry", "Norvale University")])
    assert _indexes(grouped) == [26, 34]


# Training levels (#666, WWRSAL 31): stage 4 split one row naming an intern year
# and a residency into two records with the same specialty, years and place.

def _level(idx: int, training_type: str, specialty: str = "Widget Medicine",
           text: str | None = None, **extra) -> dict:
    fields = {"training_type": training_type, "specialty": specialty,
              "institution": "Norvale University", "start_date": "2031", "end_date": "2033"}
    fields.update(extra)
    return _entry("C", idx, text or f"2031-2033 {training_type}, {specialty}, Norvale University",
                  **fields)


def test_an_intern_record_and_a_resident_record_of_one_row_both_stay() -> None:
    grouped, decisions, _ = _run([_level(31, "Intern"), _level(32, "Resident")])
    assert _indexes(grouped) == [31, 32] and decisions == []


def test_a_combined_row_holds_the_intern_and_the_resident_copies() -> None:
    """WWRSAL 31: the combined row vouched for the intern record's drop, then
    went itself as a copy of the fuller resident record, so no row named the
    intern year. The resident record goes instead: the combined row names
    both years."""
    combined = _level(13, "Internship and Residency")
    intern = _level(31, "Intern", text="2031-2033")
    resident = _level(32, "Resident", city="Quenby")
    grouped, decisions, _ = _run([combined, intern, resident])
    assert _indexes(grouped) == [13]
    assert [d["dropped_text"] for d in decisions] == [intern["text"], resident["text"]]


@pytest.mark.parametrize("dropped_type, kept_type, drops", [
    ("Intern", "Internship and Residency", True),
    ("Fellow", "Fellowship", True),
    ("", "Residency", True),                                  # the dropped copy names no level
    ("Fellowship", "", True),                                 # the kept copy names none: no evidence
    ("Postdoctoral Research Associate", "Fellowship", True),
    ("Intern", "Resident", False),
    ("Fellowship", "Residency", False),
    ("Fellow", "Residency", False),
    ("Interns", "Residents", False),                          # a plural names its level
    ("Fellows", "Residency", False),
])
def test_a_copy_drops_only_when_the_kept_type_names_every_level_it_names(
        dropped_type: str, kept_type: str, drops: bool) -> None:
    # The kept copy fills two more fields, so it is the fuller of the two even
    # when its type is empty.
    kept = _level(26, kept_type, program_director="Dr. Quenby", city="Quenby")
    grouped, _, _ = _run([kept, _level(34, dropped_type)])
    assert _indexes(grouped) == ([26] if drops else [26, 34])


@pytest.mark.parametrize("fuller_first", [True, False])
def test_the_fuller_copy_goes_when_only_the_other_names_every_level(fuller_first: bool) -> None:
    resident = _level(26, "Residency", program_director="Dr. Quenby", city="Quenby")
    combined = _level(34, "Internship and Residency")
    grouped, decisions, _ = _run([resident, combined] if fuller_first else [combined, resident])
    assert _indexes(grouped) == [34]
    assert decisions[0]["dropped_text"] == resident["text"]


def test_a_shorter_specialty_of_another_level_stays() -> None:
    # The longer specialty is never dropped for the shorter one's levels.
    grouped, _, _ = _run([_level(26, "Intern", "Pediatric Widget Medicine"),
                          _level(34, "Internship and Residency", "Widget Medicine")])
    assert _indexes(grouped) == [26, 34]


def _leader(idx: int, institution: str, unit: str = "Widget Consult Service",
            start: str = "2031", role: str = "Medical Director", end: str = "2034") -> dict:
    return _entry("L3", idx, f"{start}-{end} {role} {unit} {institution}",
                  leadership_role=role, institution=institution,
                  unit_program=unit, start_date=start, end_date=end)


def test_a_leadership_role_under_an_acronym_affiliate_drops_once() -> None:
    kept = _leader(23, "Norvale University, Department of Gadgets")
    grouped, decisions, _ = _run([kept, _leader(212, "NGCH")])
    assert grouped["L3"] == [kept]
    assert decisions[0]["metric"] == "record=leadership_affiliate"


@pytest.mark.parametrize("other", [
    {"unit": "Gadget Consult Service"}, {"start": "2030"}, {"end": "2035"},
    {"institution": "Quexley Clinic"}, {"role": "Associate Medical Director"},
    {"start": "", "end": ""}])
def test_a_leadership_role_of_another_unit_span_or_place_stays(other: dict) -> None:
    args = {"institution": "Norvale Children's Hospital"}
    args.update(other)
    first = {key: args[key] for key in ("start", "end") if key in args and not args[key]}
    grouped, _, _ = _run([_leader(23, "Norvale University", **first), _leader(212, **args)])
    assert _indexes(grouped) == [23, 212]


@pytest.mark.parametrize("empty", [{"unit": ""}, {"role": ""}])
def test_leadership_rows_with_an_empty_role_or_unit_stay(empty: dict) -> None:
    grouped, decisions, _ = _run([_leader(23, "Norvale University", **empty),
                                  _leader(212, "Norvale Children's Hospital", **empty)])
    assert _indexes(grouped) == [23, 212] and decisions == []


def test_an_acronym_does_not_pair_with_a_row_that_names_no_institution() -> None:
    grouped, _, _ = _run([_leader(23, ""), _leader(212, "NGCH")])
    assert _indexes(grouped) == [23, 212]


# An undated appointment line repeating a dated one (RVROVQ-05, OTBUCZ-03, QNZADH-07).

def _appointment(idx: int, title: str, institution: str | None = None,
                 start: str | None = None, end: str | None = None, text: str | None = None) -> dict:
    return _entry("D1", idx, text or f"{title} {institution or ''}", title=title,
                  institution=institution, start_date=start, end_date=end)


def test_an_undated_title_inside_a_current_dated_row_drops() -> None:
    dated = _appointment(23, "Associate Prof.", "Dept. of Widgets, Norvale Univ.", "2031-07", "present",
                         text="7/2031-present Associate Prof., Dept. of Widgets, Norvale Univ.")
    undated = _appointment(8, "Associate Professor", text="Title: Associate Professor")
    grouped, decisions, _ = _run([undated, dated])
    assert grouped["D1"] == [dated]
    assert decisions[0]["metric"] == "record=undated_appointment"


def test_an_undated_banner_of_titles_held_by_appointment_and_leadership_rows_drops() -> None:
    banner = _appointment(0, "Professor of Widgetry; Deputy Director, Gadget Institute")
    appointment = _appointment(35, "Professor with tenure, Department of Widgetry",
                               "Norvale University", "2031", "present")
    leader = _entry("O", 51, "Deputy Director 2032-present", leadership_role="Deputy Director",
                    institution="Gadget Institute", start_date="2032", end_date="present")
    grouped, decisions, _ = _run([banner, appointment, leader])
    assert grouped["D1"] == [appointment] and grouped["O"] == [leader]
    assert decisions[0]["kept_code"] == "D1"


def test_an_undated_institution_with_a_plural_ending_still_matches() -> None:
    dated = _appointment(28, "Assistant Professor, Widgetry", "Norvale Health Sciences Center",
                         "2031", "present")
    undated = _appointment(4, "Assistant Professor, Widgetry", "Norvale Health Science Center")
    grouped, _, _ = _run([undated, dated])
    assert grouped["D1"] == [dated]


@pytest.mark.parametrize("undated", [
    _appointment(8, "Professor"),                                   # another rank
    _appointment(8, "Associate Professor", "Quexley College"),      # another institution
    _appointment(8, "Associate Professor; Chair, Gadget Council"),  # a title held nowhere else
    _appointment(8, "Associate Professor", text="Associate Professor 2031"),  # a year in its text
    _appointment(8, "Associate Professor of Gadgetry"),             # a word the dated row lacks
])
def test_an_undated_row_of_another_rank_place_or_title_stays(undated: dict) -> None:
    dated = _appointment(23, "Associate Professor of Widgetry", "Norvale University", "2031", "present")
    grouped, _, _ = _run([copy.deepcopy(undated), dated])
    assert _indexes(grouped) == [8, 23]


def test_an_undated_title_held_by_a_leadership_row_names_its_code() -> None:
    banner = _appointment(0, "Deputy Director, Gadget Institute")
    leader = _entry("O", 51, "Deputy Director 2032-present", leadership_role="Deputy Director",
                    institution="Gadget Institute", start_date="2032", end_date="present")
    grouped, decisions, _ = _run([banner, leader])
    assert grouped["D1"] == [] and (decisions[0]["code"], decisions[0]["kept_code"]) == ("D1", "O")


def test_a_short_word_keeps_its_final_s() -> None:
    """"Arts" is not "Art": only words longer than four letters lose a plural s."""
    dated = _appointment(23, "Associate Professor of Art", "Norvale University", "2031", "present")
    grouped, _, _ = _run([_appointment(8, "Associate Professor of Arts"), dated])
    assert _indexes(grouped) == [8, 23]


def test_an_undated_title_piece_with_no_words_is_held_nowhere() -> None:
    dated = _appointment(23, "Professor of Widgetry", "Norvale University", "2031", "present")
    grouped, _, _ = _run([_appointment(8, "Professor; --"), dated])
    assert _indexes(grouped) == [8, 23]

def test_an_undated_row_is_not_held_by_a_past_row() -> None:
    dated = _appointment(23, "Associate Professor of Widgetry", "Norvale University", "2031", "2035")
    grouped, _, _ = _run([_appointment(8, "Associate Professor"), dated])
    assert _indexes(grouped) == [8, 23]


@pytest.mark.parametrize("title", ["", " ; ", ";"])
def test_an_undated_row_with_no_title_stays_and_does_not_raise(title: str) -> None:
    dated = _appointment(23, "Associate Professor of Widgetry", "Norvale University", "2031", "present")
    grouped, decisions, _ = _run([_appointment(8, title, "Norvale University"), dated])
    assert _indexes(grouped) == [8, 23] and decisions == []


# Journal articles: one paper coded S1 in one list and S2 or S6 in another (#446,
# a partner reviewer's returned CV: one PMID printed in two bibliography lists).

def _paper(code: str, idx: int, pmid: str = "31234567", doi: str = "", **extra) -> dict:
    fields = {"authors": "Quenby A, Norvale B", "title": "Widget flux in quenby cells",
              "journal": "J Widget Res", "year": "2031", "pmid": pmid, "doi": doi}
    fields.update(extra)
    return _entry(code, idx, f"Quenby A, Norvale B. Widget flux in quenby cells. "
                             f"J Widget Res. 2031. {idx}", **fields)


@pytest.mark.parametrize("other_code", ["S2", "S6"])
def test_one_pmid_in_two_article_lists_keeps_the_fuller_copy(other_code: str) -> None:
    sparse = _paper("S1", 10)
    full = _paper(other_code, 50, volume="12", pages="1-9")
    grouped, decisions, dropped = _run([sparse, full])
    assert grouped["S1"] == [] and grouped[other_code] == [full]
    assert dropped == {id(sparse)}
    assert decisions[0]["metric"] == "record=paper_identifier"
    assert (decisions[0]["code"], decisions[0]["kept_code"]) == ("S1", other_code)


def test_one_doi_in_two_article_lists_drops_one_and_an_equal_pair_keeps_s1() -> None:
    first = _paper("S2", 10, pmid="", doi="https://doi.org/10.1234/WIDGET.5")
    second = _paper("S1", 50, pmid="", doi="10.1234/widget.5")
    grouped, _decisions, _ = _run([first, second])
    assert grouped["S1"] == [second] and grouped["S2"] == []


@pytest.mark.parametrize("other", [
    {"pmid": "39999999"},                                  # another PMID
    {"title": "Gizmo drift in barrow tissue"},             # another paper's title
    {"year": "2029"},                                      # another year
])
def test_article_copies_that_disagree_stay(other: dict) -> None:
    grouped, decisions, _ = _run([_paper("S1", 10), _paper("S2", 50, **other)])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_article_copies_with_no_pmid_or_doi_stay() -> None:
    grouped, decisions, _ = _run([_paper("S1", 10, pmid=""), _paper("S2", 50, pmid="")])
    assert _indexes(grouped) == [10, 50] and decisions == []


_WHOLE_CITATION = "Quenby A, Norvale B. Widget flux in quenby cells. J Widget Res Clin. 2031;12(1):1-9."


def _split_half(code: str, idx: int, text: str, citation: str = _WHOLE_CITATION, **fields) -> dict:
    """A stage-2 split half 5d completed into the whole citation (VGHNZD-07)."""
    return _entry(code, idx, text, formatted_citation=citation,
                  formatting_source="stage_5d_llm", **fields)


def test_a_split_citation_coded_in_two_lists_renders_once() -> None:
    """VGHNZD-07: 3b coded the head S2 and the tail S1, with no PMID or DOI;
    5d completed both into one citation, which printed in both lists."""
    head = _split_half("S2", 1654, "(47) Quenby A, Norvale B. Widget flux in quenby cells. J Widget Res",
                       title="Widget flux in quenby cells", journal="J Widget Res", year="2031",
                       authors="Quenby A, Norvale B")
    tail = _split_half("S1", 1655, "Clin 2031;12(1):1-9.", title="Widget flux in quenby cells.",
                       journal="Clin", year="2031", volume="12", pages="1-9",
                       authors="Clin")  # a split tail's misread author field
    grouped, decisions, _ = _run([head, tail])
    assert _indexes(grouped) == [1655]
    assert decisions[0]["metric"] == "record=paper_identifier"


def test_article_copies_with_different_citations_and_no_id_stay() -> None:
    first = _split_half("S1", 10, "Quenby A. Widget flux. 2031.", title="Widget flux")
    second = _split_half("S2", 50, "Quenby A. Gizmo drift. 2031.", title="Gizmo drift",
                         citation="Quenby A. Gizmo drift. J Widget Res. 2031.")
    grouped, decisions, _ = _run([first, second])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_a_title_less_note_under_the_papers_doi_stays() -> None:
    """web172: an "Editorial in <journal> DOI: ..." line coded S2 carries the
    DOI of the S1 paper it comments on; it is a note, not a second listing."""
    note = _entry("S2", 50, "Editorial in J Widget Res DOI: 10.1234/widget.5",
                  journal="J Widget Res", doi="10.1234/widget.5")
    grouped, decisions, _ = _run([_paper("S1", 10, doi="10.1234/widget.5"), note])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_a_titled_commentary_under_the_papers_doi_keeps_the_paper() -> None:
    """#446 review: an "Editorial: <the paper's title>" by another first
    author, listed S2 under the paper's DOI and with the longer text, must
    not drop the S1 paper."""
    paper = _paper("S1", 10, pmid="", doi="10.1234/widget.5")
    editorial = _entry("S2", 50, "Lee C. Editorial: Widget flux in quenby cells. J Widget Res. "
                                 "2031;12(1):1-9. doi:10.1234/widget.5. A commentary at length.",
                       authors="Lee C", title="Editorial: Widget flux in quenby cells",
                       journal="J Widget Res", year="2031", volume="12", pages="1-9",
                       doi="10.1234/widget.5")
    grouped, decisions, _ = _run([paper, editorial])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_part_one_and_part_two_under_one_doi_both_stay() -> None:
    first = _paper("S1", 10, pmid="", doi="10.1234/widget.5",
                   title="Widget flux in quenby cells: Part I")
    second = _paper("S2", 50, pmid="", doi="10.1234/widget.5",
                    title="Widget flux in quenby cells: Part II", volume="12", pages="1-9")
    grouped, decisions, _ = _run([first, second])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_a_copy_with_no_author_list_still_pairs_on_its_pmid() -> None:
    """No first author is not another first author."""
    sparse = _paper("S1", 10, authors="")
    grouped, _decisions, _ = _run([sparse, _paper("S2", 50, volume="12", pages="1-9")])
    assert _indexes(grouped) == [50]


def test_a_paper_in_a_non_article_list_is_not_paired() -> None:
    """An abstract (S8) of the paper keeps its own listing: only S1/S2/S6 pair."""
    grouped, decisions, _ = _run([_paper("S1", 10), _paper("S8", 50)])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_a_same_list_pair_is_left_to_the_group_rule() -> None:
    grouped, decisions, _ = _run([_paper("S1", 10), _paper("S1", 50)])
    assert _indexes(grouped) == [10, 50] and decisions == []


@pytest.mark.parametrize("exempt", [{"in_press_superseded": True},
                                    {FANNED_OUT_FROM: {"key": "k", "count": 2}}])
def test_a_superseded_or_fanned_out_article_is_never_dropped(exempt: dict) -> None:
    sparse = {**_paper("S1", 10), **exempt}
    grouped, decisions, _ = _run([sparse, _paper("S2", 50, volume="12", pages="1-9")])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_the_article_codes_are_stage_5s() -> None:
    assert frozenset(PUBLISHED_ARTICLE_CODES) == STAGE5_ARTICLE_CODES


def test_stage6_dedup_runs_the_record_rules_and_records_the_drop() -> None:
    """The wire: `_dedup_grouped_entries` drops the cross-code grant copy and
    writes its decision for the sidecar."""
    gen = WCMTemplateGenerator(verbose=False)
    sparse, full = _grant("M2A", 10), _grant("M2B", 50, total_funding="$100,000", percent_effort="5%")
    grouped, pre_dedup, decisions = gen._dedup_grouped_entries(
        gen._group_entries_by_code([sparse, full]))
    assert [e["element_idx_start"] for e in grouped.get("M2A", []) + grouped.get("M2B", [])] == [50]
    assert any(d["metric"] == "record=grant_family" for d in decisions)
    assert any(e["element_idx_start"] == 10 for group in pre_dedup.values() for e in group)


def test_stage6_dedup_drops_a_paper_listed_in_two_article_lists() -> None:
    """The wire for #446: one PMID under S1 and S2 renders once."""
    gen = WCMTemplateGenerator(verbose=False)
    sparse, full = _paper("S1", 10), _paper("S2", 50, volume="12", pages="1-9")
    grouped, _pre_dedup, decisions = gen._dedup_grouped_entries(
        gen._group_entries_by_code([sparse, full]))
    assert [e["element_idx_start"] for e in grouped.get("S1", []) + grouped.get("S2", [])] == [50]
    assert any(d["metric"] == "record=paper_identifier" for d in decisions)


def test_an_entry_the_repair_keeps_survives_dedup() -> None:
    """The wire: an entry flagged `repair_keep` prints although dedup finds it
    a copy, in its own place, and its decision is gone; every decision that
    stands names both entries."""
    gen = WCMTemplateGenerator(verbose=False)
    first, second, full = _grant("M2A", 10), _grant("M2A", 11), _grant("M2B", 50, total_funding="$100,000")
    _, _, unflagged = gen._dedup_grouped_entries(gen._group_entries_by_code(copy.deepcopy([first, second, full])))
    assert {(d["dropped_idx"], d["kept_idx"]) for d in unflagged} == {("10", "50"), ("11", "50")}

    first["repair_keep"] = True
    grouped, _, decisions = gen._dedup_grouped_entries(gen._group_entries_by_code([first, second, full]))
    assert sorted(e["element_idx_start"] for group in grouped.values() for e in group) == [10, 50]
    assert [d["dropped_idx"] for d in decisions] == ["11"]


def test_a_misspelled_title_in_two_article_lists_pairs_on_its_pmcid() -> None:
    """#446 (LFFKVV, SLIMGK-04 across lists): the copies share only a PMCID,
    and one title word is one slip off its twin."""
    first = _paper("S1", 10, pmid="", pmcid="PMC4012345", title="Rotor mechanism of quenby widgets")
    second = _paper("S2", 50, pmid="", pmcid="PMC4012345", title="Rotor mechanisms of quenby widgets",
                    volume="12", pages="1-9")
    grouped, decisions, _ = _run([first, second])
    assert _indexes(grouped) == [50]
    assert decisions[0]["metric"] == "record=paper_identifier"


_ROTOR = "Rotor mechanism of quenby widgets"


@pytest.mark.parametrize("first, second", [
    ({"title": _ROTOR + ", Pt 1"}, {"title": _ROTOR + ", Pt 2"}),  # two parts
    ({}, {"authors": "Pike S"}),                                    # another first author
    ({}, {"title": "Rotor machinery of quenby widgets"}),           # another word, not a slip
])
def test_article_copies_under_one_pmcid_that_disagree_stay(first: dict, second: dict) -> None:
    fields = {"pmid": "", "pmcid": "PMC4012345", "title": _ROTOR}
    grouped, decisions, _ = _run([_paper("S1", 10, **{**fields, **first}),
                                  _paper("S2", 50, **{**fields, **second})])
    assert _indexes(grouped) == [10, 50] and decisions == []


# #446: one paper under two bibliography codes that are not both article lists.
# A stage-2 split whose halves 5d completed into one citation (VGHNZD-07), or
# one article listed again under Chapters (RLADNC).

@pytest.mark.parametrize("head_code, tail_code", [("S9", "S5"), ("S7", "S8"), ("S3", "S9"),
                                                  ("S9", "S1")])  # a citation pair: source order
def test_a_split_citation_under_two_other_codes_renders_once(head_code: str, tail_code: str) -> None:
    head = _split_half(head_code, 1915, "Quenby A, Norvale B. Widget flux in quenby cells. J Widget",
                       title="Widget flux in quenby cells", authors="Quenby A, Norvale B")
    tail = _split_half(tail_code, 1916, "Res Clin 2031;12(1):1-9.", title="Res Clin",
                       volume="12", pages="1-9", year="2031", authors="Clin")
    grouped, decisions, dropped = _run([tail, head])
    assert _indexes(grouped) == [1915]                    # the copy the CV lists first
    assert dropped == {id(tail)}
    assert decisions[0]["metric"] == "record=cross_code_twin"
    assert (decisions[0]["code"], decisions[0]["kept_code"]) == (tail_code, head_code)


def test_one_pmid_under_reviews_and_chapters_keeps_the_review() -> None:
    """RLADNC: one article under Reviews (S2) and again under Chapters (S4).
    The article-list copy is kept although the chapter copy comes first and
    is the fuller one."""
    chapter = _paper("S4", 10, volume="12", pages="1-9", issue="3")
    review = _paper("S2", 50)
    grouped, decisions, dropped = _run([review, chapter])
    assert _indexes(grouped) == [50] and dropped == {id(chapter)}
    assert (decisions[0]["metric"], decisions[0]["code"], decisions[0]["kept_code"]) == (
        "record=cross_code_twin", "S4", "S2")


@pytest.mark.parametrize("first_idx, second_idx, kept", [
    (10, 50, 10),         # neither copy in an article list: the first in source order
    (50, 10, 10),
    ("10.2", "9.1", "9.1"),   # table-row indexes order as numbers, not as text
])
def test_a_book_and_a_chapter_under_one_doi_keep_the_first_listed(first_idx, second_idx, kept) -> None:
    first = _paper("S3", first_idx, pmid="", doi="10.1234/widget.5", volume="12", pages="1-9")
    second = _paper("S4", second_idx, pmid="", doi="10.1234/widget.5")
    grouped, _decisions, _ = _run([first, second])
    assert [e["element_idx_start"] for group in grouped.values() for e in group] == [kept]


@pytest.mark.parametrize("sparse_first", [True, False])
def test_twins_at_one_index_keep_the_fuller_copy_and_an_equal_pair_keeps_the_first(
        sparse_first: bool) -> None:
    sparse, full = _paper("S3", 10), _paper("S5", 10, volume="12", pages="1-9")
    grouped, _decisions, _ = _run([sparse, full] if sparse_first else [full, sparse])
    assert grouped["S3"] == [] and grouped["S5"] == [full]
    grouped, _decisions, _ = _run([_paper("S5", 10), _paper("S3", 10)])
    assert grouped["S3"] and not grouped["S5"]           # S3 listed first in TWIN_CODES


@pytest.mark.parametrize("code", ["S7", "S8", "S9"])
def test_an_abstract_or_media_piece_carrying_its_papers_pmid_stays(code: str) -> None:
    """web056: an abstract under its paper's PMID is a record of its own."""
    grouped, decisions, _ = _run([_paper("S1", 10), _paper(code, 50, doi="10.1234/widget.5",
                                                             pmcid="PMC4012345")])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_a_researcher_profile_line_never_pairs() -> None:
    """S0 is the profile list, not a citation: its citation never pairs."""
    profile = _split_half("S0", 10, "Widget flux in quenby cells", title="Widget flux in quenby cells")
    paper = _split_half("S5", 50, "Widget flux in quenby cells", title="Widget flux in quenby cells")
    grouped, decisions, _ = _run([profile, paper])
    assert _indexes(grouped) == [10, 50] and decisions == []


_PART = "Widget flux in quenby cells: Part "


@pytest.mark.parametrize("first, second", [
    ({}, {"authors": "Lee C, Norvale B"}),                  # another first author
    ({"title": _PART + "I"}, {"title": _PART + "II"}),      # another part
    ({}, {"title": "Gizmo drift in barrow tissue"}),        # another paper
    ({}, {"year": "2032"}),                                 # another year
    ({}, {"pmid": "39999999"}),                             # another PMID under the DOI
    ({}, {"title": ""}),                                    # no title: a note on the paper
])
def test_twins_that_disagree_stay(first: dict, second: dict) -> None:
    grouped, decisions, _ = _run([_paper("S2", 10, doi="10.1234/widget.5", **first),
                                  _paper("S4", 50, doi="10.1234/widget.5", **second)])
    assert _indexes(grouped) == [10, 50] and decisions == []


@pytest.mark.parametrize("exempt", [{"in_press_superseded": True},
                                    {FANNED_OUT_FROM: {"key": "k", "count": 2}}])
def test_a_superseded_or_fanned_out_twin_is_never_dropped(exempt: dict) -> None:
    chapter = {**_paper("S4", 10), **exempt}
    grouped, decisions, _ = _run([chapter, _paper("S2", 50)])
    assert _indexes(grouped) == [10, 50] and decisions == []


def test_a_copy_an_article_rule_dropped_is_not_paired_again() -> None:
    """The S1 copy goes to the fuller S2 one (paper_identifier); the S4 copy
    then goes to the S2 copy, and the S1 copy is neither dropped twice nor
    keeps the S4 one."""
    sparse, full, chapter = _paper("S1", 10), _paper("S2", 50, volume="12"), _paper("S4", 5)
    grouped, decisions, _ = _run([sparse, full, chapter])
    assert _indexes(grouped) == [50]
    assert [(d["metric"], d["code"], d["kept_code"]) for d in decisions] == [
        ("record=paper_identifier", "S1", "S2"), ("record=cross_code_twin", "S4", "S2")]


def test_a_chain_of_twins_keeps_the_first_listed_copy() -> None:
    """The chapter shares a PMID with the book and a DOI with the report,
    which share nothing: pairs are judged in listing order, so the book goes
    to the chapter and the chapter to the report."""
    book = _paper("S3", 30, doi="")
    chapter = _paper("S4", 20, doi="10.1234/widget.5")
    report = _paper("S5", 10, pmid="", doi="10.1234/widget.5")
    grouped, decisions, _ = _run([book, chapter, report])
    assert _indexes(grouped) == [10]
    assert [(d["code"], d["kept_code"]) for d in decisions] == [("S3", "S4"), ("S4", "S5")]


def test_three_copies_under_one_pmid_drop_each_copy_once() -> None:
    grouped, decisions, _ = _run([_paper("S3", 30), _paper("S4", 20), _paper("S5", 10)])
    assert _indexes(grouped) == [10]
    assert [(d["code"], d["kept_code"]) for d in decisions] == [("S3", "S4"), ("S4", "S5")]


def test_a_copy_already_dropped_is_not_dropped_again() -> None:
    """The report shares a PMID with the book and a DOI with the chapter,
    which share nothing. It goes to the book; the chapter, listed after the
    book, does not drop it a second time."""
    book = _paper("S3", 10, doi="")
    chapter = _paper("S4", 5, pmid="", doi="10.1234/widget.5")
    report = _paper("S5", 30, doi="10.1234/widget.5")
    grouped, decisions, _ = _run([book, chapter, report])
    assert _indexes(grouped) == [5, 10]
    assert [(d["code"], d["kept_code"]) for d in decisions] == [("S5", "S3")]


def test_co_first_authors_listed_the_other_way_round_stay_across_lists() -> None:
    """`_lists_disagree` reads the first author's first word across lists,
    stricter than `dedup._citations_conflict` (#446 review)."""
    first = _paper("S1", 10)
    second = _paper("S2", 50, authors="Norvale B, Quenby A", volume="12")
    grouped, decisions, _ = _run([first, second])
    assert _indexes(grouped) == [10, 50] and decisions == []


# #446 review (YME2VA 828/602): copies whose PMCIDs both exist and differ are
# two records, like two PMIDs, in two lists too.

@pytest.mark.parametrize("codes", [("S1", "S2"), ("S2", "S4")])
@pytest.mark.parametrize("second_pmcid, one_paper", [("PMC4099999", False), ("PMC4012345", True),
                                                     ("", True)])
def test_copies_in_two_lists_with_two_pmcids_stay(codes: tuple, second_pmcid: str,
                                                  one_paper: bool) -> None:
    first = _paper(codes[0], 10, doi="10.1234/widget.5", pmcid="PMC4012345")
    second = _paper(codes[1], 50, doi="10.1234/widget.5", pmcid=second_pmcid, volume="12")
    grouped, decisions, _ = _run([first, second])
    assert len(_indexes(grouped)) == (1 if one_paper else 2)
    assert len(decisions) == (1 if one_paper else 0)


# #446 review (GLC5JG 577/578): a pair only shape A or B makes keeps both
# copies when the copy it would drop prints a year, or a month, that the kept
# copy's row does not print.

def _dated_typo(code: str, idx: int, date: str) -> dict:
    """A CV line with a misspelled title, whose 5d citation prints `date`."""
    citation = f"Quenby A, Norvale B. Widget flux in quneby cells. J Widget Res. {date};12(3):E2."
    return _split_half(code, idx, citation, citation=citation, title="Widget flux in quneby cells",
                       authors="Quenby A, Norvale B", journal="J Widget Res", year="2031",
                       pmid="31234567")


def _pubmed_fragment(code: str, idx: int, year: str) -> dict:
    """A PMID-only stage-2 fragment PubMed completed: it prints PubMed's title
    and the year stage 4 read off the fragment."""
    fragment = _entry(code, idx, "PMID 31234567", pmid="31234567", authors="Quenby A, Norvale B",
                      journal="J Widget Res", volume="12", issue="3", pages="E2", year=year)
    fragment["enrichment_status"] = "enriched"
    fragment["enrichment_data"] = {"pubmed_title": "Widget flux in quenby cells."}
    return fragment


@pytest.mark.parametrize("fragment_year, one_paper", [
    ("", False),          # GLC5JG 577: the year and month print only in the typo copy
    ("2031", False),      # the month alone
    ("2031 Mar", True),   # the kept row prints the same date
])
def test_a_slip_pair_in_two_article_lists_keeps_a_date_only_the_dropped_copy_prints(
        fragment_year: str, one_paper: bool) -> None:
    grouped, decisions, _ = _run([_dated_typo("S2", 577, "2031 Mar"),
                                  _pubmed_fragment("S1", 578, fragment_year)])
    assert _indexes(grouped) == ([578] if one_paper else [577, 578])
    assert [d["metric"] for d in decisions] == (["record=paper_identifier"] if one_paper else [])


def test_an_article_pair_dev_makes_still_drops_a_date_only_the_dropped_copy_prints() -> None:
    """The titles agree with no slip forgiven: dev's PMID pair, left as it was."""
    typo = _dated_typo("S2", 577, "2031 Mar")
    typo["extracted_fields"]["title"] = "Widget flux in quenby cells"
    grouped, decisions, _ = _run([typo, _pubmed_fragment("S1", 578, "")])
    assert _indexes(grouped) == [578]
    assert decisions[0]["metric"] == "record=paper_identifier"


@pytest.mark.parametrize("review_year, one_paper", [("", False), ("2031", True)])
def test_a_twin_keeps_both_when_the_dropped_copy_alone_prints_a_year(
        review_year: str, one_paper: bool) -> None:
    """RLADNC's shape: the chapter copy goes to the review only when the
    review's row prints the chapter's year too."""
    chapter = _paper("S4", 10, volume="12", pages="1-9")
    review = _paper("S2", 50, year=review_year)
    grouped, decisions, _ = _run([review, chapter])
    assert _indexes(grouped) == ([50] if one_paper else [10, 50])
    assert [d["metric"] for d in decisions] == (["record=cross_code_twin"] if one_paper else [])


def test_a_split_twin_whose_kept_half_prints_the_date_in_its_citation_drops() -> None:
    """VGHNZD-07 1915/1916: the kept head stores no year; its 5d citation
    prints the tail's "Nov." date, so the drop loses nothing."""
    citation = "Quenby A, Norvale B. Widget flux in quenby cells. Quenby Newsletter. 2031 Nov."
    head = _split_half("S9", 1915, "(25) Quenby A, Norvale B. Widget flux in quenby cells.",
                       citation=citation, title="Widget flux in quenby cells",
                       authors="Quenby A, Norvale B")
    tail = _split_half("S5", 1916, "Quenby Newsletter, November 2031.", citation=citation,
                       title="Widget flux in quenby cells", year="2031-11")
    grouped, decisions, _ = _run([tail, head])
    assert _indexes(grouped) == [1915]
    assert decisions[0]["metric"] == "record=cross_code_twin"


def test_the_twin_codes_are_the_bibliography_lists_but_the_profile() -> None:
    assert TWIN_CODES == ("S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9")


def test_stage6_dedup_drops_a_split_citation_under_two_other_codes() -> None:
    """The wire: `_dedup_grouped_entries` keeps one copy of an S9/S5 split
    pair and writes its decision for the sidecar."""
    gen = WCMTemplateGenerator(verbose=False)
    head = _split_half("S9", 1915, "Quenby A, Norvale B. Widget flux in quenby cells. J Widget",
                       title="Widget flux in quenby cells", authors="Quenby A, Norvale B")
    tail = _split_half("S5", 1916, "Res Clin 2031;12(1):1-9.", title="Res Clin", volume="12",
                       pages="1-9", year="2031", authors="Clin")
    grouped, _pre_dedup, decisions = gen._dedup_grouped_entries(
        gen._group_entries_by_code([head, tail]))
    rendered = [e["element_idx_start"] for code in ("S5", "S9") for e in grouped.get(code, [])]
    assert rendered == [1915]
    assert any(d["metric"] == "record=cross_code_twin" for d in decisions)


# #666 (RSRRUF 28): stage 4 fanned one residency line out into one record per
# role it lists; the roles tell them apart.

@pytest.mark.parametrize("roles, kept", [
    (("Chief Resident", "Founder, Widget Society Student Chapter"), [26, 34]),
    (("Chief Resident", "Chief Resident"), [26]),          # the same role: one record
    (("Chief Resident", None), [26]),                      # one names no role: no evidence
])
def test_training_records_naming_different_roles_stay(roles, kept) -> None:
    first = _training(26, "Diagnostic Widget Imaging", "Norvale University")
    second = _training(34, "Diagnostic Widget Imaging", "Norvale University")
    first["extracted_fields"]["role"], second["extracted_fields"]["role"] = roles
    grouped, _, _ = _run([first, second])
    assert _indexes(grouped) == kept


# Unit E: the CV's title renders, but dedup across lists still reads PubMed's.

def _enriched_article(code: str, idx: int, cv_title: str,
                      pubmed_title: str = "Widget flux in quenby cells.") -> dict:
    entry = _entry(code, idx, f"Quenby A. {cv_title}. J Widget Res. 2031;12:E2.", title=cv_title,
                   authors="Quenby A", journal="J Widget Res", year="2031", pmid="31234567")
    entry["enrichment_status"] = "enriched"
    entry["enrichment_data"] = {"pubmed_title": pubmed_title}
    return entry


@pytest.mark.parametrize("numbered", [0, 1])
def test_two_lists_read_part_numbers_off_the_pubmed_title(numbered: int) -> None:
    """Only one CV title numbers a part and PubMed's names none: one paper,
    whichever copy it is (a title naming no part says nothing about it)."""
    title = "Widget care across seven northern toy ages in winter clinics"
    titles = [title, title]
    titles[numbered] += ", part I"
    grouped, _, _ = _run([_enriched_article("S1", 1, titles[0], title + "."),
                          _enriched_article("S2", 2, titles[1], title + ".")])
    assert len(_indexes(grouped)) == 1


@pytest.mark.parametrize("untitled_code", ["S1", "S2"])
def test_two_lists_pair_a_copy_titled_only_by_pubmed(untitled_code: str) -> None:
    """A copy whose line prints no title or identifier renders none, but
    PubMed's title still names it for dedup, in either list."""
    titled_code = "S2" if untitled_code == "S1" else "S1"
    grouped, _, _ = _run([_enriched_article(titled_code, 1, "Widget flux in quenby cells"),
                          _enriched_article(untitled_code, 2, "")])
    assert len(_indexes(grouped)) == 1


def test_a_year_only_the_cv_title_prints_keeps_both_copies() -> None:
    """Unit E: the row prints the CV's own title, so a year inside it is a
    date the row prints and its PubMed-titled twin does not; dropping the
    copy would lose it (`_drops_a_printed_date`). Dev printed PubMed's title
    and dropped it."""
    grouped, _, _ = _run([_enriched_article("S1", 1, "Widget flux in quenby cells"),
                          _enriched_article("S3", 2, "Widget flux in quenby cells, 2029")])
    assert _indexes(grouped) == [1, 2]
