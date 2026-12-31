"""What a corrected render lost or moved (`repair/render_checks.py`)."""
from unified_pipeline.repair.entry_ops import WorkingCopy
from unified_pipeline.repair.render_checks import (
    lost_facts,
    lost_lines,
    misplaced,
    not_printed,
    perhaps_idle,
    split_losses,
)

NO_LABELS = frozenset()
SUMMARY_CUT = [{"op": "cut_summary", "text": "I lead a big team."}]


def _cv(*entries, summary=""):
    return WorkingCopy({"entries": [{"element_idx_start": idx, "taxonomy_code": "H", "text": text,
                                     "extracted_fields": fields} for idx, text, fields in entries]}, summary)


def test_a_line_is_lost_unless_a_correction_took_it_out():
    before = "I study heart valves. I lead a big team."
    assert not lost_lines(before, "I study heart valves.", _cv(), SUMMARY_CUT, NO_LABELS)
    assert lost_lines(before, "Nothing", _cv(), SUMMARY_CUT, NO_LABELS)


TALK = _cv((1, "Talk alpha beta gamma, 3 May 2019. Audience: surgery faculty",
            {"award_name": "Talk alpha beta", "date": "2019"}))
PRINTED = "2019 - Talk alpha beta gamma, 3 May (surgery faculty)"
RECODED = [{"op": "set_code", "entry": 1}]


def _lost(before, after, cv=TALK, ops=RECODED):
    return lost_facts(before, after, cv, cv, ops, NO_LABELS)


def test_a_record_that_prints_less_than_its_source_is_reported():
    assert _lost(PRINTED, "Talk alpha beta gamma")["1"].serious
    assert _lost(PRINTED, f"~~{PRINTED}~~")["1"].serious  # struck through is not printed
    assert not _lost(PRINTED, PRINTED + " moved")


def test_another_records_year_does_not_stand_in_for_a_lost_one():
    two = _cv((1, "Talk alpha beta 2019", {"award_name": "Talk alpha beta", "date": "2019"}),
              (2, "Talk delta epsilon 2019", {"award_name": "Talk delta epsilon", "date": "2019"}))
    assert _lost("2019 - Talk alpha beta", "Talk alpha beta\n2019 - Talk delta epsilon", two)["1"].serious


HEADINGS = frozenset({"honorsandawards", "teachingawards", "HONORS AND AWARDS", "TEACHING AWARDS"})


def _prize(name, body=None):
    return _cv((1, "1995 Rose Prize, Milan, Italy", {"award_name": name, "granting_body": body, "date": "1995"}))


def _set(field, value):
    return [{"op": "set_field", "entry": 1, "field": f"extracted_fields.{field}", "value": value}]


def test_a_value_that_spills_into_another_column_is_astray():
    before = "## HONORS AND AWARDS\n| Rose Prize |  | 1995 |"
    name = "Rose Prize, Milan, Italy"
    astray = misplaced(before, "## HONORS AND AWARDS\n| Rose Prize, Milan | Italy | 1995 |", _prize("Rose Prize"),
                       _prize(name), _set("award_name", name), HEADINGS)
    assert "column" in astray["1"]
    assert not misplaced(before, "## HONORS AND AWARDS\n| Rose Prize | Italy | 1995 |", _prize("Rose Prize"),
                         _prize("Rose Prize", "Italy"), _set("granting_body", "Italy"), HEADINGS)


def test_a_corrected_value_that_does_not_print_is_reported():
    assert not_printed("Rose Prize 1995", _set("granting_body", "Milan"))
    assert not not_printed("Rose Prize 1995 Milan", _set("granting_body", "Milan"))


def test_a_list_item_that_only_got_another_number_is_not_lost():
    before, after = "4. About twenty hours\n5. Eight hours weekly", "4. Eight hours weekly"
    assert lost_lines(before, after, WorkingCopy({"entries": []}), [], ()) == ["About twenty hours"]


def test_only_a_deletion_explains_the_loss_of_the_entry_it_names():
    entries = [{"element_idx_start": 1, "text": "Red prize 2001"}, {"element_idx_start": 2, "text": "Blue prize 2002"}]
    op = {"op": "set_field", "entry": 1, "field": "text", "value": "x", "duplicate_of": 2}
    lost = lost_lines("Blue prize 2002", "", WorkingCopy({"entries": entries}), [op], ())
    assert lost == ["Blue prize 2002"]
    assert lost_lines("Blue prize 2002", "", WorkingCopy({"entries": entries}), [{**op, "op": "delete_entry"}], ()) == []


# --- a surname, a shared employer, a correction nobody sees -------------------------------

def _paper(citation, code="S7"):
    cv = _cv((1, "Roe, J., Example Marsh, F. (in preparation). A study of valves.", {"formatted_citation": citation}))
    cv.entries[0]["taxonomy_code"] = code
    return cv


