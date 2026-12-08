"""Tests for core/validators/invited_talk_corrector.py (S8 -> R for invited talks).

Fixtures are synthetic: invented names, titles and meetings.
"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.core.validators.invited_talk_corrector import correct_invited_talk  # noqa: E402

ABSTRACTS = ["Bibliography", "Selected Abstracts"]
TALKS = ["Presentations", "National"]

AUTHORED_PLENARY = (
    "12. Doe JA, Roe KB, Poe M, Moe T. Marker X Predicts Outcome in a Phase 3 Trial. "
    "Plenary Presentation. Example Society Annual Symposium, March 2015."
)


def _s8(text: str, hierarchy: list[str]) -> dict:
    return {"taxonomy_code": "S8", "text": text, "hierarchy": hierarchy}


def test_an_authored_plenary_abstract_under_abstracts_keeps_s8():
    """KYRYIJ-17: the bare word 'Plenary' on an authored abstract under abstracts."""
    entry = correct_invited_talk(_s8(AUTHORED_PLENARY, ABSTRACTS))
    assert entry["taxonomy_code"] == "S8"
    assert "invited_talk_correction" not in entry


def test_an_authored_keynote_abstract_with_et_al_keeps_s8():
    text = "Doe J, et al. A Study of Y. Keynote session, Example Congress, 2019."
    assert correct_invited_talk(_s8(text, ["Abstracts"]))["taxonomy_code"] == "S8"


def test_the_same_plenary_line_outside_an_abstracts_heading_still_flips():
    entry = correct_invited_talk(_s8(AUTHORED_PLENARY, TALKS))
    assert entry["taxonomy_code"] == "R"
    assert entry["original_taxonomy_code"] == "S8"


def test_a_plenary_line_without_a_byline_under_abstracts_still_flips():
    text = "Plenary Lecture: Marker X in Practice. Example Society Annual Symposium, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_a_single_author_plenary_under_abstracts_still_flips():
    """One name-and-initials is as often a place ('<City> NY,'), so it is not a byline."""
    text = "Doe JA, Marker X Predicts Outcome. Plenary Presentation, Example Symposium, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_a_place_with_dc_initials_is_not_an_author():
    text = ("Marker X in Practice. Plenary Presentation, Example Symposium, "
            "Washington, D.C., Roe KB, 2015.")
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_another_invited_cue_under_abstracts_still_flips():
    text = "Doe JA, Roe KB, Poe M. Marker X. Invited Talk, plenary session, Example Symposium, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_the_byline_must_be_on_the_cue_line():
    text = "Doe JA, Roe KB, Poe M. Marker X Predicts Outcome.\nPlenary Lecture, Example Symposium, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_a_non_s8_entry_is_left_alone():
    entry = {"taxonomy_code": "S1", "text": AUTHORED_PLENARY, "hierarchy": TALKS}
    assert correct_invited_talk(entry) is entry


def test_a_dotted_byline_of_exactly_two_authors_keeps_s8():
    text = ("54.* Doe, J.A. and Roe, K.B. Marker X in Children. Pediat. Res. 14:582, 1980. "
            "Presented at the Combined Plenary Session, Example City, 1980.")
    assert correct_invited_talk(_s8(text, ["Abstract"]))["taxonomy_code"] == "S8"


def test_an_accented_two_author_byline_keeps_s8():
    text = "Ñúñez JA, Øster KB. Marker X. Plenary Presentation, Example Symposium, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "S8"


def test_a_full_name_byline_with_middle_initials_keeps_s8():
    text = ("Jan Doe, Kim B. Roe, Lee C. Poe. “Marker X.” Example Week 2016, "
            "Presidential Plenary presentation.")
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "S8"


def test_an_abstract_body_line_without_a_cue_does_not_need_a_byline():
    text = AUTHORED_PLENARY + "\nBackground: marker X was measured in every arm."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "S8"


def test_every_cue_line_needs_a_byline():
    text = AUTHORED_PLENARY + "\nPlenary Lecture, Example Society, 2016."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_an_entry_without_a_hierarchy_still_flips():
    entry = correct_invited_talk({"taxonomy_code": "S8", "text": AUTHORED_PLENARY})
    assert entry["taxonomy_code"] == "R"


def test_places_after_the_cue_are_not_a_byline():
    text = ("Plenary Lecture: Marker X. Example Society, Boston MA, 2015; "
            "Example Society, Chicago IL, 2016.")
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_society_acronyms_after_the_cue_are_not_a_byline():
    for cue in ("Plenary Speaker", "keynote speaker"):
        text = f"{cue}, Example Congress ESC, Annual Meeting AAN, 2015."
        assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R", cue


def test_moderators_named_after_the_cue_are_not_a_byline():
    text = "Keynote Speaker: Marker X in Practice. Example Symposium. Moderators: Roe KB, Poe M."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_an_invited_plenary_still_flips():
    text = "Doe JA, Roe KB, Poe M. Marker X. Example Symposium, 2015. Invited plenary presentation."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_places_before_the_cue_but_after_the_opening_names_are_not_a_byline():
    text = "Example Society, Boston MA, 2015 and Chicago IL, 2016: Plenary Lecture on Marker X."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_a_dc_place_in_the_opening_names_is_not_a_second_author():
    text = "Doe JA, Washington, D.C. Plenary Lecture, Example Symposium, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_grand_rounds_beside_a_plenary_still_flips():
    text = "Doe JA, Roe KB, Poe M. Marker X. Plenary Grand Rounds, Example Hospital, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_a_lowercase_or_all_caps_plenary_without_a_byline_still_flips():
    for cue in ("plenary lecture", "PLENARY LECTURE"):
        text = f"{cue}: Marker X in practice. Example Society Annual Symposium, 2015."
        assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R", cue


def test_et_al_after_the_cue_is_not_a_byline():
    text = "Keynote Speaker: Marker X in Practice. Example Symposium. Moderators: Roe KB et al."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_a_short_title_after_a_single_author_is_not_a_second_author():
    for title in ("Vitamin D", "Vitamin D and Hepatitis C"):
        text = f"Doe JA. {title}. Plenary Lecture, Example Symposium, 2015."
        assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R", title


def test_an_undotted_byline_joined_by_and_keeps_s8():
    text = "Doe J and Roe KB. Marker X. Plenary Presentation, Example Symposium, 2019."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "S8"
