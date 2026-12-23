"""The corrections the automatic repair may make, and the checks each has to
pass first (`repair/entry_ops.py`)."""
import copy

import pytest

from unified_pipeline.repair.entry_ops import (
    CvFacts,
    Dropped,
    WorkingCopy,
    apply_guarded,
    finding_ids,
    label_over,
    public,
    unit,
)
from unified_pipeline.repair.facts import Source
from unified_pipeline.stage6.dedup import REPAIR_KEEP_KEY


def _entry(idx, fields, text="Example Award, 05/21", code="H"):
    return {"element_idx_start": idx, "taxonomy_code": code, "text": text, "extracted_fields": fields}


def _facts(markdown, headings=(), template=()):
    return CvFacts(Source(markdown), frozenset(headings), frozenset(template))


def _run(entries, ops, facts, summary="", dropped=(), again=False):
    return apply_guarded(WorkingCopy({"entries": entries}, summary, list(dropped)), ops, facts, again)


def _set(entry, field, value, **more):
    return {"op": "set_field", "entry": entry, "field": f"extracted_fields.{field}", "value": value, **more}


AWARDS = [_entry(1, {"award_name": "Example Award", "date": "2020"}),
          _entry(2, {"award_name": "Other prize", "date": "1999"}, "Other prize 1999")]
FACTS = _facts("Example Award, 05/21\nOther prize 1999\nNothing else", headings=["HONORS"])


def test_a_value_the_source_states_is_set_and_the_input_is_left_alone():
    before = copy.deepcopy(AWARDS)
    work, done, refused = _run(AWARDS, [_set(1, "date", "05/2021", finding="F1")], FACTS)
    assert work.entries[0]["extracted_fields"]["date"] == "05/2021" and len(done) == 1 and not refused
    assert before == AWARDS


@pytest.mark.parametrize("op, why", [
    (_set(1, "date", "2031"), "not stated in the source"),
    (_set(2, "date", None), "states the value being cleared"),
    (_set(1, "shoe_size", "1999"), "no renderer would print it"),
    (_set(9, "date", "1999"), "no entries have that idx"),
    ({"op": "set_code", "entry": 1, "code": "T"}, "Appendix"),
    ({"op": "set_code", "entry": 1, "code": "Z9"}, "unknown taxonomy code"),
    ({"op": "set_code", "entry": 1, "code": "S5", "fields": {"title": "Nothing else"}}, "drop facts"),
    ({"op": "set_hierarchy", "entry": 1, "hierarchy": ["INVENTED"]}, "heading not in the CV"),
    ({"op": "delete_entry", "entry": 2}, "missing key"),
    ({"op": "delete_entry", "entry": 2, "duplicate_of": 1}, "does not state"),
    ({"op": "delete_entry", "entry": 2, "duplicate_of": 2}, "the entry itself"),
    ({"op": "keep_entry", "entry": 2}, "does not drop"),
    ({"op": "cut_summary", "text": "I lead C."}, "not a passage"),
    ({"op": "drop_table", "entry": 1}, "unknown op"),
    ({"op": "set_field", "entry": 1, "field": "element_idx_start", "value": "1999"}, "cannot be set"),
    ({"op": ["set_field"], "entry": 1}, "malformed"),
])
def test_an_operation_that_may_not_run_changes_nothing(op, why):
    work, done, refused = _run(AWARDS, [op], FACTS, summary="I study A.")
    assert work.entries == AWARDS and not done and why in refused[0].reason


def test_flags_and_junk_in_an_answer_are_no_operations():
    assert _run(AWARDS, [{"op": "flag", "why": "x"}, "text", 3], FACTS)[1:] == ([], [])


def test_a_passage_is_cut_from_the_summary():
    work, _, _ = _run([], [{"op": "cut_summary", "text": "I lead B."}], FACTS, summary="I study A. I lead B.")
    assert work.summary == "I study A."


def test_an_id_two_entries_share_names_neither():
    same = [_entry(70, {"award_name": "x"}), _entry(70, {"award_name": "x"}), _entry(71, {"award_name": "x"})]
    _, done, refused = _run(same, [_set(71, "award_name", "Example Award"), _set(70, "award_name", "Example Award")],
                            FACTS)
    assert [op["entry"] for op in done] == [71] and "2 entries" in refused[0].reason


def test_the_scalar_fields_and_the_last_record_stay_equal():
    facts = _facts("Rome\nOslo")
    one = [_entry(1, {"location": "Rome", "date": "1", "stage4_records": [{"location": "Rome"}]})]
    work, _, _ = _run(one, [_set(1, "stage4_records[0].location", "Oslo")], facts)
    assert work.entries[0]["extracted_fields"] == {"location": "Oslo", "date": "1"}
    two = [_entry(1, {"location": "Rome", "stage4_records": [{"location": "Rome"}, {"location": "Rome"}]})]
    work, _, _ = _run(two, [_set(1, "location", "Oslo")], facts)
    assert [r["location"] for r in work.entries[0]["extracted_fields"]["stage4_records"]] == ["Rome", "Oslo"]