def test_a_lost_surname_is_serious_and_another_lost_word_is_not():
    printed = "Roe J, Example Marsh F. A study of valves."
    garbled = "Roe J, Marsh E F. A study of valves."
    clear = [{"op": "clear_formatted", "entry": 1}]
    assert _lost(printed, garbled, _paper(printed), clear)["1"].serious
    assert not _lost(printed, garbled, _paper(printed, code="H"), clear)["1"].serious
    assert not _lost(printed, "Roe J, Example Marsh F. A study of.", _paper(printed), clear)["1"].serious


EMPLOYER = "Example University, Sample College of Medicine"


def _jobs(*jobs):
    records = [{"title": title, "institution": place} for title, place in jobs]
    fields = {**records[-1], "stage4_records": records} if len(records) > 1 else records[0]
    return _cv((1, "Assistant Professor, Department of Hearts\tStaff Physician\t" + EMPLOYER, fields))


STACKED = _jobs(("Assistant Professor", f"Department of Hearts, {EMPLOYER}"), ("Staff Physician", EMPLOYER))
TAKEN_APART = [{"op": "set_field", "entry": 1, "field": "extracted_fields.stage4_records", "finding": "F1"}]


def test_moving_one_of_two_stacked_jobs_leaves_the_other_its_employer():
    alone = _jobs(("Assistant Professor", "Department of Hearts"))
    about_the_other = {"F1": f"Staff Physician {EMPLOYER}"}
    assert {"example", "university"} <= split_losses(STACKED, alone, TAKEN_APART, about_the_other)["1"]
    kept = _jobs(("Assistant Professor", f"Department of Hearts, {EMPLOYER}"))
    assert not split_losses(STACKED, kept, TAKEN_APART, about_the_other)
    # A finding about this very row may shorten it, and one record shares nothing.
    assert not split_losses(STACKED, alone, TAKEN_APART, {"F1": "Assistant Professor, Department of Hearts"})
    assert not split_losses(kept, alone, TAKEN_APART, about_the_other)


def test_a_committee_name_moved_to_the_blank_record_it_belongs_to_is_not_lost():
    def cv(lead_place, next_place):
        records = [{"leadership_role": "Member", "institution": "Example Lantern Committee"},
                   {"leadership_role": "Lead", "institution": lead_place}]
        text = "Member, Example Lantern Committee\nSample Bunting Committee\nMarsh Hearts Circle\nLead"
        return _cv((1, text, {**records[-1], "stage4_records": records}),
                   (2, "Circle Member", {"leadership_role": "Circle Member", "institution": next_place}))
    was = cv("Sample Bunting Committee Marsh Hearts Circle", None)
    now = cv("Sample Bunting Committee", "Marsh Hearts Circle")
    split = {"op": "set_field", "entry": 1, "field": "extracted_fields.stage4_records", "finding": "F1"}
    given = {"op": "set_field", "entry": 2, "field": "extracted_fields.institution",
             "value": "Marsh Hearts Circle", "finding": "F1"}
    assert not split_losses(was, now, [split, given], {})
    lost = {"1": {"marsh", "hearts", "circle"}}
    assert split_losses(was, now, [split], {}) == lost
    assert split_losses(was, now, [split, {**given, "finding": "F2"}], {}) == lost
    # The other record had a place already: it is written over, not filled.
    assert split_losses(cv("Sample Bunting Committee Marsh Hearts Circle", "Example Board"), now,
                        [split, given], {}) == lost


def _idle(before, after, cv, ops):
    return perhaps_idle(before, after, cv, cv, [{**op, "finding": "F1"} for op in ops], HEADINGS)


def test_a_correction_that_leaves_its_record_as_it_was_may_be_idle():
    row, clear = "| Rose Prize | Member | 1995 |", _set("granting_body", None)
    prize = _prize("Rose Prize", "Member")
    assert _idle(row, row, prize, _set("date", "1995")) == [("F1", "1")]
    assert not _idle(row, "| Rose Prize | Milan | 1995 |", prize, _set("date", "1995"))
    assert _idle(row, "| Rose Prize | Member | 1995, Milan |", prize, clear) == [("F1", "1")]  # still says Member
    assert not _idle(row, "| Rose Prize |  | 1995 |", prize, clear)


def test_a_record_under_another_heading_has_moved():
    before, after = (f"## {heading}\n| Rose Prize | Milan | 1995 |" for heading in ("HONORS AND AWARDS", "TEACHING AWARDS"))
    move = [{"op": "set_hierarchy", "entry": 1}]
    assert not _idle(before, after, _prize("Rose Prize", "Milan"), move)
    assert _idle(before, before, _prize("Rose Prize", "Milan"), move)
