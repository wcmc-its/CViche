"""Tests for core/validators/reasoning_consistency_checker.py (#626).

This module had no test file; this is its first. Drives the same entry point
stage 3b calls (apply_reasoning_corrections), not just the code list.
"""

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.core.validators.reasoning_consistency_checker import (
    apply_reasoning_corrections,
)


def test_reasoning_pointing_at_c3_records_c3_conflict_on_generic_c():
    entries = [{
        "text": "Clinical Fellow, Example Hospital, 2019-2021",
        "taxonomy_code": "C",
        "classification_reasoning": "A clinical fellowship, so C3 is appropriate.",
    }]
    corrected, stats = apply_reasoning_corrections(entries)
    # A parent->child refinement scores 0.75, below the 0.80 auto-apply bar,
    # so the code is kept but the C3 suggestion is now recorded.
    assert corrected[0]["taxonomy_code"] == "C"
    assert stats["conflicts_found"] == 1
    assert corrected[0]["reasoning_conflict_detected"]["suggested_code"] == "C3"


def test_reasoning_pointing_at_c3_corrects_a_mismatched_sibling():
    entries = [{
        "text": "Fellow in Cardiology, Example Hospital",
        "taxonomy_code": "C2",
        "classification_reasoning": "Fellowship rather than residency; should be C3.",
    }]
    corrected, _ = apply_reasoning_corrections(entries)
    assert corrected[0]["taxonomy_code"] == "C3"


def _code_after(code: str, reasoning: str) -> str:
    entries = [{"text": "x", "taxonomy_code": code, "classification_reasoning": reasoning}]
    return apply_reasoning_corrections(entries)[0][0]["taxonomy_code"]


def test_negated_mention_does_not_override():
    # Corpus: 20 of 35 overrides moved N/A placeholders out of T this way.
    assert _code_after("T", "[T-validation confirmed] N/A placeholder with no patent content to classify as M2D") == "T"
    assert _code_after("T", "Too incomplete to classify as S1 or S2.") == "T"
    assert _code_after("S4", "This fits S4. The fragmentary nature is not a reason to classify as T.") == "S4"


def test_article_a_is_not_code_a():
    assert _code_after("C", "Training position; classify as a clinical fellowship.") == "C"


def test_conditional_mention_does_not_override():
    assert _code_after("T", "Should be S7 only if these are submitted manuscripts; as written, a planning note.") == "T"


def test_last_mention_is_the_conclusion():
    assert _code_after("B2", "Formal degree should be B1, but listed under professional development; classify as B2 given context") == "B2"


def test_plain_suggestion_still_overrides():
    assert _code_after("S1", "Original research letter, but actually a case report → S6") == "S6"
    assert _code_after("S2", "[T-validation confirmed] Only a journal URL. T is appropriate for incomplete entries.") == "T"
