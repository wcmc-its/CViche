"""teaching_postcheck (EBYSBC E20), teaching_records_merged (KYRYIJ-04,
#2247) and citation_grounding (#1570), doctor/lints/formatting.py.

Synthetic fixtures only: invented titles, places and years.

    python3 -m pytest src/unified_pipeline/tests/test_doctor_formatting.py -q -p no:cacheprovider
"""
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.doctor.lints.formatting import (  # noqa: E402
    lint_citation_grounding,
    lint_teaching_postcheck,
    lint_teaching_records_merged,
)


def _k(idx, text, fields, formatted, code="K4", hierarchy=("TEACHING",)):
    """One stage-5d teaching entry that stage 5c formatted."""
    return {"element_idx_start": idx, "taxonomy_code": code, "text": text,
            "hierarchy": list(hierarchy),
            "extracted_fields": {**fields, "formatted_text": formatted,
                                 "formatting_source": "stage_5c_llm"}}


def _run(*entries, meta=None):
    artifact = {"entries": list(entries)}
    if meta is not None:
        artifact["stage_5c"] = meta
    return lint_teaching_postcheck(artifact)


def _reasons(finding):
    return finding["message"].split(": ", 1)[1].split(" -- ")[0]


def test_a_dropped_year_warns():
    entry = _k(7, "2001 Example Workshop, Sample Hall",
               {"activity_title": "Example Workshop", "date": "2001"},
               "Example Workshop (Sample Hall)")
    [finding] = _run(entry)
    assert finding["severity"] == "WARN"
    assert finding["message"].startswith("entry 7 (K4): ")
    assert _reasons(finding) == "year_missing:2001"


def test_a_date_apart_from_its_title_warns():
    text = '8/2008 "Alpha Talk"; 9/2008 "Beta Talk", Sample College'
    fields = {"activities": [{"activity_title": "Alpha Talk", "date": "2008-08"},
                             {"activity_title": "Beta Talk", "date": "2008-09"}]}
    entry = _k(9, text, fields, '8/2008, 9/2008 - "Alpha Talk"; "Beta Talk"')
    [finding] = _run(entry)
    assert (finding["severity"], _reasons(finding)) == ("WARN", "date_not_beside_title")


def test_an_echoed_original_line_warns():
    entry = _k(3, "2015 Example Course, Sample Hall",
               {"activity_title": "Example Course", "date": "2015"},
               "**2015** - Example Course\n  - Original: 2015 Example Course, Sample Hall")
    [finding] = _run(entry)
    assert (finding["severity"], _reasons(finding)) == ("WARN", "original_echo")


def test_a_role_only_reason_is_info():
    entry = _k(4, "2012 Example Seminar, Sample Hall",
               {"activity_title": "Example Seminar", "date": "2012"},
               "**2012** - Attendee, Example Seminar (Sample Hall)")
    [finding] = _run(entry)
    assert (finding["severity"], _reasons(finding)) == ("INFO", "role_invented:attendee")


def test_a_role_named_by_the_section_heading_is_not_invented():
    entry = _k(4, "2012 Example Seminar, Sample Hall",
               {"activity_title": "Example Seminar", "date": "2012"},
               "**2012** - Attendee, Example Seminar (Sample Hall)",
               hierarchy=("TEACHING", "Courses Attended"))
    assert _run(entry) == []


def test_a_role_and_a_dropped_year_together_warn():
    entry = _k(5, "2012 Example Seminar, Sample Hall",
               {"activity_title": "Example Seminar", "date": "2012"},
               "Attendee, Example Seminar (Sample Hall)")
    [finding] = _run(entry)
    assert finding["severity"] == "WARN"
    assert _reasons(finding) == "year_missing:2012"


def test_an_id_tag_left_in_the_line_warns():
    entry = _k(6, "2019 Example Clinic Rounds",
               {"activity_title": "Example Clinic Rounds", "date": "2019"},
               "[EC-0021] **2019** - Example Clinic Rounds")
    [finding] = _run(entry)
    assert (finding["severity"], _reasons(finding)) == ("WARN", "id_tag")


