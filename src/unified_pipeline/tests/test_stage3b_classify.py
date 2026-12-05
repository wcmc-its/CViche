"""Targeted tests for stage3b/classify.py functions not already covered by
test_stage_3b_batch_decomposition.py / test_stage_3b_batch_index_mapping.py /
test_stage_3b_fallback_surfacing.py (#522 review follow-up).

Two things every classification-shaped function here shares, because the
model is called with response_format={"type": "json_object"} and no schema:

- A code the model returns is untrusted input and must be checked against
  the actual taxonomy before it is persisted as a real classification (a
  hallucinated/typo'd code must fall back, never pass through).
- A confidence the model returns must be clamped to [0.0, 1.0], not merely
  coerced to *some* float.

Self-contained: call_llm stubbed at stage3b.classify (#496), no network/DB.
"""
import json
import logging
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import unified_pipeline.stage3b.classify as classify  # noqa: E402
from unified_pipeline.stage3b.context import TaxonomyContext  # noqa: E402
from unified_pipeline.stage3b.io import GROUP_YEAR_KEY  # noqa: E402


def _taxonomy(codes=("H", "T", "S1", "M1", "M2A")):
    return {"codes": [{"code": c, "label": c} for c in codes]}


def _context(codes=("H",)):
    return TaxonomyContext(meta_section={
        "title": "SECTION",
        "taxonomy_options": [{"code": c, "confidence": 0.9} for c in codes],
    })


def _entry(text, hierarchy=("HONORS AND AWARDS",)):
    return {"text": text, "hierarchy": list(hierarchy)}


def _llm_response(classifications, **extra):
    body = {
        "content": json.dumps({"classifications": classifications}),
        "prompt_tokens": 10, "completion_tokens": 5, "cost": 0.001,
        "model": "test-model",
    }
    body.update(extra)
    return body


# ---------------------------------------------------------------------------
# _build_taxonomy_ref_for_batch
# ---------------------------------------------------------------------------

def test_no_suggested_codes_uses_full_taxonomy():
    """No hierarchy suggestions -> every code in the taxonomy is rendered,
    with no context_codes to give disambiguation notes to."""
    codes, ref = classify._build_taxonomy_ref_for_batch(TaxonomyContext(), _taxonomy())
    assert codes == []
    for c in ("H", "T", "S1", "M1", "M2A"):
        assert f"{c}:" in ref


def test_one_family_five_or_fewer_uses_filtered_taxonomy():
    """A single suggested family (<=5 families total) filters the rendered
    taxonomy down to that family plus the always-included H/T."""
    codes, ref = classify._build_taxonomy_ref_for_batch(
        _context(["S1"]), _taxonomy(("H", "T", "S1", "M1", "M2A"))
    )
    assert codes == ["S1"]
    assert "S1:" in ref and "H:" in ref and "T:" in ref
    assert "M1:" not in ref and "M2A:" not in ref


def test_more_than_five_families_uses_full_taxonomy():
    """Six distinct suggested families crosses the "<=5" cutoff, so the
    filter is skipped entirely and every code is rendered."""
    six_families = ["S1", "H", "M1", "D1", "Q1", "T1"]
    codes, ref = classify._build_taxonomy_ref_for_batch(
        _context(six_families), _taxonomy(("H", "T", "S1", "M1", "D1", "Q1", "T1", "M2A"))
    )
    assert set(codes) == set(six_families)
    for c in ("H", "T", "S1", "M1", "D1", "Q1", "T1", "M2A"):
        assert f"{c}:" in ref


def test_suggested_codes_are_passed_as_context_codes_for_disambiguation():
    """Suggested codes get full disambiguation notes (WATCH OUT/KEY RULES),
    not just a bare listing."""
    taxonomy = {"codes": [
        {"code": "S1", "label": "Original research", "common_confusions": ["Confused with S2"]},
        {"code": "H", "label": "Honors"},
        {"code": "T", "label": "Other"},
    ]}
    _, ref = classify._build_taxonomy_ref_for_batch(_context(["S1"]), taxonomy)
    assert "WATCH OUT" in ref
    assert "Confused with S2" in ref


def test_empty_taxonomy_does_not_crash():
    """A taxonomy with no "codes" key at all renders an empty reference
    instead of raising."""
    codes, ref = classify._build_taxonomy_ref_for_batch(_context(["S1"]), {})
    assert codes == ["S1"]
    assert ref == ""


def test_taxonomy_context_raising_propagates():
    """This call has no try/except around it -- a broken TaxonomyContext
    must fail loudly here, not be silently swallowed into an empty result."""
    class _BrokenContext:
        def get_all_suggested_codes(self):
            raise RuntimeError("context lookup exploded")

    with pytest.raises(RuntimeError, match="context lookup exploded"):
        classify._build_taxonomy_ref_for_batch(_BrokenContext(), _taxonomy())


def test_malformed_taxonomy_entries_are_skipped_not_a_crash():
    """A non-empty taxonomy with corrupt entries (missing "code", missing
    "label", non-string "code") must not crash _build_taxonomy_ref_for_batch
    itself, not just its delegate: build_taxonomy_codes_for_prompt skips and
    logs each malformed entry (see its docstring), and this drives that same
    malformed taxonomy through _build_taxonomy_ref_for_batch rather than
    calling the delegate directly (test_stage3b_taxonomy_render.py already
    covers the delegate in isolation)."""
    taxonomy = {"codes": [
        {"label": "No code"},  # missing "code"
        {"code": "S1"},  # missing "label"
        {"code": 123, "label": "Non-string code"},
        {"code": "H", "label": "Honors"},
    ]}
    codes, ref = classify._build_taxonomy_ref_for_batch(_context(["H"]), taxonomy)
    assert codes == ["H"]
    assert ref == "H: Honors"


def test_context_returns_malformed_codes_does_not_crash():
    """get_all_suggested_codes() returning malformed entries (empty string,
    a non-string) alongside a valid code must not crash on `c[0]`
    (IndexError for "", TypeError for 123) -- those entries are filtered
    before the family lookup, and the function still returns a usable
    taxonomy_ref built from the surviving valid code."""
    class _MalformedCodesContext:
        def get_all_suggested_codes(self):
            return ["", 123, "S1"]

    codes, ref = classify._build_taxonomy_ref_for_batch(
        _MalformedCodesContext(), _taxonomy(("H", "T", "S1"))
    )
    assert codes == ["S1"]
    assert "S1:" in ref


# ---------------------------------------------------------------------------
# classify_entries_batch / _classify_one_batch -- taxonomy + confidence
# validation on LLM output (untrusted input)
# ---------------------------------------------------------------------------

def test_unknown_taxonomy_code_falls_back_instead_of_persisting(monkeypatch, caplog):
    """The LLM answering with a code that doesn't exist in the taxonomy must
    not be persisted as a real classification -- it's a hallucination."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "code": "ZZ99", "confidence": 0.9}]
    ))

    with caplog.at_level(logging.WARNING, logger=classify.logger.name):
        results, stats = classify.classify_entries_batch(
            [_entry("Dean's Award, 2015")], _context(["H"]), _taxonomy()
        )

    assert results[0]["taxonomy_code"] == "H"  # falls back to the suggested code, not ZZ99
    # Tagged distinctly from a clean "llm" classification -- CODING_STANDARDS.md
    # #5.3/#5.10: a rejected/degraded result must be visible in the artifact
    # itself, not only in a log line the artifact's own consumer never reads.
    assert results[0]["classification_source"] == "llm_invalid_code"
    assert stats["invalid_code_entries"] == 1
    assert stats["llm_classified"] == 0
    assert any("unknown taxonomy code" in r.getMessage() for r in caplog.records)


def test_retired_trial_code_is_rewritten_to_current_funding_not_rejected(monkeypatch):
    """#291: M4A is gone from the taxonomy, but a model that still answers
    with it named a real clinical trial. It files as M2A (the date rule moves
    a finished one to M2B later), not as an unknown-code fallback."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "code": "M4A", "confidence": 0.9}]
    ))

    results, stats = classify.classify_entries_batch(
        [_entry("Site PI, invented Phase II trial", ("CLINICAL TRIALS",))],
        _context(["H"]), _taxonomy()
    )

    assert results[0]["taxonomy_code"] == "M2A"
    assert results[0]["classification_source"] == "llm"
    assert stats["invalid_code_entries"] == 0


