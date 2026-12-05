"""Tests for `stage3b/fragment_merge.py` (#1256): a tagged fragment's text
joins the entry it belongs to, except a label, an organisation sub-heading
over coded records, a numbered item, a sibling's repeated field, or a parent
the model attached from both sides. Of those, a numbered head joins the
record after it, and the other record lines are released to stage 4 (#2236).

Fixtures are synthetic: shapes from the corpus runs the module docstring
names, with invented text.
"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage3b.fragment_merge import (  # noqa: E402
    MERGED_FLAG,
    MODEL_PARENT_FIELD,
    RELEASED_FIELD,
    SKIP_BOTH_SIDES,
    SKIP_LABEL,
    SKIP_LIST_ITEM,
    SKIP_NO_PARENT,
    SKIP_ORGANIZATION,
    SKIP_REPEATED_FIELD,
    SKIPPED_FIELD,
    fragment_text_in_parent,
    merge_fragment_text,
    merge_into_parent,
    merge_skip_reason,
    resolve_parent,
)
from unified_pipeline.stage4.context_headings import (  # noqa: E402
    stamp_context_headings,
)


def _entry(text, code="K4", **extra):
    return {"text": text, "taxonomy_code": code, "hierarchy": ["TALKS"], **extra}


def _fragment(text, parent, code="K4", reasoning="completes the neighbouring entry"):
    return _entry(
        text, code, is_fragment=True, fragment_of=parent, fragment_reasoning=reasoning
    )


def _texts(entries):
    return [e["text"] for e in entries]


def test_previous_fragment_is_appended_with_a_space():
    entries = [_entry("Grand Rounds: Rare Tumours of the"), _fragment("Lower Limb", 0)]
    _, stats = merge_fragment_text(entries)
    assert entries[0]["text"] == "Grand Rounds: Rare Tumours of the Lower Limb"
    assert entries[1]["is_fragment"] is True and entries[1][MERGED_FLAG] is True
    assert stats["fragments_merged"] == 1


def test_a_fragment_without_text_adds_no_text_to_its_parent():
    entries = [_entry("Grand Rounds: Rare Tumours"), _fragment(None, 0)]
    merge_fragment_text(entries)
    assert entries[0]["text"].strip() == "Grand Rounds: Rare Tumours"


def test_a_parent_without_text_takes_the_fragment_text():
    entries = [_entry(None), _fragment("Springfield, IL", 0)]
    merge_fragment_text(entries)
    assert entries[0]["text"].strip() == "Springfield, IL"


def test_previous_fragment_after_sentence_punctuation_takes_a_new_line():
    entries = [_entry("Visiting lecture, 2015."), _fragment("Springfield, IL", 0)]
    merge_fragment_text(entries)
    assert entries[0]["text"] == "Visiting lecture, 2015.\nSpringfield, IL"


def test_next_fragment_is_prepended():
    entries = [
        _fragment("June 1-3, 2010 Springfield, IL", 1, code="S8"),
        _entry("Poster titled: An Example", "S8"),
    ]
    merge_fragment_text(entries)
    assert (
        entries[1]["text"] == "June 1-3, 2010 Springfield, IL Poster titled: An Example"
    )


def test_a_chain_of_previous_fragments_lands_in_document_order():
    """MQJAVH's shape: each session line points at the one before it."""
    entries = [
        _entry("Examiner for a specialty board", "Q2"),
        _fragment("Springfield, 1985", 0, "Q2"),
        _fragment("Shelbyville, 1988", 1, "Q2"),
        _fragment("Ogdenville, 1989", 2, "Q2"),
    ]
    _, stats = merge_fragment_text(entries)
    assert (
        entries[0]["text"]
        == "Examiner for a specialty board Springfield, 1985 Shelbyville, 1988 Ogdenville, 1989"
    )
    assert stats["fragments_merged"] == 3


def test_a_chain_of_next_fragments_lands_in_document_order():
    entries = [_fragment("Alpha", 1), _fragment("Beta", 2), _entry("Gamma record")]
    merge_fragment_text(entries)
    assert entries[2]["text"] == "Alpha Beta Gamma record"