def _two_records(formatted):
    records = [{"teaching_role": "Example Case Leader", "start_date": "1975", "end_date": "2000"},
               {"teaching_role": "Example Case Leader", "start_date": "2005", "end_date": "2012"}]
    return _k(32, "Example Case Leader 1975-2000; 2005-2012",
              {**records[1], "stage4_records": records}, formatted, code="K2")


def test_a_record_left_out_of_a_multi_record_entry_warns():
    [finding] = _run(_two_records("**2005-2012** - Example Case Leader"))
    assert (finding["severity"], _reasons(finding)) == ("WARN", "record_unformatted:1 of 2")


def test_a_multi_record_line_that_shows_every_record_is_clean():
    assert _run(_two_records("**2005-2012** - Example Case Leader (also 1975-2000)")) == []


def test_one_line_per_record_is_checked_line_by_line():
    entry = _two_records("**1975-2000** - Example Case Leader\n**2012** - Example Case Leader")
    [finding] = _run(entry)
    assert _reasons(finding) == "year_missing:2005"


def _topics(titles, lines, series="Sample Lecture Series", idx=41):
    """One entry stage 4 split into a record per topic, all in 2019, and the
    lines 5c wrote for it."""
    records = [{"activity_title": title, "date": "2019"} for title in titles]
    return _k(idx, f"{series}: {', '.join(titles)} 2019",
              {**records[-1], "stage4_records": records},
              "\n".join(f"**2019** - {line} ({series})" for line in lines))


_TOPICS = ["Tide Tables", "Knot Basics", "Chart Reading"]


def test_the_whole_topic_list_under_each_id_is_reported_at_info():
    [finding] = _run(_topics(_TOPICS, ["; ".join(_TOPICS)] * 3))
    assert finding["severity"] == "INFO"
    assert finding["message"].startswith("entry 41 (K4): ")
    assert _reasons(finding) == "record_repeated:2 identical line(s)"


def test_one_topic_line_printed_twice_is_reported():
    """The lines differ only in markdown and punctuation: one line to a reader."""
    entry = _topics(["Tide Tables", "Tide Tables Review"], ["Tide Tables Review", "*Tide Tables* Review."])
    [finding] = _run(entry)
    assert _reasons(finding) == "record_repeated:1 identical line(s)"


def test_one_line_holding_every_topic_beside_the_topics_own_lines_is_reported():
    """HHXCUI 87: every line differs, and two topics stand on two of them."""
    entry = _topics(_TOPICS, ["; ".join(_TOPICS), "Knot Basics", "Chart Reading"])
    [finding] = _run(entry)
    assert (finding["severity"], _reasons(finding)) == ("INFO", "record_repeated:2 titles on two lines")


def test_one_title_the_lines_share_is_no_repeat():
    """The first record's title is also the series the other lines name."""
    entry = _topics(["Harbor Rounds", "Knot Basics", "Chart Reading"],
                    ["Harbor Rounds", "Knot Basics", "Chart Reading"], series="Harbor Rounds")
    assert _run(entry) == []


def test_a_title_inside_another_records_value_is_no_repeat():
    titles = ["Knot Basics", "Knot Basics Review", "Tide Tables", "Advanced Tide Tables"]
    assert _run(_topics(titles, titles)) == []


def test_a_title_is_matched_as_whole_words():
    """The series, in no record's fields, holds each title inside a longer word."""
    titles = ["Tide", "Knot"]
    assert _run(_topics(titles, titles, series="Tidewater Knotwork Series")) == []


def test_a_shared_line_written_once_is_no_repeat():
    assert _run(_topics(_TOPICS, ["; ".join(_TOPICS)])) == []


def test_a_one_record_entry_has_no_record_to_repeat():
    entry = _k(42, "Tide Tables, Harbor Program 2019",
               {"activity_title": "Tide Tables", "program_name": "Harbor Program", "date": "2019"},
               "**2019** - Tide Tables, Harbor Program\nTide Tables, Harbor Program: notes")
    assert _run(entry) == []


def test_a_repeat_beside_a_dropped_year_warns():
    entry = _topics(_TOPICS, ["; ".join(_TOPICS)] * 3)
    fields = entry["extracted_fields"]
    fields["formatted_text"] = fields["formatted_text"].replace("**2019** - ", "")
    [finding] = _run(entry)
    assert finding["severity"] == "WARN"
    assert _reasons(finding).startswith("record_repeated:2 identical line(s), year_missing:2019")