def test_confidence_above_one_clamps_to_default(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "code": "S1", "confidence": 5.0}]
    ))
    results, _ = classify.classify_entries_batch(
        [_entry("A publication")], _context(["S1"]), _taxonomy()
    )
    assert results[0]["taxonomy_confidence"] == 0.5


def test_confidence_below_zero_clamps_to_default(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "code": "S1", "confidence": -0.2}]
    ))
    results, _ = classify.classify_entries_batch(
        [_entry("A publication")], _context(["S1"]), _taxonomy()
    )
    assert results[0]["taxonomy_confidence"] == 0.5


def test_string_confidence_converts_correctly(monkeypatch):
    """The LLM call uses response_format={"type": "json_object"} with no
    schema, so a numeric confidence can come back stringified. _safe_float
    must parse it, not just accept values that are already float/int."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "code": "S1", "confidence": "0.85"}]
    ))
    results, _ = classify.classify_entries_batch(
        [_entry("A publication")], _context(["S1"]), _taxonomy()
    )
    assert results[0]["taxonomy_confidence"] == 0.85
    assert results[0]["classification_source"] == "llm"


def test_confidence_non_numeric_falls_back_to_default(monkeypatch):
    """Distinct from test_confidence_above_one/below_zero_clamps_to_default,
    which use in-range-type floats merely out of the [0, 1] bound: this
    supplies a confidence _safe_float cannot parse into a float AT ALL, and
    must still fall back to the default rather than raising or persisting
    garbage."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "code": "S1", "confidence": "high"}]
    ))
    results, _ = classify.classify_entries_batch(
        [_entry("A publication")], _context(["S1"]), _taxonomy()
    )
    assert results[0]["taxonomy_confidence"] == 0.5
    assert results[0]["classification_source"] == "llm"


def test_missing_confidence_key_gets_default(monkeypatch):
    """No "confidence" key at all (as opposed to a present-but-invalid one)
    must default the same way."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "code": "S1"}]
    ))
    results, _ = classify.classify_entries_batch(
        [_entry("A publication")], _context(["S1"]), _taxonomy()
    )
    assert results[0]["taxonomy_confidence"] == 0.5
    assert results[0]["classification_source"] == "llm"


def test_missing_code_key_falls_back_and_is_tagged_invalid(monkeypatch):
    """A classification object with "index" present but "code" absent must
    coalesce to the suggested fallback code -- and, since the LLM did not
    actually supply a usable code, must be tagged distinctly from a clean
    classification rather than persisted as classification_source "llm"
    (CODING_STANDARDS.md #5.3/#5.10: a degraded result has to be visible in
    the artifact itself, not only in a log line)."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "confidence": 0.9}]
    ))
    results, stats = classify.classify_entries_batch(
        [_entry("A publication")], _context(["S1"]), _taxonomy()
    )
    assert results[0]["taxonomy_code"] == "S1"
    assert results[0]["classification_source"] == "llm_invalid_code"
    assert stats["invalid_code_entries"] == 1
    assert stats["llm_classified"] == 0


def test_no_suggested_code_falls_back_to_t_on_every_path(monkeypatch):
    """#608: with no code suggested by the context, all four fallbacks land
    on T -- an all-empty batch (no LLM call), an empty entry beside real
    ones, an unknown code, and an index the model left out."""
    calls = []

    def fake(**kw):
        calls.append(kw)
        return _llm_response([{"index": 1, "code": "ZZ99", "confidence": 0.9}])

    monkeypatch.setattr(classify, "call_llm", fake)
    entries = [_entry(""), _entry("Unknown-code line"), _entry("Omitted line"),
               _entry(""), _entry("")]
    results, _ = classify.classify_entries_batch(entries, TaxonomyContext(), _taxonomy(), batch_size=3)
    assert len(calls) == 1
    assert [(r["taxonomy_code"], r["classification_source"]) for r in results] == [
        ("T", "empty_entry"), ("T", "llm_invalid_code"), ("T", "fallback"),
        ("T", "empty_entry"), ("T", "empty_entry"),
    ]


def test_entry_with_non_string_text_degrades_instead_of_crashing(monkeypatch):
    """An entry whose "text" field is present but non-string (e.g. an
    explicit None) must not crash _classify_one_batch's bare .strip() calls
    (classify.py's _entry_text guard) -- it degrades to the same
    "empty_entry" treatment a genuinely blank/absent text already gets, and
    the rest of the batch classifies normally instead of the whole batch
    crashing over one malformed entry."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 1, "code": "H", "confidence": 0.9}]
    ))
    entries = [
        {"text": None, "hierarchy": ["HONORS AND AWARDS"]},
        _entry("Dean's Award, 2015"),
    ]
    results, _ = classify.classify_entries_batch(entries, _context(["H"]), _taxonomy())

    assert results[0]["classification_source"] == "empty_entry"
    assert results[1]["classification_source"] == "llm"
    assert results[1]["taxonomy_code"] == "H"


def test_batch_size_larger_than_entries_still_classifies_everything(monkeypatch):
    """A single oversized batch is just one batch, not an error."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(
        [{"index": 0, "code": "H", "confidence": 0.9}, {"index": 1, "code": "H", "confidence": 0.8}]
    ))
    results, stats = classify.classify_entries_batch(
        [_entry("Award A"), _entry("Award B")], _context(["H"]), _taxonomy(), batch_size=1000
    )
    assert stats["llm_batches"] == 1
    assert [r["taxonomy_code"] for r in results] == ["H", "H"]


# ---------------------------------------------------------------------------
# group_entries_by_hierarchy
# ---------------------------------------------------------------------------

def test_one_hierarchy_produces_a_single_group():
    """Every entry sharing exactly ONE non-empty hierarchy path, isolated
    from test_multiple_hierarchies_produce_separate_groups_and_same_hierarchy_merges
    below, whose fixture deliberately uses TWO hierarchy values (that's how
    it also proves "same hierarchy merges") and so never puts the function
    through an input where only one group is ever formed."""
    entries = [_entry("A", ["HONORS"]), _entry("B", ["HONORS"])]
    groups = classify.group_entries_by_hierarchy(entries)
    assert list(groups.keys()) == ["HONORS"]
    assert len(groups["HONORS"]) == 2


def test_multiple_hierarchies_produce_separate_groups_and_same_hierarchy_merges():
    entries = [
        _entry("A", ["HONORS"]),
        _entry("B", ["SERVICE"]),
        _entry("C", ["HONORS"]),
    ]
    groups = classify.group_entries_by_hierarchy(entries)
    assert set(groups.keys()) == {"HONORS", "SERVICE"}
    assert len(groups["HONORS"]) == 2
    assert len(groups["SERVICE"]) == 1


def test_empty_hierarchy_groups_under_no_hierarchy_key():
    groups = classify.group_entries_by_hierarchy([_entry("A", [])])
    assert list(groups.keys()) == ["(no hierarchy)"]