def _add(name, **more):
    return {"op": "add_entry", "after": 1, "clone_from": 1, "as": name, "text": "Example Award",
            "fields": {"award_name": "Example Award"}, **more}


def test_an_added_entry_keeps_its_id_when_an_earlier_one_is_left_out():
    start = [_entry(1, {"award_name": "x"})]
    _, done, _ = _run(start, [_add("a"), _add("b"), _set("b", "date", "05/2021")], FACTS)
    assert [unit(op) for op in done] == ["2", "3", "3"]
    work, _, refused = _run(start, copy.deepcopy(done[1:]), FACTS, again=True)
    assert not refused and [e["element_idx_start"] for e in work.entries] == [1, 3]
    assert work.entries[1]["extracted_fields"]["date"] == "05/2021"
    assert "_idx" not in public(done[0])


def test_a_dropped_entry_is_kept_only_when_it_says_more_than_the_kept_one():
    dropped = [Dropped("2", "H", "Talk #2", "1", "Talk #1"), Dropped("1", "H", "Talk one", "2", "Talk one, 1")]
    work, done, refused = _run(AWARDS, [{"op": "keep_entry", "entry": 2}, {"op": "keep_entry", "entry": 1}],
                               FACTS, dropped=dropped)
    assert len(done) == 1 and work.entries[1][REPAIR_KEEP_KEY] and "says exactly" in refused[0].reason


RED = _entry(2, {"award_name": "Red prize", "date": "2001"}, "Red prize | 2001")
BLUE = _entry(3, {"award_name": "Blue prize", "date": "2002"}, "Blue prize | 2002")
FUSED = _entry(1, {"award_name": "Red prize\nBlue prize", "date": "2001"}, "Red prize\nBlue prize | 2001\n2002")
PRIZES = _facts("| Red prize<br>Blue prize | 2001<br>2002 |")


@pytest.mark.parametrize("named, deleted", [(2, False), ([2], False), ([2, 1], False), ([2, 3], True)])
def test_a_fused_entry_goes_only_when_the_named_ones_hold_all_of_it(named, deleted):
    work, _, _ = _run([FUSED, RED, BLUE], [{"op": "delete_entry", "entry": 1, "duplicate_of": named}], PRIZES)
    assert (len(work.entries) == 2) is deleted


def test_a_true_record_is_not_a_copy_because_others_hold_its_words():
    talks = [_entry(1, {"title": "Talk one", "location": "Boston"}, "Talk one | Boston"),
             _entry(2, {"title": "Talk one", "location": "Rome"}, "Talk one | Rome"),
             _entry(3, {"title": "Talk two", "location": "Boston"}, "Talk two | Boston")]
    facts = _facts("| Talk one | Boston |\n| Talk one | Rome |\n| Talk two | Boston |")
    _, _, refused = _run(talks, [{"op": "delete_entry", "entry": 1, "duplicate_of": [2, 3]}], facts)
    assert "no named entry states" in refused[0].reason


COMMITTEES = ("State University\tDept. of Botany: Climate Committee (Chair 2006); Budget Committee (2007)"
              "\tDates: Seed Panel 2010\tUniversity-wide: Health Committee (2009)")


@pytest.mark.parametrize("piece, label", [("Budget Committee (2007)", "Dept. of Botany"), ("Seed Panel 2010", None),
                                          ("Health Committee", "University-wide")])
def test_the_unit_over_a_part_of_a_fused_record(piece, label):
    assert label_over(COMMITTEES, piece) == label


def test_a_record_split_off_keeps_the_unit_that_stood_over_it():
    fused = [_entry(1, {"committee_name": "x", "start_date": "2006"}, COMMITTEES, code="P")]
    work, _, refused = _run(fused, [{"op": "add_entry", "after": 1, "clone_from": 1, "text": "Budget Committee (2007)",
                                     "fields": {"committee_name": "Budget Committee", "start_date": "2007"}}],
                            _facts(COMMITTEES.replace("\t", " ")))
    assert not refused
    assert work.entries[1]["extracted_fields"]["committee_name"] == "Dept. of Botany: Budget Committee"


def test_operations_name_their_findings():
    assert finding_ids([{"finding": "F1"}, {"finding": "F2, F3"}, {"op": "flag", "why": "as F4 says"}]) == {
        "F1", "F2", "F3"}