def test_a_faithful_line_and_an_unformatted_entry_are_clean():
    faithful = _k(8, "2014 Example Workshop, Sample Hall",
                  {"activity_title": "Example Workshop", "date": "2014"},
                  "**2014** - Example Workshop (Sample Hall)")
    unformatted = {"element_idx_start": 9, "taxonomy_code": "K4", "text": "2010 Example",
                   "extracted_fields": {"activity_title": "Example", "date": "2010",
                                        "formatted_text": "Example"}}
    other_code = _k(10, "2010 Example", {"title": "Example", "date": "2010"}, "Example", code="S1")
    assert _run(faithful, unformatted, other_code) == []


def test_a_line_5c_rejected_is_reported_at_info():
    meta = {"entries_rejected": [{"element_idx_start": 12, "taxonomy_code": "K1",
                                  "reason": "EC-0003:year_missing:2004"}]}
    [finding] = _run(meta=meta)
    assert finding["severity"] == "INFO"
    assert finding["message"].startswith("entry 12 (K1): stage 5c rejected")
    assert "EC-0003:year_missing:2004" in finding["message"]
    # #1345: a rejected line with no course title renders its raw source
    # text, not "its stage-4 fields" as the message used to say.
    assert finding["message"].endswith(
        "renders unformatted, from its stage-4 course fields or else its source text")


def test_a_rejected_line_written_from_its_fields_says_so():
    # #1345: stage 5c wrote the entry from its stage-4 fields instead.
    meta = {"entries_rejected": [{"element_idx_start": 197, "taxonomy_code": "K4",
                                  "reason": "EC-0028:role_invented:attendee",
                                  "renders": "stage_4_fields"},
                                 {"element_idx_start": 198, "taxonomy_code": "K4",
                                  "reason": "EC-0029:role_invented:attendee",
                                  "renders": "unformatted"}]}
    fields_finding, raw_finding = _run(meta=meta)
    assert fields_finding["severity"] == "INFO"
    assert fields_finding["message"].endswith(
        "stage 5c rejected its formatted line (EC-0028:role_invented:attendee); "
        "the entry renders from its stage-4 fields instead")
    assert raw_finding["message"].endswith(
        "renders unformatted, from its stage-4 course fields or else its source text")


def test_a_line_written_from_the_fields_is_not_linted_as_a_5c_line():
    # A line that does not show the record's year: the lint would warn on it
    # as a 5c line, but the fields line is not one.
    entry = _k(197, "Annual Kite Rounds 2011 - current",
               {"activity_title": "Annual Kite Rounds", "start_date": "2011"},
               "**2013-Present** - Annual Kite Rounds")
    entry["extracted_fields"]["formatting_source"] = "stage_4_fields"
    assert _run(entry) == []
    entry["extracted_fields"]["formatting_source"] = "stage_5c_llm"
    assert [f["severity"] for f in _run(entry)] == ["WARN"]


def _two_titled_records(formatted, dates=("2001", "2003"), text="2001 Alpha Seminar; 2003 Beta Workshop"):
    records = [{"activity_title": "Alpha Seminar", "date": dates[0]},
               {"activity_title": "Beta Workshop", "date": dates[1]}]
    return _k(40, text, {**records[1], "stage4_records": records}, formatted)


def test_a_record_whose_title_is_left_out_warns_though_every_year_shows():
    [finding] = _run(_two_titled_records("**2001, 2003** - Alpha Seminar"))
    assert (finding["severity"], _reasons(finding)) == ("WARN", "record_unformatted:1 of 2")


def test_a_record_with_half_its_title_words_shown_is_formatted():
    assert _run(_two_titled_records("**2001, 2003** - Alpha Seminar; Beta")) == []


def test_a_record_year_the_source_does_not_state_is_not_required():
    entry = _two_titled_records("Alpha Seminar; Beta Workshop", dates=("2001", "2003"),
                                text="Alpha Seminar; Beta Workshop")
    assert _run(entry) == []


def test_indented_sub_bullets_are_not_record_lines():
    entry = _two_records("**1975-2000** - Example Case Leader\n  - Sample Hall\n"
                         "**2012** - Example Case Leader")
    [finding] = _run(entry)
    assert _reasons(finding) == "year_missing:2005"