def test_hierarchy_none_does_not_crash():
    """entry.get("hierarchy", []) returns None (not the default) when the
    key is present with an explicit None value -- must not crash."""
    groups = classify.group_entries_by_hierarchy([{"text": "A", "hierarchy": None}])
    assert list(groups.keys()) == ["(no hierarchy)"]


def test_non_string_hierarchy_values_do_not_crash():
    """" > ".join() raises TypeError on a non-string element; hierarchy
    values are coerced to str rather than assumed to already be strings."""
    groups = classify.group_entries_by_hierarchy([{"text": "A", "hierarchy": [2020, "Awards"]}])
    assert "2020 > Awards" in groups


# ---------------------------------------------------------------------------
# validate_t_classifications
# ---------------------------------------------------------------------------

def _t_entry(text="Some miscellaneous item"):
    return {"text": text, "hierarchy": ["OTHER"], "taxonomy_code": "T"}


def test_t_entry_reclassified_and_input_list_not_mutated(monkeypatch):
    original = [_t_entry()]
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps([{"entry_index": 0, "new_code": "S1", "confidence": 0.85, "reasoning": "it's research"}])
    })

    updated, stats = classify.validate_t_classifications(original, _taxonomy())

    assert updated[0]["taxonomy_code"] == "S1"
    assert updated[0]["taxonomy_confidence"] == 0.85
    assert stats["t_entries_reclassified"] == 1
    # The caller's own list/dicts are untouched -- validate_t_classifications
    # returns copies, it does not mutate in place.
    assert original[0]["taxonomy_code"] == "T"
    assert updated is not original
    assert updated[0] is not original[0]


def test_t_entry_reclassified_to_a_retired_trial_code_lands_on_m2a(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps([{"entry_index": 0, "new_code": "M4B", "confidence": 0.8}])
    })

    updated, _ = classify.validate_t_classifications([_t_entry()], _taxonomy())

    assert updated[0]["taxonomy_code"] == "M2A"


def test_t_entry_confirmed_stays_t_and_input_not_mutated(monkeypatch):
    original = [_t_entry()]
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps([{"entry_index": 0, "new_code": "T", "confidence": 0.6, "reasoning": "truly misc"}])
    })

    updated, stats = classify.validate_t_classifications(original, _taxonomy())

    assert updated[0]["taxonomy_code"] == "T"
    assert "confirmed" in updated[0]["classification_reasoning"]
    assert stats["t_entries_reclassified"] == 0
    assert original[0].get("classification_reasoning") is None


def test_wrapped_results_key_response(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps({"results": [{"entry_index": 0, "new_code": "S1", "confidence": 0.9}]})
    })
    updated, stats = classify.validate_t_classifications([_t_entry()], _taxonomy())
    assert updated[0]["taxonomy_code"] == "S1"
    assert stats["t_entries_reclassified"] == 1


