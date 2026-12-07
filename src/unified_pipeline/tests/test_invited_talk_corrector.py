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