def test_an_empty_formatted_text_is_not_read():
    entry = _k(11, "2014 Example Workshop", {"activity_title": "Example Workshop", "date": "2014"}, "")
    assert _run(entry) == []


def _s(idx, text, citation, code="S1", source="stage_5d_llm"):
    """One stage-5d publication entry whose citation stage 5d wrote."""
    return {"element_idx_start": idx, "taxonomy_code": code, "text": text,
            "extracted_fields": {"formatted_citation": citation, "formatting_source": source}}


def test_citation_grounding_reports_a_merged_initials_token():
    # FLBFRK 25: the bare initials "BG" joined to the next author's surname.
    entry = _s(25, "Ash, X, ZQ Birch, BG, H Cole, and D Dale. A study. Nat Imag (2026).",
               "Ash X, Birch ZQ, Cole BG, Dale D. A study. Nat Imag. 2026.")
    [finding] = lint_citation_grounding({"entries": [entry]})
    assert finding["lint"] == "citation_grounding"
    assert finding["severity"] == "INFO"
    assert finding["message"] == (
        "entry 25 (S1): author_3:initials_not_in_source -- the stage 5d citation "
        "names text its source line lacks")
    assert finding["evidence"] == [entry["extracted_fields"]["formatted_citation"]]


def test_citation_grounding_reports_a_list_number_read_as_an_ordinal():
    # SIJYJZ 732.
    entry = _s(732, "10. Annual Meeting of the Imaginary Society, Springfield, 2004.",
               "10th Annual Meeting of the Imaginary Society; 2004; Springfield.", code="S8")
    [finding] = lint_citation_grounding({"entries": [entry]})
    assert finding["message"].startswith("entry 732 (S8): ordinal_not_in_source:10th -- ")


def test_citation_grounding_is_quiet_on_a_faithful_citation_and_on_other_formatters():
    faithful = _s(1, "Quill, A., Rook, B. A study. J Imag 2001.", "Quill A, Rook B. A study. J Imag. 2001.")
    by_5c = _s(2, "Quill. A course.", "Quill AB. A course.", source="stage_5c_llm")
    unformatted = {"element_idx_start": 3, "taxonomy_code": "S1", "text": "Quill. A study.",
                   "extracted_fields": {"formatted_citation": "Quill AB. A study."}}
    not_text = _s(4, "Quill. A study.", ["Quill AB. A study."])
    no_text = {**_s(5, "", "Quill AB. A study."), "text": None}
    assert lint_citation_grounding({"entries": [faithful, by_5c, unformatted, not_text]}) == []
    [finding] = lint_citation_grounding({"entries": [no_text]})
    assert finding["message"].startswith("entry 5 (S1): author_1:surname_not_in_source")


def test_citation_grounding_exempts_the_owner_the_artifact_names():
    entry = _s(9, "Letter to the Editor, Imaginary Gazette, 1991.",
               "Quill AB. Letter to the editor. Imaginary Gazette. 1991.", code="S6")
    assert len(lint_citation_grounding({"entries": [entry]})) == 1
    artifact = {"entries": [entry], "cv_owner": {"first_name": "Ann", "middle_name": "B", "last_name": "Quill"}}
    assert lint_citation_grounding(artifact) == []



# --- teaching_records_merged (KYRYIJ-04, #2247) ---------------------------------

_TALK = {"activity_title": "Example Pitfalls Course", "role": "Presenter",
         "start_date": "2012", "end_date": "2014"}
_TALK_TEXT = ("March 2012-14 Example Pitfalls Course\tAlpha Society 101st Meeting, Springfield"
              "\tAlpha Society 102nd Meeting, Shelbyville\tAlpha Society 102nd Meeting, Shelbyville"
              "\tBeta Practical Seminars, Ogdenville")


def _talks(formatted, code="K4", source="stage_5c_llm"):
    """Four talks at three venues, two of them alike, as stage 4 kept them."""
    venues = ["Alpha Society 101st Meeting, Springfield", "Alpha Society 102nd Meeting, Shelbyville",
              "Alpha Society 102nd Meeting, Shelbyville", "Beta Practical Seminars, Ogdenville"]
    records = [{**_TALK, "institution": venue} for venue in venues]
    entry = _k(719, _TALK_TEXT, {**records[-1], "stage4_records": records}, formatted, code=code)
    entry["extracted_fields"]["formatting_source"] = source
    return entry