def test_unrecognized_wrapper_object_is_treated_as_no_reclassifications(monkeypatch, caplog):
    """The removed "first dict value" fallback used to guess at an unexpected
    shape instead of treating it as invalid -- pin the safe behavior."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps({"totally_unexpected_key": [{"entry_index": 0, "new_code": "S1"}]})
    })

    with caplog.at_level(logging.WARNING, logger=classify.logger.name):
        updated, stats = classify.validate_t_classifications([_t_entry()], _taxonomy())

    assert updated[0]["taxonomy_code"] == "T"
    assert stats["t_entries_reclassified"] == 0
    assert any("none of results/entries/classifications" in r.getMessage() for r in caplog.records)


def test_boolean_entry_index_is_rejected(monkeypatch):
    """bool is a subclass of int -- entry_index=True must not be treated as
    a valid integer index into entries."""
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps([{"entry_index": True, "new_code": "S1", "confidence": 0.9}])
    })
    updated, stats = classify.validate_t_classifications([_t_entry()], _taxonomy())
    assert updated[0]["taxonomy_code"] == "T"
    assert stats["t_entries_reclassified"] == 0


def test_unknown_new_code_falls_back_to_t(monkeypatch, caplog):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps([{"entry_index": 0, "new_code": "NOPE", "confidence": 0.9}])
    })
    with caplog.at_level(logging.WARNING, logger=classify.logger.name):
        updated, stats = classify.validate_t_classifications([_t_entry()], _taxonomy())
    assert updated[0]["taxonomy_code"] == "T"
    assert stats["t_entries_reclassified"] == 0
    assert any("unknown taxonomy" in r.getMessage() for r in caplog.records)
    # Reads as a rejected hallucination in the artifact, not as genuine
    # T-validation agreement -- the two are different outcomes.
    assert "unknown code rejected" in updated[0]["classification_reasoning"]
    assert "confirmed" not in updated[0]["classification_reasoning"]


def test_llm_raise_leaves_entries_untouched_and_logs_via_logger(monkeypatch, caplog):
    def _boom(**kw):
        raise RuntimeError("provider outage")
    monkeypatch.setattr(classify, "call_llm", _boom)

    original = [_t_entry()]
    with caplog.at_level(logging.ERROR, logger=classify.logger.name):
        updated, stats = classify.validate_t_classifications(original, _taxonomy())

    assert updated == original
    assert stats["t_entries_reclassified"] == 0
    assert stats["cost"] == 0.0
    assert any("T-validation failed" in r.getMessage() for r in caplog.records)


def test_no_t_entries_short_circuits_without_calling_llm(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: (_ for _ in ()).throw(
        AssertionError("call_llm must not be invoked when there are no T entries")
    ))
    updated, stats = classify.validate_t_classifications(
        [{"text": "x", "taxonomy_code": "H"}], _taxonomy()
    )
    assert stats == {"t_entries_reviewed": 0, "t_entries_reclassified": 0, "cost": 0.0}


# ---------------------------------------------------------------------------
# reconnect_fragments
# ---------------------------------------------------------------------------

def _fragment_setup():
    """One position entry followed by an orphaned location fragment classified
    as T -- the canonical fragment shape from the docstring examples."""
    return [
        {"text": "Assistant Professor, Ohio State University", "taxonomy_code": "D1",
         "taxonomy_confidence": 0.9, "hierarchy": ["POSITIONS"]},
        {"text": "Columbus, OH", "taxonomy_code": "T", "taxonomy_confidence": 0.4,
         "hierarchy": ["POSITIONS"]},
    ]


def test_fragment_reconnected_to_previous(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps({"fragments": [{"index": 1, "belongs_to": "previous", "reasoning": "location"}]})
    })
    entries, stats = classify.reconnect_fragments(_fragment_setup())
    assert entries[1]["taxonomy_code"] == "D1"
    assert entries[1]["is_fragment"] is True
    assert stats["fragments_reconnected"] == 1


def test_fragment_confirmed_standalone_is_not_reconnected(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps({"fragments": [{"index": 1, "belongs_to": "standalone", "reasoning": "unrelated"}]})
    })
    entries, stats = classify.reconnect_fragments(_fragment_setup())
    assert entries[1]["taxonomy_code"] == "T"
    assert stats["fragments_reconnected"] == 0


def test_no_fragment_candidates_short_circuits(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: (_ for _ in ()).throw(
        AssertionError("call_llm must not be invoked with no fragment candidates")
    ))
    entries, stats = classify.reconnect_fragments([{"text": "x", "taxonomy_code": "H"}])
    assert stats == {"fragments_reviewed": 0, "fragments_reconnected": 0, "cost": 0.0}


def test_boolean_fragment_index_is_rejected(monkeypatch):
    monkeypatch.setattr(classify, "call_llm", lambda **kw: _llm_response(None) | {
        "content": json.dumps({"fragments": [{"index": True, "belongs_to": "previous"}]})
    })
    entries, stats = classify.reconnect_fragments(_fragment_setup())
    assert entries[1]["taxonomy_code"] == "T"
    assert stats["fragments_reconnected"] == 0


def test_llm_raise_logs_via_logger_not_print(monkeypatch, caplog):
    def _boom(**kw):
        raise RuntimeError("provider outage")
    monkeypatch.setattr(classify, "call_llm", _boom)

    with caplog.at_level(logging.ERROR, logger=classify.logger.name):
        entries, stats = classify.reconnect_fragments(_fragment_setup())

    assert stats["fragments_reconnected"] == 0
    assert any("fragment reconnection failed" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# detect_duplicates
# ---------------------------------------------------------------------------

def _dup_entry(text, code="S1"):
    return {"text": text, "taxonomy_code": code, "hierarchy": ["PUBLICATIONS"]}


def test_two_identical_entries_flagged_duplicate():
    entries = [
        _dup_entry("A randomized controlled trial of a new intervention for asthma"),
        _dup_entry("A randomized controlled trial of a new intervention for asthma"),
    ]
    updated, pairs = classify.detect_duplicates(entries)
    assert len(pairs) == 1
    assert updated[1]["is_duplicate"] is True
    assert "is_duplicate" not in updated[0]


def test_dissimilar_entries_are_not_flagged():
    entries = [
        _dup_entry("A randomized controlled trial of a new intervention for asthma"),
        _dup_entry("Editorial board member, Journal of Epidemiology, 2019 to present"),
    ]
    _, pairs = classify.detect_duplicates(entries)
    assert pairs == []


def test_short_text_excluded_from_comparison():
    """< 20 chars is excluded even if textually identical to another entry,
    so two short identical fragments must not be flagged."""
    entries = [_dup_entry("Short one"), _dup_entry("Short one")]
    _, pairs = classify.detect_duplicates(entries)
    assert pairs == []


def test_duplicates_differing_only_in_opening_punctuation_are_detected():
    """Regression test for the old prefix-bucketing bug: two entries that
    differ at the very start used to land in different first-100-char
    buckets and NEVER be compared. Every eligible pair is compared now, so a
    duplicate whose only difference is leading punctuation/spacing (a
    bullet, a dash) is still found."""
    shared = "a randomized trial of a new asthma intervention in children across three centers"
    entries = [
        _dup_entry("-- " + shared),
        _dup_entry("* " + shared),
    ]
    assert entries[0]["text"][:5] != entries[1]["text"][:5]

    _, pairs = classify.detect_duplicates(entries)
    assert len(pairs) == 1, "duplicates with different prefixes must still be compared"


def test_three_identical_entries_produce_two_pairs_and_keep_one_original():
    text = "A randomized controlled trial of a new intervention for pediatric asthma"
    entries = [_dup_entry(text), _dup_entry(text), _dup_entry(text)]
    updated, pairs = classify.detect_duplicates(entries)

    assert len(pairs) == 2
    assert updated[0].get("is_duplicate") is not True  # the original survives
    assert updated[1]["is_duplicate"] is True
    assert updated[2]["is_duplicate"] is True


def test_m2_preferred_over_t_when_marking_the_duplicate():
    text = "Funded research grant description that is long enough to compare properly here"
    entries = [_dup_entry(text, code="T"), _dup_entry(text, code="M2A")]
    updated, _ = classify.detect_duplicates(entries)
    # The T-coded entry is the worse classification -- it gets marked as the
    # duplicate, leaving the better-classified M2A entry as the survivor.
    assert updated[0].get("is_duplicate") is True
    assert "is_duplicate" not in updated[1]


# #1435: identical undated lines filed under two different years of one
# section are two events, not one record written twice.

_VENUE = "Quorvane Institute seminar series (Brellport)"
_OTHER_VENUE = "Talmisk Society winter colloquium (Ondevar)"


def _talk(text, hierarchy=("INVITED TALKS",), code="R"):
    return {"text": text, "taxonomy_code": code, "hierarchy": list(hierarchy)}


def _flags(entries):
    updated, _ = classify.detect_duplicates(entries)
    return [bool(e.get("is_duplicate")) for e in updated]


def test_same_venue_in_two_year_opened_groups_is_kept_twice():
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)"),
        _talk(_VENUE),
        _talk("2018 Vallomir Hospital grand rounds (Peskathe)"),
        _talk(_VENUE),
    ]
    assert _flags(entries) == [False, False, False, False]


def test_same_venue_twice_in_one_year_group_is_still_a_duplicate():
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)"),
        _talk(_VENUE),
        _talk(_OTHER_VENUE),
        _talk(_VENUE),
    ]
    assert _flags(entries) == [False, False, False, True]


def test_bare_year_lines_open_groups_and_colon_is_allowed():
    entries = [
        _talk("2011:"), _talk(_VENUE),
        _talk("2012"), _talk(_VENUE),
        _talk("1999 :"), _talk(_VENUE),
    ]
    assert _flags(entries) == [False] * 6


def test_year_heading_level_separates_groups():
    entries = [
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2016")),
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2017:")),
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2017:")),
    ]
    assert _flags(entries) == [False, False, True]


def test_hierarchy_level_that_only_starts_with_a_year_is_not_a_heading():
    entries = [
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2016 Morrowfen")),
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2017 Morrowfen")),
    ]
    assert _flags(entries) == [False, True]


def test_year_heading_level_wins_over_an_open_group_of_its_section():
    """A year-heading level dates the entry even after a year-opened line
    in the same section: the two twins below are 2016 and 2017, not both
    the open 2015 group."""
    entries = [
        _talk("2015 Zephrun Foundation lecture (Grenwick)"),
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2016")),
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2017")),
    ]
    assert _flags(entries) == [False, False, False]


def test_twins_in_two_sections_are_still_duplicates():
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)", hierarchy=("TALKS",)),
        _talk(_VENUE, hierarchy=("TALKS",)),
        _talk("2018 Vallomir Hospital grand rounds (Peskathe)", hierarchy=("SEMINARS",)),
        _talk(_VENUE, hierarchy=("SEMINARS",)),
    ]
    assert _flags(entries) == [False, False, False, True]


def test_year_opener_in_another_section_does_not_close_a_group():
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)", hierarchy=("TALKS",)),
        _talk(_VENUE, hierarchy=("TALKS",)),
        _talk("2018 Vallomir Hospital grand rounds (Peskathe)", hierarchy=("SEMINARS",)),
        _talk(_VENUE, hierarchy=("TALKS",)),
    ]
    assert _flags(entries) == [False, False, False, True]


def test_twin_before_the_first_year_group_is_still_a_duplicate():
    entries = [
        _talk(_VENUE),
        _talk("2019 Zephrun Foundation lecture (Grenwick)"),
        _talk(_VENUE),
    ]
    assert _flags(entries) == [False, False, True]


def test_twin_that_carries_its_own_year_is_still_a_duplicate():
    dated = "Ystrel visiting lecture 2014, Kelvador campus"
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)"), _talk(dated),
        _talk("2018 Vallomir Hospital grand rounds (Peskathe)"), _talk(dated),
    ]
    assert _flags(entries) == [False, False, False, True]


@pytest.mark.parametrize("own_date", [
    "2018 - 2020 Ystrel fellowship (Kelvador)",
    "2018\u20132020 Ystrel fellowship (Kelvador)",
    "2018 \u2014 2020 Ystrel fellowship (Kelvador)",
    "2018 \u2013 2020 Ystrel fellowship (Kelvador)",
    "2018 / 19 Ystrel fellowship (Kelvador)",
    "201 Ystrel fellowship (Kelvador)",
    "2018/19 Ystrel fellowship (Kelvador)",
    "2018, Ystrel fellowship (Kelvador)",
    "20181 Ystrel fellowship (Kelvador)",
    "2118 Ystrel fellowship (Kelvador)",
    "Ystrel fellowship 2018 (Kelvador)",
])
def test_a_line_with_its_own_date_does_not_open_a_new_group(own_date):
    """A range, a year followed by punctuation, a longer number, a non-year,
    or a year later in the line is that line's own date: the twins around
    it stay in the 2019 group and the second is a duplicate."""
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)"),
        _talk(_VENUE),
        _talk(own_date),
        _talk(_VENUE),
    ]
    assert _flags(entries) == [False, False, False, True]


@pytest.mark.parametrize("first_level, second_level", [
    (" 2016", "2017"),
    ("2016 :", "2017"),
    ("2016: ", "2017"),
    ("1998", "1999"),
])
def test_year_heading_level_spacing_and_century(first_level, second_level):
    entries = [
        _talk(_VENUE, hierarchy=("INVITED TALKS", first_level)),
        _talk(_VENUE, hierarchy=("INVITED TALKS", second_level)),
    ]
    assert _flags(entries) == [False, False]


def test_twin_with_a_twentieth_century_year_is_still_a_duplicate():
    dated = "Ystrel visiting lecture 1987, Kelvador campus"
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)"), _talk(dated),
        _talk("2018 Vallomir Hospital grand rounds (Peskathe)"), _talk(dated),
    ]
    assert _flags(entries) == [False, False, False, True]


def test_digits_inside_a_longer_number_are_not_a_year_of_its_own():
    """"31998" and "20157" are course numbers, not years: the twin stays
    undated, so the two years keep it twice."""
    undated = "Ystrel practicum, course 31998 and 20157 (Kelvador)"
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)"), _talk(undated),
        _talk("2018 Vallomir Hospital grand rounds (Peskathe)"), _talk(undated),
    ]
    assert _flags(entries) == [False] * 4


def test_grouped_twin_and_ungrouped_twin_in_another_section_are_duplicates():
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)", hierarchy=("TALKS",)),
        _talk(_VENUE, hierarchy=("TALKS",)),
        _talk(_VENUE, hierarchy=("SEMINARS",)),
    ]
    assert _flags(entries) == [False, False, True]


def test_year_opener_may_be_indented():
    entries = [
        _talk("  2019 Zephrun Foundation lecture (Grenwick)"), _talk(_VENUE),
        _talk("  2018 Vallomir Hospital grand rounds (Peskathe)"), _talk(_VENUE),
    ]
    assert _flags(entries) == [False] * 4


def test_year_groups_tolerate_missing_text_and_hierarchy():
    entries = [
        {"text": None, "taxonomy_code": "R", "hierarchy": None},
        {"taxonomy_code": "R"},
        {"text": 20190, "taxonomy_code": "R", "hierarchy": ["INVITED TALKS", 2017]},
        _talk("2019 Zephrun Foundation lecture (Grenwick)"), _talk(_VENUE),
        _talk("2018 Vallomir Hospital grand rounds (Peskathe)"), _talk(_VENUE),
    ]
    assert _flags(entries) == [False] * 7
    groups = classify._undated_year_groups(entries)
    assert groups[0] is None and groups[1] is None
    assert groups[2] == classify._YearGroup(("INVITED TALKS",), "2017")
    assert groups[4] == classify._YearGroup(("INVITED TALKS",), "2019")
    assert groups[6] == classify._YearGroup(("INVITED TALKS",), "2018")


# #1435: the twins kept apart by their group year carry that year to stage 4,
# which dates them from it (`stage4.year_groups.date_group_year_twins`).

def _group_years(entries):
    updated, _ = classify.detect_duplicates(entries)
    return [e.get(GROUP_YEAR_KEY) for e in updated]


def test_group_year_key_is_the_classified_artifact_field_name():
    # Stage 4 reads it back out of the stored classified.json.
    assert GROUP_YEAR_KEY == "group_year"


def test_twins_in_two_year_opened_groups_carry_their_group_years():
    entries = [
        _talk("2019 Zephrun Foundation lecture (Grenwick)"),
        _talk(_VENUE),
        _talk(_OTHER_VENUE),
        _talk("2018 Vallomir Hospital grand rounds (Peskathe)"),
        _talk(_VENUE),
    ]
    assert _group_years(entries) == [None, "2019", None, None, "2018"]


def test_twins_under_year_heading_levels_carry_the_heading_years():
    entries = [
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2016")),
        _talk(_VENUE, hierarchy=("INVITED TALKS", "2017:")),
    ]
    assert _group_years(entries) == ["2016", "2017"]


@pytest.mark.parametrize("entries", [
    # one year group: a real repeat, flagged, not dated
    [_talk("2019 Zephrun Foundation lecture (Grenwick)"), _talk(_VENUE), _talk(_VENUE)],
    # two sections: compared as before
    [_talk("2019 Zephrun Foundation lecture (Grenwick)", hierarchy=("TALKS",)),
     _talk(_VENUE, hierarchy=("TALKS",)),
     _talk("2018 Vallomir Hospital grand rounds (Peskathe)", hierarchy=("SEMINARS",)),
     _talk(_VENUE, hierarchy=("SEMINARS",))],
    # a twin before the first group
    [_talk(_VENUE), _talk("2019 Zephrun Foundation lecture (Grenwick)"), _talk(_VENUE)],
    # too short to be compared at all
    [_talk("2019:"), _talk("Example venue"), _talk("2018:"), _talk("Example venue")],
])
def test_no_group_year_outside_the_twins_it_keeps_apart(entries):
    assert set(_group_years(entries)) == {None}


# #1435 (FVQANK): the same line the CV lists under two codes that both
# render is two roles, not one record written twice.

_JOURNAL = "Annals of Example Surgical Oncology"


def _placed(code, start, end=None, hierarchy=("SERVICE",)):
    return {"text": _JOURNAL, "taxonomy_code": code, "hierarchy": list(hierarchy),
            "element_idx_start": start, "element_idx_end": start if end is None else end}


def test_reviewer_and_editorial_board_twins_are_both_kept():
    entries = [
        _placed("Q4D", 306, hierarchy=("REVIEWER FOR",)),
        _placed("Q4C", 320, hierarchy=("EDITORIAL BOARDS",)),
    ]
    updated, pairs = classify.detect_duplicates(entries)
    assert [bool(e.get("is_duplicate")) for e in updated] == [False, False]
    assert pairs == []


def test_twins_under_two_codes_are_kept_whichever_comes_first():
    entries = [_placed("Q4C", 320), _placed("Q4D", 306)]
    assert _flags(entries) == [False, False]


def test_twins_under_one_code_in_two_sections_are_still_duplicates():
    entries = [
        _placed("Q4C", 306, hierarchy=("EDITORIAL BOARDS",)),
        _placed("Q4C", 320, hierarchy=("EDITORIAL ACTIVITIES",)),
    ]
    assert _flags(entries) == [False, True]


@pytest.mark.parametrize("first, second", [
    # one source element emitted twice upstream
    (_placed("O", 168), _placed("P", 168)),
    # a merged entry whose span covers the other's element
    (_placed("O", 166, 170), _placed("P", 170)),
    (_placed("O", 170), _placed("P", 166, 170)),
])
def test_twins_cut_from_overlapping_source_elements_are_still_duplicates(first, second):
    assert _flags([first, second]) == [False, True]


@pytest.mark.parametrize("missing", ["element_idx_start", "element_idx_end"])
@pytest.mark.parametrize("side", [0, 1])
def test_twins_without_an_element_span_are_still_duplicates(missing, side):
    entries = [_placed("Q4D", 306), _placed("Q4C", 320)]
    del entries[side][missing]
    assert _flags(entries) == [False, True]


@pytest.mark.parametrize("first_code, second_code", [("", "Q4C"), ("Q4D", ""), (None, "Q4C")])
def test_twins_with_a_missing_code_are_still_duplicates(first_code, second_code):
    assert _flags([_placed(first_code, 306), _placed(second_code, 320)]) == [False, True]


@pytest.mark.parametrize("first_code, second_code, expected", [
    ("T", "M2A", [True, False]),
    ("M2A", "T", [False, True]),
    ("T", "Q4C", [False, True]),
    ("Q4C", "T", [False, True]),
])
def test_twins_with_an_appendix_copy_are_still_duplicates(first_code, second_code, expected):
    assert _flags([_placed(first_code, 306), _placed(second_code, 320)]) == expected


@pytest.mark.parametrize("text", [
    "University of Vermont",                                    # CXRYCF
    "Medical College of Wisconsin (1987-2004)",                 # UJNBIT
    "University of Florida College of Medicine, Department of Anesthesiology",  # ULHCAP
    "At Purdue University:",                                    # JJYBKP
    "Project Title:\tRole:\tMajor Goals:",                      # ZASOTV
    "Title Institution, city and state Dates (mm/yy - mm/yy)",  # RLADNC
    "Funding Agency:\tGrant Number:\tTitle of Grant | Clinical Research",  # web198
    "Visiting lecturer appointments listed below:",
])
def test_place_or_label_twins_under_two_codes_are_still_duplicates(text):
    entries = [_placed("O", 59), _placed("P", 107)]
    for entry in entries:
        entry["text"] = text
    assert _flags(entries) == [False, True]


@pytest.mark.parametrize("text", [
    "Journal of the American College of Surgeons",              # FVQANK
    "Research Fellow in Epidemiology, Karolinska Institute",
    "Director, Global Health Institute, College of Medicine",
    "Stanford University, Visiting Scholar in Biostatistics",
    "Department of Medicine Grand Rounds Lecture Series on Cardiovascular Outcomes",
    "American Osteopathic Association",
])
def test_record_lines_naming_a_place_word_are_kept_under_two_codes(text):
    entries = [_placed("Q4D", 306), _placed("Q4C", 320)]
    for entry in entries:
        entry["text"] = text
    assert _flags(entries) == [False, False]


# #2154: the same mentee row under two sub-headings of one section is two
# roster rows (a thesis committee and an exam committee), not one row twice.

_MENTEE_ROW = "Member | Mentee Placeholder | Imaginary Studies (Example U) | 2031"
_MENTORING = "MENTORING"
_THESIS_ROSTER = (_MENTORING, "Thesis Committees")
_EXAM_ROSTER = (_MENTORING, "Qualifying Exam Committees")


def _mentee(start, hierarchy, code="N3B", end=None):
    entry = _placed(code, start, end, hierarchy)
    entry["text"] = _MENTEE_ROW
    return entry


@pytest.mark.parametrize("first, second", [
    ("405.3", "412.9"),     # rows of two tables, as stage 2 writes them
    ("412.9", "405.3"),
    (405.3, 412.9),         # the same rows as JSON floats
    (350, 470),              # two paragraphs
    (350, "412.9"),          # a paragraph and a table row
    ("412.1", "412.10"),     # row 10 is not row 1
    ("92.5.1", "92.5.10"),   # nor is pseudo-row 10 pseudo-row 1
])
def test_mentee_twins_in_two_rosters_are_both_kept(first, second):
    entries = [_mentee(first, _THESIS_ROSTER), _mentee(second, _EXAM_ROSTER)]
    updated, pairs = classify.detect_duplicates(entries)
    assert [bool(e.get("is_duplicate")) for e in updated] == [False, False]
    assert pairs == []


@pytest.mark.parametrize("first, second", [
    # one roster
    (_mentee("405.3", _THESIS_ROSTER), _mentee("405.4", _THESIS_ROSTER)),
    # one roster whose heading was re-typed
    (_mentee("405.3", _THESIS_ROSTER), _mentee("412.9", (_MENTORING, "THESIS  COMMITTEES:"))),
    # two sections, not two sub-headings of one
    (_mentee("405.3", ("RESEARCH",)), _mentee("412.9", ("PAST MENTEES",))),
    (_mentee("405.3", ("RESEARCH", "Thesis Committees")), _mentee("412.9", _EXAM_ROSTER)),
    (_mentee("405.3", (_MENTORING,)), _mentee("412.9", _EXAM_ROSTER)),
    (_mentee("405.3", ()), _mentee("412.9", ())),
    # one row emitted twice upstream
    (_mentee("412.9", _THESIS_ROSTER), _mentee("412.9", _EXAM_ROSTER)),
    # a whole table and one of its own rows
    (_mentee(412, _THESIS_ROSTER), _mentee("412.9", _EXAM_ROSTER)),
    (_mentee("412.9", _THESIS_ROSTER), _mentee(410, _EXAM_ROSTER, end=412)),
    # a whole table written as a JSON float, and one of its own rows
    (_mentee(412.0, _THESIS_ROSTER), _mentee("412.5", _EXAM_ROSTER)),
    # a row and one of its own pseudo-rows
    (_mentee("412.9", _THESIS_ROSTER), _mentee("412.9.1", _EXAM_ROSTER)),
    # no source position to compare
    (_mentee(None, _THESIS_ROSTER), _mentee("412.9", _EXAM_ROSTER)),
    (_mentee("405.3", _THESIS_ROSTER), _mentee("row nine", _EXAM_ROSTER)),
    (_mentee("405.3", _THESIS_ROSTER), _mentee(True, _EXAM_ROSTER)),
    # both copies in the Appendix
    (_mentee("405.3", _THESIS_ROSTER, code="T"), _mentee("412.9", _EXAM_ROSTER, code="T")),
])
def test_mentee_twins_outside_two_rosters_are_still_duplicates(first, second):
    assert _flags([first, second]) == [False, True]


@pytest.mark.parametrize("code", ["S1", "K1", "R", "I", "P", "O", "B1"])
def test_twins_under_two_sub_headings_outside_the_mentee_codes_are_still_duplicates(code):
    # A paper under two publication lists is one paper: both
    # copies would land in the same output table.
    entries = [_mentee(350, ("PUBLICATIONS", "Review Articles"), code),
               _mentee(470, ("PUBLICATIONS", "Book Chapters"), code)]
    assert _flags(entries) == [False, True]


def test_label_row_twins_in_two_rosters_are_still_duplicates():
    entries = [_mentee("405.0", _THESIS_ROSTER), _mentee("412.0", _EXAM_ROSTER)]
    for entry in entries:
        entry["text"] = "Name:\tDegree:\tCompletion Date:"
    assert _flags(entries) == [False, True]


@pytest.mark.parametrize("first, second", [("405.3", "412.9"), (350, "412.9"), ("405.3", 470)])
def test_two_code_twins_with_a_table_row_copy_are_still_duplicates(first, second):
    # The #1435 two-code exemption still needs whole elements on both sides.
    entries = [_mentee(first, _THESIS_ROSTER, "N3A"), _mentee(second, _EXAM_ROSTER, "N3B")]
    assert _flags(entries) == [False, True]


def test_canonical_taxonomy_codes_is_the_set_3b_validates_against():
    # #651: stage 4's membership check and stage 3b's must be ONE list.
    from unified_pipeline.stage3b.io import canonical_taxonomy_codes, load_taxonomy
    assert canonical_taxonomy_codes() == classify._valid_taxonomy_codes(load_taxonomy())
    assert "T" in canonical_taxonomy_codes()
    assert "S10" not in canonical_taxonomy_codes()  # taxonomy's own invalid_codes


def test_taxonomy_code_set_skips_malformed_code_entries():
    from unified_pipeline.stage3b.io import taxonomy_code_set
    taxonomy = {"codes": [{"code": "A"}, {"code": ""}, {"code": 7}, {"name": "x"}, "B", {"code": "T"}]}
    assert taxonomy_code_set(taxonomy) == {"A", "T"}


# ---------------------------------------------------------------------------
# #50: a single-batch group must not pay a cache write it never reads
# ---------------------------------------------------------------------------

def _capture_calls(monkeypatch):
    calls = []

    def fake(**kw):
        calls.append(kw)
        return _llm_response([])

    monkeypatch.setattr(classify, "call_llm", fake)
    return calls


def _entries(n):
    return [_entry(f"Synthetic entry {i}") for i in range(n)]


def test_single_batch_group_sends_no_cache_point(monkeypatch):
    calls = _capture_calls(monkeypatch)
    classify.classify_entries_batch(_entries(3), _context(), _taxonomy(), batch_size=15)
    assert len(calls) == 1
    assert calls[0]["enable_prompt_caching"] is False


def test_group_exactly_batch_size_is_still_single_batch(monkeypatch):
    calls = _capture_calls(monkeypatch)
    classify.classify_entries_batch(_entries(4), _context(), _taxonomy(), batch_size=4)
    assert len(calls) == 1
    assert calls[0]["enable_prompt_caching"] is False


def test_multi_batch_group_keeps_stage_default_cache_point(monkeypatch):
    """No enable_prompt_caching kwarg at all: call_llm falls back to the
    stage's llm_config.yaml value (true), i.e. the cachePoint is kept."""
    calls = _capture_calls(monkeypatch)
    classify.classify_entries_batch(_entries(5), _context(), _taxonomy(), batch_size=2)
    assert len(calls) == 3
    assert all("enable_prompt_caching" not in c for c in calls)