def test_a_label_the_reasoning_names_is_not_merged():
    entries = [
        _fragment(
            "2007", 1, "R", reasoning="This is a year header introducing a new section"
        ),
        _entry("1. Invited talk", "R"),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[1]["text"] == "1. Invited talk"
    assert entries[0][SKIPPED_FIELD] == SKIP_LABEL
    assert stats["fragments_not_merged"] == {SKIP_LABEL: 1}
    assert stats["fragments_merged"] == 0


def test_header_like_is_a_hedge_not_a_label():
    """BFSUMA: 'a header-like component of the next entry' is still content."""
    entries = [
        _fragment(
            "Example Pharma Ltd",
            1,
            "T",
            reasoning="an assignee field, a header-like component of the next entry",
        ),
        _entry("Patent Application No XY00/00001", "T"),
    ]
    merge_fragment_text(entries)
    assert entries[1]["text"] == "Example Pharma Ltd Patent Application No XY00/00001"


def test_an_organisation_line_stays_out_of_a_coded_record():
    """TXTATQ: a university line heads the courses after it, not one of them."""
    entries = [
        _entry("Pharmacotherapy course, 2018", "K1"),
        _fragment("Example State University", 0, "K1"),
    ]
    merge_fragment_text(entries)
    assert entries[0]["text"] == "Pharmacotherapy course, 2018"
    assert entries[1][SKIPPED_FIELD] == SKIP_ORGANIZATION


def test_a_waived_organisation_guard_lets_the_line_join():
    """T-validation's fold waives the organisation guard for a line between
    two consecutive mentee rows (#1702, YIXQFB 2564); only that guard."""
    entries = [
        _entry("27. Jane Example, MD\tAssistant Prof\tExample State Medical School", "N3B"),
        _fragment("Example Children's Hospital", 0, "N3B"),
    ]
    assert merge_into_parent(entries, 1, frozenset({SKIP_ORGANIZATION})) is None
    assert entries[0]["text"].endswith("Medical School Example Children's Hospital")
    assert entries[1][MERGED_FLAG] is True


def test_a_waiver_leaves_every_other_guard_standing():
    entries = [
        _entry("Current position: Instructor, Example College 2018", "N3B"),
        _fragment("Current position: Fellow, Example Hospital", 0, "N3B"),
    ]
    assert merge_into_parent(entries, 1, frozenset({SKIP_ORGANIZATION})) == SKIP_REPEATED_FIELD
    assert entries[0]["text"] == "Current position: Instructor, Example College 2018"
    assert MERGED_FLAG not in entries[1]


def test_an_organisation_line_joins_an_unclassified_parent():
    entries = [
        _fragment("Example Biomed Ltd/Example University", 1, "T"),
        _entry("Patent No XY01/0002", "T"),
    ]
    merge_fragment_text(entries)
    assert entries[1]["text"].startswith("Example Biomed Ltd/Example University ")


def test_a_numbered_item_is_not_glued_to_the_next():
    """RWBQKF 94: item 1 is a record of its own, not a piece of item 2, so
    stage 4 gets it as its own entry (#2236)."""
    entries = [
        _fragment("1. Collaboration with colleagues", 1, "K2"),
        _entry("2. Teaching activities", "K2"),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[1]["text"] == "2. Teaching activities"
    assert entries[0]["is_fragment"] is False
    assert entries[0][RELEASED_FIELD] == SKIP_LIST_ITEM
    assert SKIPPED_FIELD not in entries[0]
    assert stats["fragments_released"] == {SKIP_LIST_ITEM: 1}
    assert stats["fragments_not_merged"] == {}


def test_a_numbered_head_joins_the_unnumbered_record_after_it():
    """U2MUQ5 807: the number and first authors of a citation the next,
    un-numbered entry finishes."""
    entries = [
        _entry("60. Doe J, Roe R: An earlier abstract", "S8"),
        _fragment("61. Example A, Sample B,", 2, "T"),
        _entry("Other C, Person D: A multi-site case series", "T"),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[2]["text"] == (
        "61. Example A, Sample B, Other C, Person D: A multi-site case series"
    )
    assert entries[1]["is_fragment"] is True and entries[1][MERGED_FLAG] is True
    assert entries[1]["fragment_of"] == 2 and entries[1][MODEL_PARENT_FIELD] == 2
    assert stats["list_heads_joined_to_next"] == 1
    assert stats["fragments_not_merged"] == {}


def test_a_numbered_head_tagged_previous_still_joins_the_record_after_it():
    """U2MUQ5 1007: the model pointed the authors back at item 88; they head
    the title that follows. The doctor's check then finds them in place."""
    entries = [
        _entry("88. Doe J, Roe R\tAn earlier abstract", "S8"),
        _fragment("89.  Example A, Sample B", 0, "S8"),
        _entry("A later abstract title\tExample Congress", "S8"),
    ]
    merge_fragment_text(entries)
    assert entries[0]["text"] == "88. Doe J, Roe R\tAn earlier abstract"
    assert entries[2]["text"].startswith("89.  Example A, Sample B A later abstract")
    assert entries[1]["fragment_of"] == 2 and entries[1][MODEL_PARENT_FIELD] == 0
    assert fragment_text_in_parent(entries, 1) is True


def test_a_numbered_line_heads_no_record_across_a_section_or_into_a_dropped_entry():
    """The next entry must be one stage 4 extracts, in the same section."""
    other_section = [
        _fragment("3. Example A, Sample B", 1, "S8"),
        _entry("Example title", "S8", hierarchy=["POSTERS"]),
    ]
    duplicate = [
        _fragment("3. Example A, Sample B", 1, "S8"),
        _entry("Example title", "S8", is_duplicate=True),
    ]
    last = [_entry("2. Example title", "S8"), _fragment("3. Example A", 0, "S8")]
    next_fragment = [
        _fragment("3. Example A", 1, "S8"),
        _fragment("Example B", 2, "S8"),
        _entry("Example title", "S8"),
    ]
    for entries, idx in ((other_section, 0), (duplicate, 0), (last, 1), (next_fragment, 0)):
        merge_fragment_text(entries)
        assert entries[idx][RELEASED_FIELD] == SKIP_LIST_ITEM, entries
        assert MODEL_PARENT_FIELD not in entries[idx]


def test_a_field_label_the_parent_already_has_is_a_sibling_record():
    """RBHRFR 468: a second 'Current position:' is the next mentee's, so it
    is released to stage 4 rather than glued to the wrong mentee (#2236)."""
    entries = [
        _entry("Current position: Instructor, Example College 2018", "N3B"),
        _fragment("Current position: Fellow, Example Hospital", 0, "N3B"),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[0]["text"] == "Current position: Instructor, Example College 2018"
    assert entries[1]["is_fragment"] is False
    assert entries[1][RELEASED_FIELD] == SKIP_REPEATED_FIELD
    assert stats["fragments_released"] == {SKIP_REPEATED_FIELD: 1}


def test_a_url_scheme_is_not_a_repeated_field_label():
    """TMQETQ 330: a link after a citation that holds another link joins it."""
    entries = [
        _entry("https://example.org/1\tDoe J. An example article. J Ex. 2020", "S2"),
        _fragment("https://example.org/article/2", 0, "S2"),
    ]
    merge_fragment_text(entries)
    assert entries[0]["text"].endswith("J Ex. 2020 https://example.org/article/2")
    assert entries[1][MERGED_FLAG] is True


def test_a_parent_claimed_from_both_sides_takes_neither():
    """WWSEWY 539/543: posters follow their date lines, so one side is wrong.
    Both lines are released, neither glued (#2236)."""
    entries = [
        _fragment("May 1-3, 2003, Springfield", 1, "S8"),
        _entry("Poster titled: An Example", "S8"),
        _fragment("May 9-12, 2003 Shelbyville", 1, "S8"),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[1]["text"] == "Poster titled: An Example"
    assert [e["is_fragment"] for e in (entries[0], entries[2])] == [False, False]
    assert stats["fragments_released"] == {SKIP_BOTH_SIDES: 2}
    assert stats["fragments_not_merged"] == {}


def test_a_line_a_record_already_holds_is_not_released():
    """WWSEWY 543: the next poster restates the date line, so a released copy
    would print it twice; it stays a skipped fragment."""
    entries = [
        _fragment("May 1-3, 2003, Springfield", 1, "S8"),
        _entry("Poster titled: An Example", "S8"),
        _fragment("May 9-12, 2003 Shelbyville", 1, "S8"),
        _entry("May 9-12, 2003 Shelbyville Poster titled: Another", "S8"),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[0][RELEASED_FIELD] == SKIP_BOTH_SIDES
    assert entries[2]["is_fragment"] is True and RELEASED_FIELD not in entries[2]
    assert entries[2][SKIPPED_FIELD] == SKIP_BOTH_SIDES
    assert stats["fragments_released"] == {SKIP_BOTH_SIDES: 1}
    assert stats["fragments_not_merged"] == {SKIP_BOTH_SIDES: 1}
    # The released line still claims its side: a replay (or the doctor's
    # merge_skip_reason) does not glue the kept-out line to the poster.
    assert merge_skip_reason(entries, 2) == SKIP_BOTH_SIDES
    merge_fragment_text(entries)
    assert entries[1]["text"] == "Poster titled: An Example"


def test_a_released_line_claims_only_its_own_parent():
    """A line released from poster 1 does not make poster 2 look claimed from
    both sides, so poster 2's own date line still joins it."""
    entries = [
        _entry("May 1-3, 2003", "S8", fragment_of=1, **{RELEASED_FIELD: SKIP_BOTH_SIDES}),
        _entry("Poster titled: One", "S8"),
        _entry("Poster titled: Two", "S8"),
        _fragment("June 2-4, 2004, Springfield", 2, "S8"),
    ]
    assert merge_skip_reason(entries, 3) is None


def test_a_line_only_a_dropped_entry_holds_is_still_released():
    """A duplicate or another fragment does not reach stage 4, so its copy of
    the text is no copy: the line is released."""
    entries = [
        _entry("Current position: Instructor, Example College 2018", "N3B"),
        _fragment("Current position: Fellow, Example Hospital", 0, "N3B"),
        _entry("Current position: Fellow, Example Hospital", "N3B", is_duplicate=True),
    ]
    merge_fragment_text(entries)
    assert entries[1][RELEASED_FIELD] == SKIP_REPEATED_FIELD


def test_a_dated_title_the_reasoning_calls_a_header_still_merges():
    """EHMQSQ 183: a teaching title with its years, called 'a header or title'."""
    entries = [
        _fragment(
            "Example Club & Case Conference: Peer Review      2022, 2024",
            1,
            reasoning="This fragment appears to be a header or title for the next entry",
        ),
        _entry("Presenter. Led a case-based discussion."),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[1]["text"].startswith("Example Club & Case Conference")
    assert entries[1]["text"].endswith("2022, 2024 Presenter. Led a case-based discussion.")
    assert stats["fragments_merged"] == 1


def test_a_header_row_with_dates_on_their_own_line_stays_a_label():
    """ZXVGAC 18: column names on one line, a date range on the next; and a
    bare year divider. Neither line has a year beside three title words."""
    for text in (
        "Course | Site, town and region | Years held\n09/2011 - 12/2011",
        "2007",
        "Fall 2019",
    ):
        entries = [
            _fragment(text, 1, reasoning="a column header row"),
            _entry("Course in Example Studies | Example University | 2022"),
        ]
        merge_fragment_text(entries)
        assert entries[0][SKIPPED_FIELD] == SKIP_LABEL, text
        assert entries[1]["text"] == "Course in Example Studies | Example University | 2022"


def _merge_header_reasoned(text):
    """Merge `text` as a fragment the reasoning calls a header, before a record."""
    entries = [
        _fragment(text, 1, reasoning="a header for the next entry"),
        _entry("Presenter. Led a discussion."),
    ]
    merge_fragment_text(entries)
    return entries


def test_a_dated_line_needs_three_title_words_to_be_a_title():
    """MIN_TITLE_WORDS is 3: two words beside a year stay a label, three merge."""
    two = _merge_header_reasoned("Spring Retreat 2019")
    assert two[0][SKIPPED_FIELD] == SKIP_LABEL
    assert two[1]["text"] == "Presenter. Led a discussion."
    three = _merge_header_reasoned("Spring Retreat Talk 2019")
    assert MERGED_FLAG in three[0] and SKIPPED_FIELD not in three[0]
    assert three[1]["text"] == "Spring Retreat Talk 2019 Presenter. Led a discussion."


def test_a_title_word_has_three_letters_or_more():
    """One- and two-letter words do not count; three- and four-letter ones do."""
    short = _merge_header_reasoned("Ward Rota of an A 2019")
    assert short[0][SKIPPED_FIELD] == SKIP_LABEL
    counted = _merge_header_reasoned("Lab Day Tour 2019")
    assert counted[0][MERGED_FLAG] is True
    assert counted[1]["text"].startswith("Lab Day Tour 2019 ")


def test_digits_that_are_no_year_do_not_make_a_dated_title():
    """Only 19xx or 20xx is a year: a room number or a code beside title
    words leaves the line a label."""
    for number in ("5", "12", "195", "3150", "201234"):
        entries = _merge_header_reasoned(f"Ward Rota Plan {number}")
        assert entries[0][SKIPPED_FIELD] == SKIP_LABEL, number
        assert entries[1]["text"] == "Presenter. Led a discussion.", number


def test_one_dated_title_line_is_enough_among_several():
    """A fragment is a dated title when any one of its lines is, even if the
    others are not."""
    entries = _merge_header_reasoned("Example Seminar Series Talk 2021\nRoom B")
    assert entries[0][MERGED_FLAG] is True
    assert entries[1]["text"].startswith("Example Seminar Series Talk 2021\nRoom B ")


def test_a_line_released_for_another_reason_claims_no_side():
    """Only a line released because both sides claimed its parent keeps
    claiming a side; a released list item or repeated label does not, so the
    parent's own fragment on the other side still joins it."""
    for reason in (SKIP_LIST_ITEM, SKIP_REPEATED_FIELD):
        entries = [
            _entry("7. Example item", "S8", fragment_of=1, **{RELEASED_FIELD: reason}),
            _entry("Poster titled: One", "S8"),
            _fragment("June 2-4, 2004, Springfield", 1, "S8"),
        ]
        assert merge_skip_reason(entries, 2) is None, reason


def test_an_empty_line_is_held_by_no_record():
    """An empty string is inside every text, so emptiness is checked first:
    a blank fragment of a parent claimed from both sides is released, not
    kept out as a copy of some record."""
    entries = [
        _fragment("   ", 1, "S8"),
        _entry("Poster titled: An Example", "S8"),
        _fragment("May 9-12, 2003 Shelbyville", 1, "S8"),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[0]["is_fragment"] is False
    assert entries[0][RELEASED_FIELD] == SKIP_BOTH_SIDES
    assert stats["fragments_released"] == {SKIP_BOTH_SIDES: 2}
    assert stats["fragments_not_merged"] == {}


def test_a_replay_over_joined_and_released_output_changes_nothing():
    entries = [
        _fragment("61. Example A, Sample B,", 1, "T"),
        _entry("Other C: A case series", "T"),
        _entry("Current position: Instructor, Example College 2018", "N3B"),
        _fragment("Current position: Fellow, Example Hospital", 2, "N3B"),
    ]
    merge_fragment_text(entries)
    before = [dict(e) for e in entries]
    _, stats = merge_fragment_text(entries)
    assert entries == before
    assert stats["fragments_released"] == {} and stats["list_heads_joined_to_next"] == 0


def test_a_fragment_already_merged_does_not_block_the_other_side():
    """#1702: T-validation folds a mentee row's rest into the row before
    `reconnect_fragments` tags the line above it; the merged rest has
    settled its side, so the line above still joins the row."""
    entries = [
        _fragment("Example Mentoring Program", 1, "T"),
        _entry("30.Jane Example, MD Example Scholar Award", "N3A"),
        _fragment("Example Scholar Award", 1, "N3B") | {MERGED_FLAG: True},
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[1]["text"] == "Example Mentoring Program 30.Jane Example, MD Example Scholar Award"
    assert stats["fragments_not_merged"] == {}


def test_a_skipped_label_on_one_side_does_not_block_the_other():
    """JIJRSN: a page stamp after the record leaves the drug name before it free."""
    entries = [
        _fragment("Examplozumab", 1, "M2B"),
        _entry("1990-1991: Co-Investigator in a trial", "M2B"),
        _fragment("7/16/18", 1, "M2B", reasoning="a date stamp/page marker"),
    ]
    merge_fragment_text(entries)
    assert entries[1]["text"] == "Examplozumab 1990-1991: Co-Investigator in a trial"
    assert entries[2][SKIPPED_FIELD] == SKIP_LABEL


def test_fragments_pointing_at_each_other_have_no_parent():
    """ZGLAAD 137/138."""
    entries = [
        _fragment("Example University / Hospital", 1, "T"),
        _fragment("University", 0, "T"),
    ]
    assert resolve_parent(entries, 0) is None
    merge_fragment_text(entries)
    assert _texts(entries) == ["Example University / Hospital", "University"]
    assert entries[0][SKIPPED_FIELD] == SKIP_NO_PARENT


def test_a_chain_that_turns_back_has_no_parent():
    """0 points forward to 2, which points back to 1: not one direction."""
    entries = [_fragment("tail", 2), _entry("Record"), _fragment("middle", 1)]
    assert resolve_parent(entries, 2) == 1
    assert resolve_parent(entries, 0) is None


def test_an_unusable_fragment_of_has_no_parent():
    for target in (5, -1, True, "0", None):
        entries = [_entry("Record"), _fragment("tail", target)]
        assert merge_skip_reason(entries, 1) == SKIP_NO_PARENT, target


def test_text_the_parent_already_holds_is_not_copied_twice():
    entries = [
        _fragment("Examplozumab", 1, "M2B"),
        _entry("Trial of Examplozumab in adults", "M2B"),
    ]
    _, stats = merge_fragment_text(entries)
    assert entries[1]["text"] == "Trial of Examplozumab in adults"
    assert entries[0][MERGED_FLAG] is True
    assert stats["fragments_already_in_parent"] == 1 and stats["fragments_merged"] == 0


def test_a_replay_over_merged_output_changes_nothing():
    entries = [_entry("Grand Rounds: Rare Tumours of the"), _fragment("Lower Limb", 0)]
    merge_fragment_text(entries)
    _, stats = merge_fragment_text(entries)
    assert entries[0]["text"] == "Grand Rounds: Rare Tumours of the Lower Limb"
    assert stats["fragments_merged"] == 0 and stats["fragments_already_in_parent"] == 1


def test_fragment_text_in_parent_ignores_space_and_case():
    entries = [
        _entry("Lecture on SPINDLE  cell tumours"),
        _fragment("spindle cell", 0),
        _fragment("Lost", 0),
    ]
    assert fragment_text_in_parent(entries, 1) is True
    assert fragment_text_in_parent(entries, 2) is False


def test_stage4_input_holds_the_fragment_once_and_no_stamp_moves():
    """The #1365 proof shape: stamp, then stage 4's fragment skip. The
    merged text reaches the one record stage 4 extracts, and the context
    stamp over the children of a T heading is the same before and after."""
    entries = [
        _entry("Example Medical Society:", "T", hierarchy=["SERVICE"]),
        _entry("Chair, Programme Committee 2010", "Q1", hierarchy=["SERVICE"]),
        _fragment("Springfield, IL", 1, "Q1"),
        _entry("Member, Awards Committee 2012", "Q1", hierarchy=["SERVICE"]),
    ]
    for entry in entries:
        entry["hierarchy"] = ["SERVICE"]
    before = stamp_context_headings(entries)
    merge_fragment_text(entries)
    after = stamp_context_headings(entries)
    kept = [e for e in after if not e.get("is_fragment")]
    assert [e["text"] for e in kept][
        1
    ] == "Chair, Programme Committee 2010 Springfield, IL"
    assert [e.get("context_heading") for e in after] == [
        e.get("context_heading") for e in before
    ]
    assert sum("Springfield" in e["text"] for e in kept) == 1


def test_stage4_input_holds_a_released_line_as_its_own_entry():
    """Stage 4's filter is unchanged: a released line passes it because it is
    no longer a fragment, and the record it was attached to is untouched."""
    entries = [
        _entry("Current position: Instructor, Example College 2018", "N3B"),
        _fragment("Current position: Fellow, Example Hospital", 0, "N3B"),
    ]
    merge_fragment_text(entries)
    kept = [
        e for e in stamp_context_headings(entries)
        if not e.get("is_fragment") and not e.get("is_duplicate")
    ]
    assert [e["text"] for e in kept] == [
        "Current position: Instructor, Example College 2018",
        "Current position: Fellow, Example Hospital",
    ]