def _merged(*entries):
    return lint_teaching_records_merged({"entries": list(entries)})


def test_records_merged_into_one_line_naming_one_venue_are_reported():
    entry = _talks('**3/2012** - Presenter, "Example Pitfalls Course" (Beta Practical Seminars, Ogdenville)')
    assert _run(entry) == []
    [finding] = _merged(entry)
    assert (finding["lint"], finding["severity"]) == ("teaching_records_merged", "INFO")
    assert "1 line(s) for 3 distinct stage-4 records, and 2 of them" in finding["message"]
    assert finding["message"].startswith("entry 719 (K4): ")


def test_records_merged_only_in_5c_teaching_text_with_lines_short():
    one_line = '**3/2012** - Presenter, "Example Pitfalls Course" (Beta Practical Seminars, Ogdenville)'
    three_lines = "\n".join(f"**2012** - Example Pitfalls Course ({venue})" for venue in (
        "Springfield", "Shelbyville", "Ogdenville"))
    assert _merged(_talks(one_line, code="S1"), _talks(one_line, source="fields_text"),
                   _talks(""), _talks(three_lines)) == []
    # No title and no date, so teaching_postcheck finds no record left out
    # of the empty text; it is still not a 5c line.
    places = [{"institution": "Springfield Clinic"}, {"institution": "Shelbyville Clinic"}]
    assert _merged(_k(4, "Springfield Clinic; Shelbyville Clinic",
                      {**places[0], "stage4_records": places}, "")) == []
    single = _k(9, "2014 Example Workshop", {"activity_title": "Example Workshop", "date": "2014"},
                "**2014** - Example Workshop")
    assert _merged(single) == []


def test_one_line_naming_every_record_is_clean():
    shared = {"activity_title": "Example Grand Rounds", "date": "2016",
              "role": "Invited Visiting Faculty Lecturer Speaker Moderator"}
    records = [{**shared, "institution": "Springfield Clinic"},
               {**shared, "institution": "Shelbyville Hospital"},
               {**shared, "institution": "Ogdenville Center", "date": "2019"}]
    entry = _k(5, "2016 Example Grand Rounds, Springfield Clinic; Shelbyville Hospital; Ogdenville Center",
               {**records[0], "stage4_records": records},
               "**2016** - Example Grand Rounds (Springfield; Shelbyville Hospital; Ogdenville Center)")
    assert not [f for f in _run(entry) if "record_unformatted" in f["message"]]
    assert _merged(entry) == []


def test_a_record_told_apart_by_its_year_is_missing_when_the_year_is():
    # Two 2017 records share a line but not a room, so 5c's entry_records
    # sends the entry as one record and teaching_postcheck reads it as one.
    records = [{"activity_title": "Example Rounds", "date": "2015"},
               {"activity_title": "Example Rounds", "date": "2017", "location": "Hall One"},
               {"activity_title": "Example Rounds", "date": "2017", "location": "Hall Two"}]
    entry = _k(6, "Example Rounds 2015, 2017 (Hall One; Hall Two)",
               {**records[0], "stage4_records": records}, "**2015** - Example Rounds (Hall One)",
               code="K2")
    assert _run(entry) == []
    [finding] = _merged(entry)
    assert "1 line(s) for 2 distinct stage-4 records, and 1 of them" in finding["message"]


def test_repeated_or_empty_record_lines_are_not_separate_records():
    record = {"activity_title": "Example Rounds", "institution": "Springfield Memorial Clinic",
              "date": "2015"}
    entry = _k(7, "2015 Example Rounds", {**record, "stage4_records": [record, record, {"institution": ""}]},
               "**2015** - Example Rounds")
    assert not [f for f in _run(entry) if "record_unformatted" in f["message"]]
    assert _merged(entry) == []