def test_group_one_over_batch_size_is_multi_batch(monkeypatch):
    """The smallest real multi-batch group: batch_size + 1 entries is two
    calls, and both keep the cachePoint (the second reads the first's)."""
    calls = _capture_calls(monkeypatch)
    classify.classify_entries_batch(_entries(3), _context(), _taxonomy(), batch_size=2)
    assert len(calls) == 2
    assert all("enable_prompt_caching" not in c for c in calls)


def test_cache_opt_out_leaves_prompt_text_byte_identical(monkeypatch):
    """The opt-out is a call kwarg only: the system message equals the
    unchanged template rendering, and matches the split-batch call's."""
    calls = _capture_calls(monkeypatch)
    ents = _entries(2)
    classify.classify_entries_batch(ents, _context(), _taxonomy(), batch_size=15)
    classify.classify_entries_batch(ents, _context(), _taxonomy(), batch_size=1)
    single, split_first = calls[0], calls[1]
    assert single["messages"][0] == split_first["messages"][0]
    _, ref = classify._build_taxonomy_ref_for_batch(_context(), _taxonomy())
    expected = classify._CLASSIFICATION_SYSTEM_PROMPT_TEMPLATE.format(
        context_str=_context().format_context_string(), taxonomy_ref=ref)
    assert single["messages"][0] == {"role": "system", "content": expected}
    assert set(single) - {"enable_prompt_caching"} == set(split_first)


