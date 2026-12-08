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


def _s8(text: str, hierarchy: list[str] | None) -> dict:
    return {"taxonomy_code": "S8", "text": text, "hierarchy": hierarchy}


def test_an_authored_plenary_abstract_under_abstracts_keeps_s8():
    """KYRYIJ-17: the bare word 'Plenary' on an abstract filed under abstracts."""
    entry = correct_invited_talk(_s8(AUTHORED_PLENARY, ABSTRACTS))
    assert entry["taxonomy_code"] == "S8"
    assert "invited_talk_correction" not in entry


def test_a_lowercase_or_all_caps_session_cue_under_abstracts_keeps_s8():
    for cue in ("plenary lecture", "PLENARY LECTURE", "keynote session", "KEYNOTE", "Plenary Keynote"):
        text = f"Doe JA. Marker X in practice. {cue}, Example Symposium, 2015."
        assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "S8", cue


def test_a_single_author_plenary_under_abstracts_keeps_s8():
    """Judgement call: the old corrector flipped this to R; the heading now wins."""
    text = "Doe JA. Marker X Predicts Outcome. Plenary Presentation, Example Symposium, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "S8"


def test_an_invited_plenary_under_abstracts_still_flips():
    for cue in ("Invited Plenary", "INVITED plenary presentation"):
        text = f"Doe JA, Roe KB. Marker X. {cue}, Example Symposium, 2015."
        entry = correct_invited_talk(_s8(text, ABSTRACTS))
        assert entry["taxonomy_code"] == "R", cue
        assert entry["original_taxonomy_code"] == "S8"


def test_grand_rounds_beside_a_plenary_under_abstracts_still_flips():
    text = "Doe JA, Roe KB, Poe M. Marker X. Plenary Grand Rounds, Example Hospital, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_another_cue_alone_under_abstracts_still_flips():
    text = "Doe JA. Marker X. Grand Rounds, Example Hospital, 2015."
    assert correct_invited_talk(_s8(text, ABSTRACTS))["taxonomy_code"] == "R"


def test_a_plenary_under_a_talks_heading_still_flips():
    entry = correct_invited_talk(_s8(AUTHORED_PLENARY, TALKS))
    assert entry["taxonomy_code"] == "R"
    assert entry["original_taxonomy_code"] == "S8"


def test_a_missing_or_none_hierarchy_does_not_crash_and_still_flips():
    for entry in (_s8(AUTHORED_PLENARY, None), {"taxonomy_code": "S8", "text": AUTHORED_PLENARY}):
        assert correct_invited_talk(entry)["taxonomy_code"] == "R"


def test_a_non_s8_entry_is_left_alone():
    entry = {"taxonomy_code": "S1", "text": AUTHORED_PLENARY, "hierarchy": ABSTRACTS}
    assert correct_invited_talk(entry) is entry