def test_the_first_record_of_a_shared_line_stands_for_the_line():
    # The two 2017 records share a line; the first one's room is in the text,
    # so the line is read as shown, whatever the second one's room is.
    records = [{"activity_title": "Example Rounds", "date": "2015"},
               {"activity_title": "Example Rounds", "date": "2017", "location": "Springfield Hall"},
               {"activity_title": "Example Rounds", "date": "2017", "location": "Shelbyville Room"}]
    entry = _k(8, "Example Rounds 2015, 2017", {**records[0], "stage4_records": records},
               "**2015, 2017** - Example Rounds (Springfield Hall)", code="K2")
    assert not [f for f in _run(entry) if "record_unformatted" in f["message"]]
    assert _merged(entry) == []


def test_records_that_are_not_a_list_are_none():
    for records in (5, "Example Rounds", None):
        entry = _k(9, "2015 Example Rounds", {"activity_title": "Example Rounds", "stage4_records": records},
                   "**2015** - Example Rounds")
        assert _merged(entry) == []


def test_an_entry_teaching_postcheck_reports_is_left_to_it():
    entry = _two_records("**2005-2012** - Example Case Leader")
    assert _run(entry) and _merged(entry) == []


def _rounds_in_rooms(rooms, formatted):
    """Example Rounds in 2015 and in two 2017 rooms. The 2017 records share a
    line, so 5c's entry_records sends one record and teaching_postcheck reads
    the text as whole; the doctor counts two distinct records."""
    records = [{"activity_title": "Example Rounds", "date": "2015"},
               *({"activity_title": "Example Rounds", "date": "2017", "location": room} for room in rooms)]
    return _k(10, "Example Rounds 2015, 2017", {**records[0], "stage4_records": records}, formatted,
              code="K2")


def test_a_record_with_under_half_its_words_shown_is_missing():
    # One of "Springfield Memorial Hospital"'s three words is in the text (a
    # third), short of half.
    entry = _rounds_in_rooms(["Springfield Memorial Hospital", "Shelbyville Room"],
                             "**2015, 2017** - Example Rounds (Springfield)")
    assert not [f for f in _run(entry) if "record_unformatted" in f["message"]]
    [finding] = _merged(entry)
    assert "1 line(s) for 2 distinct stage-4 records, and 1 of them" in finding["message"]


def test_a_record_with_half_its_words_shown_is_shown():
    entry = _rounds_in_rooms(["Springfield Memorial County Hospital", "Shelbyville Room"],
                             "**2015, 2017** - Example Rounds (Springfield Memorial)")
    assert not [f for f in _run(entry) if "record_unformatted" in f["message"]]
    assert _merged(entry) == []


def test_a_record_that_is_not_a_mapping_is_not_a_record():
    # A stray string among the records: no line of its own, and no crash.
    records = [{"activity_title": "Example Rounds", "date": "2015"}, "Example Rounds 2017"]
    entry = _k(11, "Example Rounds 2015", {**records[0], "stage4_records": records},
               "**2015** - Example Rounds")
    assert _merged(entry) == []


def test_a_year_inside_a_shown_range_is_shown():
    """Four per-year records 5c folds into one "2015-2018" line are all
    shown: 2016 and 2017 lie inside the range, so nothing is merged away."""
    records = [{"activity_title": "Example Anatomy", "role": "Lecturer", "date": year}
               for year in ("2015", "2016", "2017", "2018")]
    entry = _k(8, "Example Anatomy 2015, 2016, 2017, 2018",
               {**records[0], "stage4_records": records}, "**2015-2018** - Lecturer, Example Anatomy",
               code="K1")
    assert _merged(entry) == []


def test_a_sub_bullet_is_not_a_record_line():
    """5c indents a line's own sub-bullets under it: one record line with two
    venue sub-bullets still leaves the third venue's record out."""
    records = [{"activity_title": "Example Imaging", "role": "Speaker", "date": "2015",
                "institution": venue}
               for venue in ("Springfield Clinic", "Shelbyville Hospital", "Ogdenville Center")]
    entry = _k(10, "2015 Example Imaging: Springfield Clinic; Shelbyville Hospital; Ogdenville Center",
               {**records[0], "stage4_records": records},
               '**2015** - Speaker, "Example Imaging"\n  - Springfield Clinic\n  - Shelbyville Hospital')
    [finding] = _merged(entry)
    assert "1 line(s) for 3 distinct stage-4 records" in finding["message"]