def test_every_batch_sends_the_same_system_prompt(monkeypatch):
    """#608: the system prompt depends on the group, never on the batch, so
    every batch of a split group sends the one template rendering, while the
    user message still carries only that batch's entries."""
    calls = _capture_calls(monkeypatch)
    context = _context(["H", "S1"])
    classify.classify_entries_batch(_entries(5), context, _taxonomy(), batch_size=2)
    _, ref = classify._build_taxonomy_ref_for_batch(context, _taxonomy())
    expected = classify._CLASSIFICATION_SYSTEM_PROMPT_TEMPLATE.format(
        context_str=context.format_context_string(), taxonomy_ref=ref)
    assert [c["messages"][0] for c in calls] == [{"role": "system", "content": expected}] * 3
    assert ["Synthetic entry 4" in c["messages"][1]["content"] for c in calls] == [False, False, True]


def test_cache_opt_out_kwarg_is_consumed_by_call_llm():
    """enable_prompt_caching is an explicit call_llm kwarg: consumed there,
    never forwarded to a provider SDK, and the stage default stays on."""
    from unified_pipeline import llm_client
    assert "enable_prompt_caching" in llm_client._EXPLICIT_KWARGS
    cfg = llm_client._resolve_call_config("stage_3b", {"enable_prompt_caching": False})
    assert cfg["enable_prompt_caching"] is False
    assert "enable_prompt_caching" not in cfg["extra_kwargs"]
    assert llm_client._resolve_call_config("stage_3b", {})["enable_prompt_caching"] is True



# ---------------------------------------------------------------------------
# #50: the per-CV layout -- one shared system prompt for every group
# ---------------------------------------------------------------------------

def _notes_taxonomy():
    return {"codes": [
        {"code": "H", "label": "Honors", "key_rules": ["H-RULE"]},
        {"code": "I", "label": "Memberships", "key_rules": ["I-RULE"]},
        {"code": "S1", "label": "Articles", "key_rules": ["S1-RULE"]},
        {"code": "T", "label": "Other"},
    ]}


def _groups(*specs):
    """specs: (key, codes, entry_count) -> build_per_cv_prompts' groups dict."""
    return {key: (_context(codes), count) for key, codes, count in specs}


def test_per_cv_prompts_share_one_system_prompt_across_groups():
    prompts = classify.build_per_cv_prompts(
        _groups(("A", ("H",), 2), ("B", ("I",), 3)), _notes_taxonomy())
    assert list(prompts) == ["A", "B"]
    assert prompts["A"].system_prompt == prompts["B"].system_prompt


def test_per_cv_prompt_carries_every_group_context_in_order():
    ctx_h, ctx_i = _context(("H",)), _context(("I",))
    prompts = classify.build_per_cv_prompts({"A": (ctx_h, 1), "B": (ctx_i, 1)}, _notes_taxonomy())
    system = prompts["A"].system_prompt
    first = system.index("GROUP 1:\n" + ctx_h.format_context_string())
    assert system.index("GROUP 2:\n" + ctx_i.format_context_string()) > first


def test_per_cv_prompt_lists_every_code_with_notes_for_each_suggested_one():
    """The full code list (S1 no group suggests is listed too), with the
    disambiguation notes for every code ANY group suggests, and none for
    the rest."""
    system = classify.build_per_cv_prompts(
        _groups(("A", ("H",), 1), ("B", ("I",), 1)), _notes_taxonomy())["A"].system_prompt
    for line in ("H: Honors", "I: Memberships", "S1: Articles", "T: Other", "H-RULE", "I-RULE"):
        assert line in system
    assert "S1-RULE" not in system


def test_per_cv_user_prefix_names_each_group_by_its_number():
    prompts = classify.build_per_cv_prompts(
        _groups(("A", ("H",), 1), ("B", ("I",), 1)), _notes_taxonomy())
    assert prompts["A"].user_prefix.startswith("These entries come from GROUP 1 ")
    assert prompts["B"].user_prefix.startswith("These entries come from GROUP 2 ")


@pytest.mark.parametrize("specs, cache", [
    ((("A", ("H",), 15),), False),                    # the whole CV is one call
    ((("A", ("H",), 16),), True),                     # one group, two batches
    ((("A", ("H",), 1), ("B", ("I",), 1)), True),     # two single-batch groups
])
def test_per_cv_prompt_caches_unless_the_cv_is_one_call(specs, cache):
    prompts = classify.build_per_cv_prompts(_groups(*specs), _notes_taxonomy(), batch_size=15)
    assert {p.cache for p in prompts.values()} == {cache}


def _shared(cache):
    return classify.SharedSystemPrompt(system_prompt="SHARED SYSTEM", user_prefix="PREFIX\n\n", cache=cache)


def test_shared_prompt_replaces_system_and_prefixes_user_message(monkeypatch):
    calls = _capture_calls(monkeypatch)
    ents = _entries(2)
    classify.classify_entries_batch(ents, _context(), _taxonomy())
    classify.classify_entries_batch(ents, _context(), _taxonomy(), shared_prompt=_shared(True))
    own, shared = calls
    assert shared["messages"][0] == {"role": "system", "content": "SHARED SYSTEM"}
    assert shared["messages"][1]["content"] == "PREFIX\n\n" + own["messages"][1]["content"]


@pytest.mark.parametrize("cache, kwargs", [(True, {}), (False, {"enable_prompt_caching": False})])
def test_shared_prompt_cache_flag_decides_the_cache_point(monkeypatch, cache, kwargs):
    """A single-batch group keeps the cachePoint under the shared prompt
    (another group reads it), unless the shared prompt says the CV is one call."""
    calls = _capture_calls(monkeypatch)
    classify.classify_entries_batch(_entries(2), _context(), _taxonomy(), shared_prompt=_shared(cache))
    assert {k: v for k, v in calls[0].items() if k == "enable_prompt_caching"} == kwargs


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))



# ---------------------------------------------------------------------------
# #2241: a classification reply cut off at the token cap splits the batch
# ---------------------------------------------------------------------------

def _truncating_classifier(cut, calls, code="H"):
    """A classify.call_llm stub whose reply is cut off when `cut(indices, user)`
    holds for the batch's entry indices (0-based in each call) and its user
    message; otherwise every entry gets `code`."""
    import re

    from unified_pipeline.llm.bedrock import LLMTruncatedError

    def fake(**kw):
        user = kw["messages"][1]["content"]
        indices = [int(i) for i in re.findall(r"^\[(\d+)\]", user, re.MULTILINE)]
        calls.append(indices)
        if cut(indices, user):
            raise LLMTruncatedError("cut", stop_reason="max_tokens", result={
                "content": '{"classifications": [', "prompt_tokens": 30, "completion_tokens": 20,
                "cost": 0.004, "model": "test-model", "finish_reason": "length"})
        return _llm_response([{"index": i, "code": code, "confidence": 0.9} for i in indices])
    return fake


def _more_than(cap):
    return lambda indices, _user: len(indices) > cap


def test_a_cut_off_batch_is_classified_in_halves(monkeypatch):
    calls = []
    monkeypatch.setattr(classify, "call_llm",
                        _truncating_classifier(lambda ix, user: "number 7" in user and len(ix) > 1, calls))
    entries = [_entry(f"Award number {i}, 2015") for i in range(8)]

    results, stats = classify.classify_entries_batch(entries, _context(["S1"]), _taxonomy())

    assert [len(c) for c in calls] == [8, 4, 4, 2, 2, 1, 1]
    # Every entry has a real classification, in order, none on the fallback code.
    assert [r["text"] for r in results] == [e["text"] for e in entries]
    assert {(r["taxonomy_code"], r["classification_source"]) for r in results} == {("H", "llm")}
    assert (stats["llm_batches"], stats["failed_batches"], stats["fallback_entries"]) == (7, 0, 0)
    assert (stats["truncated_calls"], stats["truncated_entries"]) == (3, 0)
    assert stats["cost"] == pytest.approx(3 * 0.004 + 4 * 0.001)  # the cut-off calls were billed
    assert stats["input_tokens"] == 3 * 30 + 4 * 10


def test_an_entry_still_cut_off_alone_falls_back_and_is_counted(monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(classify, "call_llm", _truncating_classifier(_more_than(0), calls))
    entries = [_entry("Award one, 2015"), _entry("Award two, 2016")]

    with caplog.at_level(logging.WARNING, logger=classify.logger.name):
        results, stats = classify.classify_entries_batch(entries, _context(["S1"]), _taxonomy())

    assert [len(c) for c in calls] == [2, 1, 1]
    assert [(r["taxonomy_code"], r["classification_source"], r["taxonomy_confidence"]) for r in results] == [
        ("S1", "fallback", 0.5), ("S1", "fallback", 0.5)]  # the failed-batch path, as before
    assert (stats["truncated_calls"], stats["truncated_entries"]) == (3, 2)
    assert (stats["llm_batches"], stats["failed_batches"], stats["fallback_entries"]) == (3, 2, 2)
    assert not any("Award" in r.getMessage() for r in caplog.records)  # no CV text in the log (§4.7)


def test_empty_entries_in_a_cut_off_batch_cost_no_call(monkeypatch):
    calls = []
    monkeypatch.setattr(classify, "call_llm", _truncating_classifier(_more_than(1), calls))
    entries = [_entry("Award one, 2015"), _entry("Award two, 2016"), _entry(""), _entry("")]

    results, stats = classify.classify_entries_batch(entries, _context(["S1"]), _taxonomy())

    assert [len(c) for c in calls] == [2, 1, 1]  # the empty half makes no call
    assert [r["classification_source"] for r in results] == ["llm", "llm", "empty_entry", "empty_entry"]
    assert stats["truncated_calls"] == 1


def test_an_entry_and_its_empty_neighbour_are_never_sent_twice_at_the_same_cap(monkeypatch):
    """An empty entry rides with the entry before it: split apart, the entry's
    half would re-send the very prompt that was just cut off."""
    calls = []
    monkeypatch.setattr(classify, "call_llm", _truncating_classifier(lambda ix, user: True, calls))

    results, stats = classify.classify_entries_batch(
        [_entry("Award one, 2015"), _entry("")], _context(["S1"]), _taxonomy())

    assert calls == [[0]]
    assert [r["classification_source"] for r in results] == ["fallback", "empty_entry"]
    assert (stats["truncated_calls"], stats["truncated_entries"]) == (1, 1)


def test_the_model_that_answered_after_a_cut_off_call_is_the_one_reported(monkeypatch):
    """A cut-off call served by one model, then its halves answered by another
    (as after the content-filter fallback): the stats report the later model."""
    import re

    from unified_pipeline.llm.bedrock import LLMTruncatedError

    def fake(**kw):
        user = kw["messages"][1]["content"]
        indices = [int(i) for i in re.findall(r"^\[(\d+)\]", user, re.MULTILINE)]
        if len(indices) > 1:
            raise LLMTruncatedError("cut", stop_reason="max_tokens", result={
                "content": '{"classifications": [', "prompt_tokens": 30, "completion_tokens": 20,
                "cost": 0.004, "model": "model-a", "finish_reason": "length"})
        return _llm_response([{"index": i, "code": "H", "confidence": 0.9} for i in indices],
                             model="model-b")

    monkeypatch.setattr(classify, "call_llm", fake)
    entries = [_entry("Award one, 2015"), _entry("Award two, 2016")]

    _results, stats = classify.classify_entries_batch(entries, _context(["S1"]), _taxonomy())

    assert (stats["truncated_calls"], stats["model"]) == (1, "model-b")


def test_the_stats_sum_the_cut_off_calls_of_every_batch(monkeypatch):
    calls = []
    monkeypatch.setattr(classify, "call_llm", _truncating_classifier(lambda ix, user: True, calls))
    entries = [_entry(f"Award number {i}, 2015") for i in range(4)]

    _results, stats = classify.classify_entries_batch(entries, _context(["S1"]), _taxonomy(), batch_size=2)

    assert [len(c) for c in calls] == [2, 1, 1, 2, 1, 1]
    assert (stats["truncated_calls"], stats["truncated_entries"]) == (6, 4)
