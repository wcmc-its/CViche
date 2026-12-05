"""Behaviour tests for stage_2_entry_extraction.py (#704 round 2, packet 3).

Covers ``detect_entries_for_section`` (the LLM-driven per-section delimiter
detection: response-shape fallbacks, table-row and pseudo-row extraction,
the table_row recovery backstop, multi-batch splitting, exception handling
per batch, subset-delimiter collapsing, and malformed/out-of-bounds
delimiter rejection) and ``run_stage_2`` end to end (synthetic docx +
hand-built stage-1b hierarchy JSON, ``OutputManager`` redirected to
``tmp_path``, ``call_llm`` stubbed and routed by the exact
``**CV Section Header:** \\`...\\``` prompt line -- never by a raw substring
search, since a section's own body text can innocently contain another
section's name and cause a stub to answer the wrong call). Also covers
``strip_template_instructions`` on/off and ``cancel_check`` raising mid-run.

A sibling packet covers the pure helpers below detect_entries_for_section
(get_hierarchy_path, build_element_index_map, get_element_text,
split_merged_row_into_pseudo_rows, extract_leaf_sections_with_boundaries,
collect_header_indices/info, remove_subset_delimiters,
recover_unclaimed_table_rows, _dedup_idx_key, filter_extraction_noise) --
none of those are re-tested here in isolation, only as they are exercised
through detect_entries_for_section/run_stage_2's own control flow.

Untestable / effectively dead within this scope (see the module notes
inline below): the ``element_idx_start.startswith("table_")`` delimiter
branch (~lines 901-914) can never be populated via any doc_elements shape
build_element_index_map/detect_entries_for_section's own element-building
step produces -- the outer ``isinstance(idx, int)`` gate (~line 534)
requires an integer unified_idx before any element enters
``section_elements`` at all, so a batch's ``idx`` key is never a
"table_N" string by the time delimiters are validated. The same reasoning
makes sort_key's "table_N"/bare-numeric-string elif branches (~1286-1288)
and each ``doc.paragraphs[idx]`` fallback used when an index is absent
from ``element_index_map`` (~1118, 1226, 1245) dead in practice --
element_index_map is always built from the same doc_structure that
produced every index run_stage_2 looks up. The parent-header gap/break
loop at ~1148-1163 requires a 3-level-deep hierarchy where an
intermediate has_children node contributes no leaf of its own (so
extract_leaf_sections_with_boundaries's own gap-fill never fires for the
outer parent) -- reachable only by a contrived fixture, not by any
shape stage 1b's compute_section_boundaries is known to emit; left
uncovered rather than pinned to a shape with no traced provenance.
``__main__`` (argparse/CLI entry, ~1372-1382) is not exercised -- no
corpus, no real docx.

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage2_detect_and_run_behaviour.py -p no:cacheprovider
"""

import inspect
import io
import json
import logging
import re
import sys
import threading
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pytest  # noqa: E402
from docx import Document  # noqa: E402

from unified_pipeline import stage_2_entry_extraction as stage2  # noqa: E402
from unified_pipeline.core.output_manager import (
    OutputManager as _RealOutputManager,  # noqa: E402
)

# --------------------------------------------------------------- shared helpers

def _llm_result(content_obj, cost=0.001, total_tokens=10, prompt_tokens=8, completion_tokens=2):
    """Build a call_llm-shaped return dict; content_obj is JSON-serialized."""
    return {
        "content": json.dumps(content_obj),
        "cost": cost,
        "total_tokens": total_tokens,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


def _raw_llm_result(reply_text):
    """A call_llm-shaped return whose content is the model's own text, byte
    for byte -- json.dumps would rewrite the bare number 474.10 as 474.1."""
    return {**_llm_result(None), "content": reply_text}


def _para(idx, text):
    return {"unified_idx": idx, "type": "paragraph", "text": text}


def _idx_map(elements):
    return stage2.build_element_index_map({"elements": elements})


def _redirect_output_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Force run_stage_2's OutputManager to write under tmp_path instead of the
    real src/unified_pipeline/outputs/."""

    def factory(input_path, base_output_dir=None):
        return _RealOutputManager(input_path, base_output_dir=base_output_dir or tmp_path)

    monkeypatch.setattr(stage2, "OutputManager", factory)


def _route_call_llm(monkeypatch: pytest.MonkeyPatch, routes: dict, calls: list | None = None) -> None:
    """Stub stage2.call_llm, routed by the EXACT `CV Section Header` prompt
    line rather than a raw substring search of the whole prompt -- a
    section's own raw-data body can innocently contain another section's
    name (e.g. "Intro paragraph before Books subsection" contains "Books"),
    which would misroute a naive `"Books" in prompt` stub."""

    def fake(**kwargs):
        prompt = kwargs["messages"][1]["content"]
        header_line = next(line for line in prompt.splitlines() if "CV Section Header" in line)
        if calls is not None:
            calls.append(header_line)
        for key, delimiters in routes.items():
            if f"`{key}`" in header_line:
                return _llm_result({"delimiters": delimiters})
        return _llm_result({"delimiters": []})

    monkeypatch.setattr(stage2, "call_llm", fake)


def _write_hierarchy(tmp_path: Path, name: str, document_uid: str, hierarchy_with_indices: list, section_boundaries: list) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({
        "document_uid": document_uid,
        "hierarchy_with_indices": hierarchy_with_indices,
        "section_boundaries": section_boundaries,
    }))
    return path


# =============================================================== _element_text_or_fallback

def test_element_text_or_fallback_uses_the_map_silently_when_index_is_present(caplog):
    elements = [_para(0, "Jane Doe")]
    text = stage2._element_text_or_fallback(0, _idx_map(elements), Document())
    assert text == "Jane Doe"
    assert caplog.records == []  # positive case: no warning when the index IS in the map


def test_element_text_or_fallback_warns_and_falls_back_to_doc_paragraphs_when_index_missing(caplog):
    # #915 item 2: measured on the 111-uid local corpus, 2/106 matched uids
    # had a stage-1b hierarchy referencing indices past a fresh
    # extraction's doc_length -- a real, if rare, mismatch, not dead code.
    # Negative case: index absent from element_index_map falls back to
    # doc.paragraphs AND logs, rather than silently returning "".
    doc = Document()
    doc.add_paragraph("Fallback Text")
    with caplog.at_level(logging.WARNING, logger="unified_pipeline.stage_2_entry_extraction"):
        text = stage2._element_text_or_fallback(0, {}, doc)
    assert text == "Fallback Text"
    assert len(caplog.records) == 1
    assert "missing from element_index_map" in caplog.records[0].message


def test_element_text_or_fallback_returns_empty_string_past_doc_paragraphs_bounds(caplog):
    with caplog.at_level(logging.WARNING, logger="unified_pipeline.stage_2_entry_extraction"):
        text = stage2._element_text_or_fallback(5, {}, Document())
    assert text == ""
    assert len(caplog.records) == 1


# =============================================================== detect_entries_for_section

def test_delimiters_key_merges_multiline_entry_and_uses_given_confidence(monkeypatch):
    elements = [_para(10, "Award A"), _para(11, "continuation detail")]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"delimiters": [{"element_idx_start": 10, "element_idx_end": 11, "element_type": "paragraph", "confidence": 0.9}]}
    ))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Awards"], elements, 10, 11, element_index_map=_idx_map(elements)
    )
    assert entries == [{
        "element_idx_start": 10, "element_idx_end": 11, "element_type": "paragraph",
        "confidence": 0.9, "text": "Award A\tcontinuation detail",
    }]
    assert cost_info == {"cost": 0.001, "tokens": 10, "prompt_tokens": 8, "completion_tokens": 2}


def test_entries_key_used_as_fallback_when_delimiters_key_absent(monkeypatch):
    elements = [_para(1, "Solo paragraph")]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"entries": [{"element_idx_start": 1, "element_idx_end": 1, "element_type": "paragraph", "confidence": 0.7}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["S"], elements, 1, 1, element_index_map=_idx_map(elements))
    assert [e["text"] for e in entries] == ["Solo paragraph"]


def test_result_key_used_as_fallback(monkeypatch):
    elements = [_para(1, "X")]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"result": [{"element_idx_start": 1, "element_idx_end": 1, "element_type": "paragraph"}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["S"], elements, 1, 1, element_index_map=_idx_map(elements))
    assert [e["text"] for e in entries] == ["X"]


def test_data_key_used_as_fallback(monkeypatch):
    elements = [_para(1, "Y")]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"data": [{"element_idx_start": 1, "element_idx_end": 1, "element_type": "paragraph"}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["S"], elements, 1, 1, element_index_map=_idx_map(elements))
    assert [e["text"] for e in entries] == ["Y"]


def test_bare_list_response_and_missing_confidence_defaults_to_one(monkeypatch):
    elements = [_para(20, "Solo entry")]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        [{"element_idx_start": 20, "element_idx_end": 20, "element_type": "paragraph"}]
    ))
    entries, _ = stage2.detect_entries_for_section(["S"], elements, 20, 20, element_index_map=_idx_map(elements))
    assert entries[0]["confidence"] == 1.0
    assert entries[0]["text"] == "Solo entry"


def test_unrecognized_response_key_yields_no_entries(monkeypatch):
    elements = [_para(21, "Whatever")]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"unexpected_key": [{"element_idx_start": 21, "element_idx_end": 21}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["S"], elements, 21, 21, element_index_map=_idx_map(elements))
    assert entries == []


def test_empty_section_returns_early_without_calling_llm(monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: calls.__setitem__("n", calls["n"] + 1) or _llm_result({"delimiters": []}))
    entries, cost_info = stage2.detect_entries_for_section(["S"], [], 5, 5)
    assert entries == []
    assert cost_info == {"cost": 0, "tokens": 0}
    assert calls["n"] == 0


def test_all_elements_excluded_by_header_indices_returns_early_without_calling_llm(monkeypatch):
    # The section's only element is itself a section header -- it never
    # becomes an LLM candidate, so section_elements ends up empty and the
    # function short-circuits exactly like a truly empty section.
    elements = [_para(5, "SECTION HEADER TEXT")]
    calls = {"n": 0}
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: calls.__setitem__("n", calls["n"] + 1) or _llm_result({"delimiters": []}))
    entries, cost_info = stage2.detect_entries_for_section(
        ["X"], elements, 5, 5, header_indices={5}, element_index_map=_idx_map(elements)
    )
    assert entries == []
    assert cost_info == {"cost": 0, "tokens": 0}
    assert calls["n"] == 0


def test_pseudo_row_split_claims_one_segment_and_recovers_its_sibling(monkeypatch):
    # A merged table row (both cells share the same \n\n segment count) is
    # split into pseudo-rows "5.0.0" / "5.0.1" before the LLM ever sees it.
    row = [{"text": "SGIM workshop\n\nPOCUS mentor"}, {"text": "2020\n\n2021"}]
    elements = [{"unified_idx": 5, "type": "table_content", "table_index": 7, "data": [row], "rows": 1, "cols": 2}]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"delimiters": [{"element_idx_start": "5.0.0", "element_idx_end": "5.0.0", "element_type": "table_row", "confidence": 0.77}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["Teaching"], elements, 5, 5, element_index_map=_idx_map(elements))
    by_idx = {e["element_idx_start"]: e for e in entries}
    # The LLM-claimed pseudo-row: model-attested confidence, correct text.
    assert by_idx["5.0.0"]["text"] == "SGIM workshop | 2020"
    assert by_idx["5.0.0"]["confidence"] == 0.77
    assert "recovered_row" not in by_idx["5.0.0"]
    # Its sibling pseudo-row was never claimed -- the #420 backstop recovers
    # it structurally, distinguishable by recovered_row + lower confidence.
    assert by_idx["5.0.1"]["text"] == "POCUS mentor | 2021"
    assert by_idx["5.0.1"]["recovered_row"] is True
    assert by_idx["5.0.1"]["confidence"] < 0.77


def test_normal_table_row_claimed_and_unclaimed_sibling_row_recovered(monkeypatch):
    rows = [[{"text": "Year"}, {"text": "Award"}], [{"text": "2020"}, {"text": "Best Paper"}]]
    elements = [{"unified_idx": 9, "type": "table_content", "table_index": 2, "data": rows, "rows": 2, "cols": 2}]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"entries": [{"element_idx_start": "9.1", "element_idx_end": "9.1", "element_type": "table_row", "confidence": 0.6}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["Awards"], elements, 9, 9, element_index_map=_idx_map(elements))
    by_idx = {e["element_idx_start"]: e for e in entries}
    assert by_idx["9.1"]["text"] == "2020 | Best Paper"
    assert by_idx["9.1"]["table_index"] == 2
    assert by_idx["9.1"]["row_index"] == 1
    assert by_idx["9.0"]["text"] == "Year | Award"
    assert by_idx["9.0"]["recovered_row"] is True


def _texts(entries):
    return "\n".join(e["text"] for e in entries)


def test_multi_row_entry_keeps_every_row_of_its_span(monkeypatch):
    """#1126 (AV00TQ): the model grouped a table's rows into one entry,
    80.0-80.2. The entry held row 0's text only, and remove_subset_delimiters
    then dropped the #420-recovered rows as inside its span -- the 24 courses
    in row 80.2 vanished."""
    rows = [[{"text": "Teaching (list courses and your role)"}, {"text": "Dates"}],
            [{"text": ""}, {"text": ""}],
            [{"text": "Human Structure and Function Course PBL Tutor\nGenetics Course PBL Tutor"},
             {"text": "2000-2006"}]]
    elements = [{"unified_idx": 80, "type": "table_content", "table_index": 14, "data": rows, "rows": 3, "cols": 2}]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        [{"element_idx_start": 80.0, "element_idx_end": 80.2, "element_type": "table", "confidence": 0.85}]
    ))
    entries, _ = stage2.detect_entries_for_section(["Teaching"], elements, 80, 80, element_index_map=_idx_map(elements))
    assert [(e["element_idx_start"], e["element_idx_end"]) for e in entries] == [("80.0", "80.2")]
    assert "Genetics Course PBL Tutor" in entries[0]["text"]
    assert "recovered_row" not in entries[0]


@pytest.mark.parametrize("end", [9.1, 12, 10.3, 9.5])
def test_unresolvable_row_span_shrinks_to_its_start_and_recovers_the_rest(monkeypatch, end):
    """An end before the start (the model wrote 9.1 after 9.2), a bare
    element, another table's row, or a row the batch doesn't hold: the span
    can't be read row by row, so the entry keeps only its start row and #420
    recovers the rest."""
    rows = [[{"text": f"record number {i} for the award table"}] for i in range(4)]
    elements = [{"unified_idx": 9, "type": "table_content", "table_index": 2, "data": rows, "rows": 4, "cols": 1}]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        [{"element_idx_start": 9.2, "element_idx_end": end, "element_type": "table_row"}]
    ))
    entries, _ = stage2.detect_entries_for_section(["Awards"], elements, 9, 9, element_index_map=_idx_map(elements))
    by_idx = {e["element_idx_start"]: e for e in entries}
    assert by_idx["9.2"]["element_idx_end"] == "9.2"
    assert all(f"record number {i} " in _texts(entries) for i in range(4))


def _numbered_rows_table(n_rows, unified_idx=474):
    """One table_content element whose row r reads "row r alpha"."""
    rows = [[{"text": f"row {r} alpha"}] for r in range(n_rows)]
    return [{"unified_idx": unified_idx, "type": "table_content", "table_index": 3, "data": rows,
             "rows": n_rows, "cols": 1}]


def _delimiter_reply(start, end, quote, confidence="0.85"):
    """The model's reply text for one table_row delimiter; ``quote`` is '' for
    a bare JSON number (how the model writes 474.10) or '"' for a string."""
    return (f'[{{"element_idx_start": {quote}{start}{quote}, "element_idx_end": {quote}{end}{quote}, '
            f'"element_type": "table_row", "confidence": {confidence}}}]')


@pytest.mark.parametrize("quote", ["", '"'])
@pytest.mark.parametrize("start, end, last_row", [
    ("474.10", "474.11", 11),   # a range that STARTS on a row ending in 0 (#1228)
    ("474.10", "474.10", 10),   # one row ending in 0
    ("474.9", "474.10", 10),    # a range that ENDS on a row ending in 0
    ("474.10", "474.20", 20),   # both ends
])
def test_row_index_ending_in_zero_names_that_row_not_row_one(monkeypatch, quote, start, end, last_row):
    """#1228: the model writes a table row's index as a bare JSON number, and
    474.10 -- row 10 -- parsed to the float 474.1, which is row 1. A range
    starting there read as rows 1-11. The index must stay the text the model
    wrote, whether it is a bare number or a string."""
    elements = _numbered_rows_table(22)
    first_row = int(start.split(".")[1])
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _raw_llm_result(_delimiter_reply(start, end, quote)))
    entries, _ = stage2.detect_entries_for_section(["Grants"], elements, 474, 474, element_index_map=_idx_map(elements))
    by_idx = {e["element_idx_start"]: e for e in entries}
    claimed = by_idx[start]
    assert (claimed["element_idx_end"], claimed.get("recovered_row")) == (end, None)
    assert claimed["text"] == "\n".join(f"row {r} alpha" for r in range(first_row, last_row + 1))
    assert by_idx["474.1"]["recovered_row"] is True  # row 1 was never claimed by the model


def test_pair_entries_survive_a_later_range_that_starts_on_a_row_ending_in_zero(monkeypatch):
    """#1228 acceptance: 474.2-474.3 ... 474.8-474.9 and then 474.10-474.11 are
    five per-record entries. The last was read as 474.1-474.11, a span that
    contained the four before it, and remove_subset_delimiters dropped them."""
    elements = _numbered_rows_table(12)
    pairs = [(2, 3), (4, 5), (6, 7), (8, 9), (10, 11)]
    reply = "[" + ", ".join(
        f'{{"element_idx_start": 474.{a}, "element_idx_end": 474.{b}, "element_type": "table_row", "confidence": 0.9}}'
        for a, b in pairs) + "]"
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _raw_llm_result(reply))
    entries, _ = stage2.detect_entries_for_section(["Grants"], elements, 474, 474, element_index_map=_idx_map(elements))
    attested = [(e["element_idx_start"], e["element_idx_end"]) for e in entries if not e.get("recovered_row")]
    assert attested == [(f"474.{a}", f"474.{b}") for a, b in pairs]
    assert "row 10 alpha\nrow 11 alpha" == entries[-1]["text"]


def test_confidence_written_with_a_trailing_zero_stays_a_plain_float(monkeypatch):
    """Keeping the literal of a decimal must not change what the entry stores
    for the numbers that are not indices: 0.90 is the float 0.9 in the stage-2
    artifact, exactly as before."""
    elements = _numbered_rows_table(12)
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _raw_llm_result(_delimiter_reply("474.10", "474.11", "", "0.90")))
    entries, _ = stage2.detect_entries_for_section(["Grants"], elements, 474, 474, element_index_map=_idx_map(elements))
    confidence = {e["element_idx_start"]: e["confidence"] for e in entries}["474.10"]
    assert confidence == 0.9
    assert json.dumps(confidence) == "0.9"


@pytest.mark.parametrize("elem_type", ["table_content", "table"])
def test_multi_paragraph_cell_zero_takes_trailing_columns_on_its_entry_line(monkeypatch, elem_type):
    # #488: the row's date/institution columns attach to cell 0's FIRST
    # paragraph, not its last sub-bullet. Both element shapes, normal rows and
    # merged (pseudo) rows, so each of the four join sites is on the wire.
    normal = [{"text": "Entry title\n- sub bullet one\n- sub bullet two"}, {"text": "2024"}, {"text": "Some Org"}]
    single = [{"text": "Solo title"}, {"text": "2023"}]
    merged = [{"text": "Title A\n- bullet A\n\nTitle B\n- bullet B"}, {"text": "2020\n\n2021"}]
    elements = [{"unified_idx": 4, "type": elem_type, "table_index": 1, "data": [normal, single, merged]}]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": []}))
    entries, _ = stage2.detect_entries_for_section(["Service"], elements, 4, 4, element_index_map=_idx_map(elements))
    by_idx = {e["element_idx_start"]: e["text"] for e in entries}
    assert by_idx["4.0"] == "Entry title | 2024 | Some Org\n- sub bullet one\n- sub bullet two"
    assert by_idx["4.1"] == "Solo title | 2023"  # one-paragraph cell 0: unchanged
    assert by_idx["4.2.0"] == "Title A | 2020\n- bullet A"
    assert by_idx["4.2.1"] == "Title B | 2021\n- bullet B"


def test_table_content_with_no_row_data_falls_back_to_single_integer_element(monkeypatch):
    elements = [{"unified_idx": 20, "type": "table_content", "text": "Fallback summary text", "data": [], "rows": 0, "table_index": 3}]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"delimiters": [{"element_idx_start": 20, "element_idx_end": 20, "element_type": "table", "confidence": 0.5}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["Grants"], elements, 20, 20, element_index_map=_idx_map(elements))
    assert entries == [{
        "element_idx_start": 20, "element_idx_end": 20, "element_type": "table",
        "confidence": 0.5, "text": "Fallback summary text",
    }]


def test_legacy_table_multi_row_claimed_and_sibling_row_recovered(monkeypatch):
    elements = [{
        "unified_idx": 30, "type": "table", "table_index": 2,
        "data": [[{"text": "R0C0"}, {"text": "R0C1"}], [{"text": "R1C0"}, {"text": "R1C1"}]],
        "rows": 2, "cols": 2,
    }]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"delimiters": [{"element_idx_start": "30.1", "element_idx_end": "30.1", "element_type": "table_row", "confidence": 0.7}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["Committees"], elements, 30, 30, element_index_map=_idx_map(elements))
    by_idx = {e["element_idx_start"]: e for e in entries}
    assert by_idx["30.1"]["text"] == "R1C0 | R1C1"
    assert by_idx["30.0"]["text"] == "R0C0 | R0C1"
    assert by_idx["30.0"]["recovered_row"] is True


def test_legacy_table_single_row_falls_back_to_whole_table_element(monkeypatch):
    elements = [{
        "unified_idx": 40, "type": "table", "table_index": 5,
        "data": [[{"text": "Solo Row A"}, {"text": "Solo Row B"}]], "rows": 1, "cols": 2,
    }]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"delimiters": [{"element_idx_start": 40, "element_idx_end": 40, "element_type": "table", "confidence": 0.4}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["Misc"], elements, 40, 40, element_index_map=_idx_map(elements))
    # Single-row legacy tables never get split into table_row sub-indices --
    # they stay one integer-idx "table" element, cells tab-joined.
    assert entries == [{
        "element_idx_start": 40, "element_idx_end": 40, "element_type": "table",
        "confidence": 0.4, "text": "Solo Row A\tSolo Row B",
    }]


def test_non_integer_element_idx_is_silently_skipped(monkeypatch):
    # Defensive branch for an element whose idx is neither an int nor a
    # unified_idx-produced value -- it must be dropped without affecting
    # any other, well-formed element in the same doc_elements list.
    elements = [
        {"unified_idx": "not-an-int", "type": "paragraph", "text": "Should be skipped"},
        {"unified_idx": 7, "type": "paragraph", "text": "Real entry"},
    ]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"delimiters": [{"element_idx_start": 7, "element_idx_end": 7, "element_type": "paragraph", "confidence": 0.9}]}
    ))
    entries, _ = stage2.detect_entries_for_section(["Sec"], elements, 7, 7, element_index_map=_idx_map(elements))
    assert entries == [{
        "element_idx_start": 7, "element_idx_end": 7, "element_type": "paragraph",
        "confidence": 0.9, "text": "Real entry",
    }]


def test_table_header_not_excluded_by_header_indices_is_included_and_claimable(monkeypatch):
    # A table_header element NOT listed in header_indices (the "rare case"
    # the source comments call out) is added to section_elements/the prompt
    # like any other candidate, and can be claimed by an integer delimiter
    # exactly like a paragraph.
    elements = [{"unified_idx": 3, "type": "table_header", "text": "SUB HEADER"}]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(
        {"delimiters": [{"element_idx_start": 3, "element_idx_end": 3, "element_type": "table", "confidence": 0.6}]}
    ))
    entries, _ = stage2.detect_entries_for_section(
        ["Sec"], elements, 3, 3, header_indices=set(), element_index_map=_idx_map(elements)
    )
    assert entries == [{
        "element_idx_start": 3, "element_idx_end": 3, "element_type": "table",
        "confidence": 0.6, "text": "SUB HEADER",
    }]


def test_table_content_dict_and_string_row_shapes_are_recovered(monkeypatch):
    # extract_unified_elements always hands table_content a list-of-cell-dicts
    # row, but the function also defends a dict-shaped row and a bare string
    # row (row_data straight from JSON, or a pre-flattened value). Leave both
    # unclaimed so the #420 recovery backstop proves they were extracted at
    # all -- recovered_row entries only exist for rows the code actually saw.
    elements = [{
        "unified_idx": 9, "type": "table_content", "table_index": 4,
        "data": [{"text": "Dict row text"}, "Plain string row"], "rows": 2, "cols": 1,
    }]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": []}))
    entries, _ = stage2.detect_entries_for_section(["Sec"], elements, 9, 9, element_index_map=_idx_map(elements))
    by_idx = {e["element_idx_start"]: e for e in entries}
    assert by_idx["9.0"]["text"] == "Dict row text"
    assert by_idx["9.0"]["recovered_row"] is True
    assert by_idx["9.1"]["text"] == "Plain string row"
    assert by_idx["9.1"]["recovered_row"] is True


def test_legacy_table_pseudo_row_dict_row_and_string_row_all_recovered(monkeypatch):
    # Same dict/string row-shape defenses, but in the LEGACY "table" branch,
    # combined with a merged (pseudo-row-splittable) first row -- exercises
    # all three legacy sub-branches in one section.
    merged_row = [{"text": "A1\n\nA2"}, {"text": "B1\n\nB2"}]
    elements = [{
        "unified_idx": 12, "type": "table", "table_index": 6,
        "data": [merged_row, {"text": "Dict legacy row"}, "Plain legacy row"], "rows": 3, "cols": 2,
    }]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": []}))
    entries, _ = stage2.detect_entries_for_section(["Sec"], elements, 12, 12, element_index_map=_idx_map(elements))
    by_idx = {e["element_idx_start"]: e for e in entries}
    assert by_idx["12.0.0"]["text"] == "A1 | B1"
    assert by_idx["12.0.1"]["text"] == "A2 | B2"
    assert by_idx["12.1"]["text"] == "Dict legacy row"
    assert by_idx["12.2"]["text"] == "Plain legacy row"
    assert all(e["recovered_row"] is True for e in by_idx.values())


def test_batch_exception_is_swallowed_and_later_batch_still_succeeds(monkeypatch, caplog):
    # 51 elements force a second 50-element-cap batch (BATCH_SIZE=50). The
    # first batch's call_llm raises; the loop must not abort the section --
    # it logs and continues, and the second batch's entry still lands.
    elements = [_para(100 + i, f"Line {i}") for i in range(51)]
    state = {"n": 0}

    def flaky(**kw):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("simulated LLM outage")
        return _llm_result({"delimiters": [{"element_idx_start": 150, "element_idx_end": 150, "element_type": "paragraph", "confidence": 0.6}]})

    monkeypatch.setattr(stage2, "call_llm", flaky)
    with caplog.at_level(logging.WARNING, logger=stage2.__name__):
        entries, cost_info = stage2.detect_entries_for_section(
            ["Secret Header"], elements, 100, 150, element_index_map=_idx_map(elements)
        )
    assert state["n"] == 2
    # #639: the WARNING names the batch and the exception class only -- not
    # str(e), and not the section's CV header text.
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(m.strip() == "⚠ Error in batch 1: RuntimeError" for m in warnings), warnings
    assert not any("simulated LLM outage" in m or "Secret Header" in m for m in warnings), warnings
    assert entries == [{
        "element_idx_start": 150, "element_idx_end": 150, "element_type": "paragraph",
        "confidence": 0.6, "text": "Line 50",
    }]
    # Cost/tokens only reflect the surviving batch -- the raised batch never
    # reached the accumulation lines.
    assert cost_info["cost"] == 0.001
    assert cost_info["tokens"] == 10


def _truncating_llm(cut, calls):
    """A stage-2 call_llm stub whose reply is cut off (#2241) when `cut(indices)`
    holds for the batch's line indices; otherwise every line is its own entry."""
    from unified_pipeline.llm.bedrock import LLMTruncatedError

    def fake(**kw):
        indices = [int(i) for i in re.findall(r"^\[(\d+)\]", kw["messages"][1]["content"], re.MULTILINE)]
        calls.append(indices)
        if cut(indices):
            raise LLMTruncatedError("cut", stop_reason="max_tokens", result={
                "content": '{"delimiters": [', "cost": 0.005, "total_tokens": 7,
                "prompt_tokens": 5, "completion_tokens": 2, "finish_reason": "length"})
        return _llm_result({"delimiters": [
            {"element_idx_start": i, "element_idx_end": i, "element_type": "paragraph", "confidence": 0.9}
            for i in indices]})
    return fake


def _above(cap):
    return lambda indices: len(indices) > cap


def test_a_cut_off_batch_is_split_in_half_until_each_half_fits(monkeypatch):
    elements = [_para(100 + i, f"Line {i}") for i in range(8)]
    calls = []
    monkeypatch.setattr(stage2, "call_llm", _truncating_llm(lambda ix: 107 in ix and len(ix) > 1, calls))

    entries, cost_info = stage2.detect_entries_for_section(
        ["Talks"], elements, 100, 108, element_index_map=_idx_map(elements))

    assert [len(c) for c in calls] == [8, 4, 4, 2, 2, 1, 1]  # halves, never the same lines twice
    assert [(e["element_idx_start"], e["text"]) for e in entries] == [(100 + i, f"Line {i}") for i in range(8)]
    assert not any(e.get("gap_filled") for e in entries)  # every line has a model-attested entry
    assert cost_info["cost"] == pytest.approx(3 * 0.005 + 4 * 0.001)  # the cut-off calls were billed
    carry = cost_info["batch_carry"]
    assert (carry.truncated_calls, carry.truncated_single_lines, carry.failed_batches) == (3, 0, 0)


def test_one_line_still_cut_off_alone_is_left_to_the_gap_fill_and_counted(monkeypatch):
    elements = [_para(100, "Visiting lecture on synthetic widget dynamics, Example University, 2019"),
                _para(101, "Keynote address on synthetic widget regulation, Example Society, 2021")]
    calls = []
    monkeypatch.setattr(stage2, "call_llm", _truncating_llm(_above(0), calls))

    entries, cost_info = stage2.detect_entries_for_section(
        ["Talks"], elements, 100, 102, element_index_map=_idx_map(elements))

    assert [len(c) for c in calls] == [2, 1, 1]
    carry = cost_info["batch_carry"]
    assert (carry.truncated_calls, carry.truncated_single_lines) == (3, 2)
    # No reply claims either line: like a failed batch's lines, they are put back unattested.
    assert [(e["element_idx_start"], e.get("gap_filled")) for e in entries] == [(100, True), (101, True)]


def test_a_batch_cut_off_whatever_its_size_stops_after_three_calls(monkeypatch):
    """A runaway reply (cut off at any size) makes three calls, not 2n - 1.
    Every line is then put back by the gap fill, one entry each, and counted.
    The cut replies' complete delimiters are not read: before #2241 such a
    reply failed to parse and the batch's lines got no entry at all."""
    from unified_pipeline.llm.bedrock import LLMTruncatedError

    elements = [_para(100 + i, f"Invited lecture {i} on synthetic widget dynamics, Example University, 2019")
                for i in range(50)]
    calls = []

    def runaway(**kw):
        indices = [int(i) for i in re.findall(r"^\[(\d+)\]", kw["messages"][1]["content"], re.MULTILINE)]
        calls.append(indices)
        complete = ", ".join(json.dumps({"element_idx_start": i, "element_idx_end": i,
                                         "element_type": "paragraph", "confidence": 0.9})
                             for i in indices[:5])
        raise LLMTruncatedError("cut", stop_reason="max_tokens", result={
            "content": '{"delimiters": [' + complete + ', {"element_idx_st', "cost": 0.005,
            "total_tokens": 7, "prompt_tokens": 5, "completion_tokens": 2, "finish_reason": "length"})

    monkeypatch.setattr(stage2, "call_llm", runaway)

    entries, cost_info = stage2.detect_entries_for_section(
        ["Talks"], elements, 100, 150, element_index_map=_idx_map(elements))

    assert [len(c) for c in calls] == [50, 25, 25]
    carry = cost_info["batch_carry"]
    assert (carry.truncated_calls, carry.truncated_single_lines, carry.gap_filled_entries) == (3, 50, 50)
    assert cost_info["cost"] == pytest.approx(3 * 0.005)
    assert [(e["element_idx_start"], e.get("gap_filled")) for e in entries] == [(100 + i, True) for i in range(50)]


def test_a_cut_off_batch_splits_on_a_record_edge(monkeypatch):
    """#1226's record edge applies to the split too: with a record opening at
    line 3, the batch splits there, not half way through that record."""
    texts = ["Agency: A", "Detail a1", "Detail a2", "Agency: B", "Detail b1", "Detail b2", "Detail b3", "Detail b4"]
    elements = [_para(100 + i, text) for i, text in enumerate(texts)]
    calls = []
    monkeypatch.setattr(stage2, "call_llm", _truncating_llm(_above(5), calls))

    stage2.detect_entries_for_section(["Grants"], elements, 100, 108, element_index_map=_idx_map(elements))

    assert calls == [list(range(100, 108)), [100, 101, 102], list(range(103, 108))]


def test_batch_carry_report_sums_the_cut_off_counts_of_every_section():
    counts = [stage2.BatchCarryCounts(truncated_calls=1, truncated_single_lines=2),
              stage2.BatchCarryCounts(truncated_calls=3, truncated_single_lines=4)]

    total, _per_section = stage2._batch_carry_report(
        [{"batch_carry": c} for c in counts], [(["A"], 0, 1), (["B"], 1, 2)])

    assert (total["truncated_calls"], total["truncated_single_lines"]) == (4, 6)


def test_remove_subset_delimiters_collapses_subset_keeps_larger_span(monkeypatch):
    elements = [_para(10 + i, f"P{i}") for i in range(6)]  # idx 10..15
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": [
        {"element_idx_start": 10, "element_idx_end": 12, "element_type": "paragraph", "confidence": 0.5},
        {"element_idx_start": 10, "element_idx_end": 15, "element_type": "paragraph", "confidence": 0.9},
    ]}))
    entries, _ = stage2.detect_entries_for_section(["Sec"], elements, 10, 15, element_index_map=_idx_map(elements))
    assert len(entries) == 1
    assert entries[0]["element_idx_start"] == 10
    assert entries[0]["element_idx_end"] == 15
    assert entries[0]["text"] == "P0\tP1\tP2\tP3\tP4\tP5"


def test_overlapping_windows_reach_the_section_as_one_entry(monkeypatch):
    """#1433: windows that start inside one another, none containing the
    other, survive remove_subset_delimiters; the section returns them merged.
    The reply is out of order and carries a subset: the merge relies on
    remove_subset_delimiters sorting and pruning first."""
    elements = [_para(10 + i, f"P{i}") for i in range(6)]  # idx 10..15
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": [
        {"element_idx_start": 12, "element_idx_end": 14, "element_type": "paragraph", "confidence": 0.9},
        {"element_idx_start": 10, "element_idx_end": 13, "element_type": "paragraph", "confidence": 0.5},
        {"element_idx_start": 11, "element_idx_end": 12, "element_type": "paragraph", "confidence": 0.9},
    ]}))
    entries, _ = stage2.detect_entries_for_section(["Sec"], elements, 10, 15, element_index_map=_idx_map(elements))
    assert [(e["element_idx_start"], e["element_idx_end"], e["text"]) for e in entries] == [
        (10, 14, "P0\tP1\tP2\tP3\tP4")]


def test_malformed_and_out_of_bounds_delimiters_are_silently_ignored(monkeypatch):
    # The malformed and out-of-bounds delimiters must be individually SKIPPED
    # (the isinstance/bounds guards `continue` past them), not treated as a
    # batch-fatal error -- a THIRD, well-formed delimiter in the same LLM
    # response must still land. Asserting only `entries == []` here would
    # also pass if the malformed delimiter instead raised and the batch's
    # outer `except Exception` swallowed it (a different, wrong route that
    # happens to yield the same empty result for THIS shape) -- see #6.1:
    # a fallback assertion must distinguish the intended route from the
    # error-swallow route, so the valid delimiter's presence is the real
    # proof the loop kept going rather than aborting.
    elements = [_para(10 + i, f"P{i}") for i in range(6)]  # idx 10..15
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": [
        {"element_idx_start": "weird", "element_idx_end": 12},  # not int, no "." -> skipped
        {"element_idx_start": 999, "element_idx_end": 999},      # in-bounds type, but out of section range
        {"element_idx_start": 11, "element_idx_end": 11, "element_type": "paragraph", "confidence": 0.8},
    ]}))
    entries, cost_info = stage2.detect_entries_for_section(["Sec"], elements, 10, 15, element_index_map=_idx_map(elements))
    assert entries == [{
        "element_idx_start": 11, "element_idx_end": 11, "element_type": "paragraph",
        "confidence": 0.8, "text": "P1",
    }]
    assert cost_info["cost"] == 0.001



def test_reversed_paragraph_span_is_swapped_and_keeps_its_text(monkeypatch, caplog):
    """#1738: (12, 10) used to pass the bounds test and build its text from an
    empty range, so the entry was dropped as noise and its lines became break."""
    elements = [_para(10 + i, f"P{i}") for i in range(4)]  # idx 10..13
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": [
        {"element_idx_start": 12, "element_idx_end": 10, "element_type": "paragraph", "confidence": 0.8},
        {"element_idx_start": 13, "element_idx_end": 13, "element_type": "paragraph", "confidence": 0.8},
    ]}))
    with caplog.at_level("WARNING", logger=stage2.__name__):
        entries, _ = stage2.detect_entries_for_section(["Sec"], elements, 10, 13, element_index_map=_idx_map(elements))
    assert entries == [
        {"element_idx_start": 10, "element_idx_end": 12, "element_type": "paragraph",
         "confidence": 0.8, "text": "P0\tP1\tP2"},
        {"element_idx_start": 13, "element_idx_end": 13, "element_type": "paragraph",
         "confidence": 0.8, "text": "P3"},
    ]
    assert "Swapped 1 reversed entry span(s) (end before start) in batch 1 [Sec]" in caplog.text

def test_pre_llm_scrub_wire_dob_and_ssn_never_reach_call_llm_messages(monkeypatch, tmp_path):
    """#847 wire test: `extract_unified_elements`'s pre-LLM scrub survives
    into the EXACT `messages` stage 2 hands to `call_llm` -- driven from a
    real synthetic docx through the real reader, not a hand-built element
    dict, so nothing between the reader and the prompt can silently
    reintroduce a raw value."""
    from unified_pipeline.core.docx_structure_extractor import extract_unified_elements

    doc = Document()
    doc.add_paragraph("Date of Birth: 01/02/1970")
    doc.add_paragraph("SSN: 123-45-6789")
    docx_path = tmp_path / "wire_test.docx"
    doc.save(str(docx_path))
    elements = extract_unified_elements(str(docx_path))["elements"]

    captured = {}

    def fake(**kwargs):
        captured["messages"] = kwargs["messages"]
        return _llm_result({"delimiters": []})

    monkeypatch.setattr(stage2, "call_llm", fake)
    stage2.detect_entries_for_section(
        ["S"], elements,
        elements[0]["unified_idx"], elements[-1]["unified_idx"],
        element_index_map=_idx_map(elements),
    )

    prompt_text = "\n".join(m["content"] for m in captured["messages"])
    assert "01/02/1970" not in prompt_text
    assert "123-45-6789" not in prompt_text
    assert "[withheld]" in prompt_text


def test_pre_llm_scrub_wire_dob_in_table_cells_never_reach_call_llm_messages(monkeypatch, tmp_path):
    """#847 round 2 wire test: a DOB label in one table CELL and its value
    in the NEXT cell of the same row -- stage 2 builds its table-row prompt
    text by joining `elem["data"]` cells directly
    (`" | ".join(cell.get("text") ...)`, stage_2_entry_extraction.py), so
    the scrub must have already run per-cell, not just on the element's own
    joined `text` field."""
    from unified_pipeline.core.docx_structure_extractor import extract_unified_elements

    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Date of Birth:"
    table.cell(0, 1).text = "01/02/1970"
    docx_path = tmp_path / "wire_test_table.docx"
    doc.save(str(docx_path))
    elements = extract_unified_elements(str(docx_path))["elements"]

    captured = {}

    def fake(**kwargs):
        captured["messages"] = kwargs["messages"]
        return _llm_result({"delimiters": []})

    monkeypatch.setattr(stage2, "call_llm", fake)
    stage2.detect_entries_for_section(
        ["S"], elements,
        elements[0]["unified_idx"], elements[-1]["unified_idx"],
        element_index_map=_idx_map(elements),
    )

    prompt_text = "\n".join(m["content"] for m in captured["messages"])
    assert "01/02/1970" not in prompt_text
    assert "[withheld]" in prompt_text


# =============================================================== run_stage_2 (end to end)

def test_run_stage_2_flat_hierarchy_sorts_headers_content_and_breaks(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    for text in ["Jane Researcher", "EDUCATION", "PhD, Somewhere University, 2001", "AWARDS", "", "Best Paper Award, 2010"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "flat.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "flat_h.json", "TESTUID2",
        hierarchy_with_indices=[
            {"text": "Education", "level": "H1", "element_idx": 1, "children": []},
            {"text": "Awards", "level": "H1", "element_idx": 3, "children": []},
        ],
        section_boundaries=[
            {"hierarchy": ["Education"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False},
            {"hierarchy": ["Awards"], "element_idx_start": 3, "element_idx_end": 5, "has_children": False},
        ],
    )
    calls = []
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Education": [{"element_idx_start": 2, "element_idx_end": 2, "element_type": "paragraph", "confidence": 0.95}],
        "Awards": [{"element_idx_start": 5, "element_idx_end": 5, "element_type": "paragraph", "confidence": 0.85}],
    }, calls)

    output_data, output_path = stage2.run_stage_2(str(docx_path), str(hpath))

    assert tmp_path in output_path.parents
    assert len(calls) == 3
    assert output_data["document_uid"] == "TESTUID2"
    assert output_data["document_length"] == 6
    assert output_data["total_cost"] == pytest.approx(0.003)
    assert output_data["total_tokens"] == 30
    assert output_data["coverage"]["coverage_percentage"] == 100.0
    assert output_data["coverage"]["unaccounted_indices"] == []

    entries = output_data["entries"]
    # Sort order follows element_idx_start ascending regardless of which
    # section/entry-type produced the record.
    assert [(e["element_idx_start"], e["element_type"], e["text"]) for e in entries] == [
        (0, "paragraph", "Jane Researcher"),
        (1, "header", "EDUCATION"),
        (2, "paragraph", "PhD, Somewhere University, 2001"),
        (3, "header", "AWARDS"),
        (4, "break", ""),
        (5, "paragraph", "Best Paper Award, 2010"),
    ]
    assert entries[0]["hierarchy"] == ["Personal Data"]
    assert entries[2]["hierarchy"] == ["Education"]
    assert entries[4]["hierarchy"] == ["Awards"]
    assert entries[5]["hierarchy"] == ["Awards"]

    # What's on disk must match what was returned.
    on_disk = json.loads(output_path.read_text())
    assert on_disk == output_data


def test_run_stage_2_promotes_a_heading_stage_1b_could_not_place(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    for text in ["Jane Researcher", "TALKS", "Talk one, 2001", "POSTERS (selected)", "Poster one, 2002"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "unlocated.docx"
    doc.save(docx_path)

    # 1b kept POSTERS in its hierarchy but found no line for it, so the
    # TALKS section runs over the POSTERS line.
    hpath = _write_hierarchy(
        tmp_path, "unlocated_h.json", "TESTUID3",
        hierarchy_with_indices=[
            {"text": "TALKS", "level": "H1", "element_idx": 1, "synthetic": False, "children": []},
            {"text": "POSTERS", "level": "H1", "element_idx": None, "synthetic": False, "children": []},
        ],
        section_boundaries=[
            {"hierarchy": ["TALKS"], "element_idx_start": 1, "element_idx_end": 4, "has_children": False},
        ],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "TALKS": [
            {"element_idx_start": 2, "element_idx_end": 2, "element_type": "paragraph", "confidence": 0.9},
            {"element_idx_start": 4, "element_idx_end": 4, "element_type": "paragraph", "confidence": 0.9},
        ],
    })

    output_data, output_path = stage2.run_stage_2(str(docx_path), str(hpath))

    assert [(e["element_idx_start"], e["element_type"], e["hierarchy"]) for e in output_data["entries"]] == [
        (0, "paragraph", ["Personal Data"]),
        (1, "header", ["TALKS"]),
        (2, "paragraph", ["TALKS"]),
        (3, "header", ["POSTERS"]),
        (4, "paragraph", ["POSTERS"]),
    ]
    assert output_data["coverage"]["header_entries"] == 2
    assert output_data["coverage"]["break_entries"] == 0
    assert json.loads(output_path.read_text()) == output_data


#: #1656: the records a synthetic body-level content control holds.
_CONTROL_RECORDS = [f"Doe J, Roe K. Synthetic study {i} of example outcomes. J Example. 2001;{i}:1-9."
                    for i in range(1, 30)]
_NESTED_RECORD = "Nested record, Example Society, 2003"


def _w_p(text: str) -> str:
    return f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def _content_control_docx(tmp_path: Path) -> Path:
    """Owner line, then one body-level content control holding the
    PUBLICATIONS heading, 29 records (30 paragraphs), a nested control and a
    table, then PATENTS and one record outside it."""
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    table = ('<w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="3000"/><w:gridCol w:w="3000"/></w:tblGrid>'
             '<w:tr><w:tc>' + _w_p("2010") + '</w:tc><w:tc>' + _w_p("Example Award for synthetic research")
             + '</w:tc></w:tr></w:tbl>')
    inner = (_w_p("PUBLICATIONS") + "".join(_w_p(r) for r in _CONTROL_RECORDS)
             + f"<w:sdt><w:sdtContent>{_w_p(_NESTED_RECORD)}</w:sdtContent></w:sdt>" + table)
    doc = Document()
    doc.add_paragraph("Example Person")
    patents = doc.add_paragraph("PATENTS")
    doc.add_paragraph("Example patent for a synthetic device, 2015")
    patents._p.addprevious(parse_xml(f'<w:sdt {nsdecls("w")}><w:sdtContent>{inner}</w:sdtContent></w:sdt>'))
    path = tmp_path / "content_control.docx"
    doc.save(path)
    return path


def test_run_stage_2_reads_a_body_content_control_into_its_sections(tmp_path, monkeypatch):
    """#1656 wire test: docx -> stage-1 elements -> stage 2's prompt and
    entries. RSFOYB's body content control held 889 of its 950 paragraphs
    and stage 2 saw none of them."""
    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _content_control_docx(tmp_path)
    # 0 owner, 1 PUBLICATIONS, 2-30 records, 31 nested, 32 table, 33 PATENTS, 34 patent.
    hpath = _write_hierarchy(
        tmp_path, "cc_h.json", "TESTCC1",
        hierarchy_with_indices=[
            {"text": "PUBLICATIONS", "level": "H1", "element_idx": 1, "children": []},
            {"text": "PATENTS", "level": "H1", "element_idx": 33, "children": []},
        ],
        section_boundaries=[
            {"hierarchy": ["PUBLICATIONS"], "element_idx_start": 1, "element_idx_end": 32, "has_children": False},
            {"hierarchy": ["PATENTS"], "element_idx_start": 33, "element_idx_end": 34, "has_children": False},
        ],
    )
    prompts = {}

    def fake(**kwargs):
        prompt = kwargs["messages"][1]["content"]
        header_line = next(line for line in prompt.splitlines() if "CV Section Header" in line)
        prompts[header_line] = prompt
        if "`PUBLICATIONS`" in header_line:
            return _llm_result({"delimiters": [
                {"element_idx_start": i, "element_idx_end": i, "element_type": "paragraph", "confidence": 0.9}
                for i in range(2, 32)]})
        return _llm_result({"delimiters": []})

    monkeypatch.setattr(stage2, "call_llm", fake)
    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))

    publications_prompt = next(p for h, p in prompts.items() if "`PUBLICATIONS`" in h)
    assert _CONTROL_RECORDS[16] in publications_prompt
    assert "Example Award for synthetic research" in publications_prompt
    assert output_data["document_length"] == 35
    by_idx = {e["element_idx_start"]: e for e in output_data["entries"]}
    assert (by_idx[1]["element_type"], by_idx[1]["text"]) == ("header", "PUBLICATIONS")
    assert [by_idx[i]["text"] for i in range(2, 32)] == [*_CONTROL_RECORDS, _NESTED_RECORD]
    assert all(by_idx[i]["hierarchy"] == ["PUBLICATIONS"] for i in range(2, 32))
    assert by_idx[33]["text"] == "PATENTS"


def test_run_stage_2_strip_template_instructions_true_drops_instruction_entry(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    for text in ["Jane Doe", "EDUCATION", "Faculty Curriculum Vitae Template"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "tmpl.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "tmpl_h.json", "TMPL1",
        hierarchy_with_indices=[{"text": "Education", "level": "H1", "element_idx": 1, "children": []}],
        section_boundaries=[{"hierarchy": ["Education"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False}],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Education": [{"element_idx_start": 2, "element_idx_end": 2, "element_type": "paragraph", "confidence": 0.85}],
    })

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))  # default strip=True

    texts = [e["text"] for e in output_data["entries"]]
    assert "Faculty Curriculum Vitae Template" not in texts
    assert texts == ["Jane Doe", "EDUCATION"]
    assert output_data["total_entries"] == 2
    # Coverage is computed from index-assignment tracking BEFORE the
    # template filter runs, so the filtered-out index still counts as
    # "covered" even though its entry vanished from the final list.
    assert output_data["coverage"]["coverage_percentage"] == 100.0


def test_run_stage_2_strip_template_instructions_false_keeps_instruction_entry(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    for text in ["Jane Doe", "EDUCATION", "Faculty Curriculum Vitae Template"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "tmpl2.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "tmpl2_h.json", "TMPL2",
        hierarchy_with_indices=[{"text": "Education", "level": "H1", "element_idx": 1, "children": []}],
        section_boundaries=[{"hierarchy": ["Education"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False}],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Education": [{"element_idx_start": 2, "element_idx_end": 2, "element_type": "paragraph", "confidence": 0.85}],
    })

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath), strip_template_instructions=False)

    texts = [e["text"] for e in output_data["entries"]]
    assert texts == ["Jane Doe", "EDUCATION", "Faculty Curriculum Vitae Template"]
    assert output_data["total_entries"] == 3


def test_run_stage_2_drops_an_older_template_revision_s_reworded_instruction(tmp_path, monkeypatch):
    """#829: a faculty copy of another template revision words the licensure
    note "...to the NYP Hospital staff..." where the tracked 2020 template
    says "...to the Hospital staff...". Kept, it was classified F1 and stage
    4 read "New York State" out of it as a license the faculty member does
    not hold. The near-match drops it; the real licence row beside it stays."""
    _redirect_output_manager(monkeypatch, tmp_path)

    note = ("Licensure: Every physician appointed to the NYP Hospital staff, except "
            "interns, and aliens in the US via non-immigrant visas, must have a New "
            "York State license or a temporary certificate in lieu of the license.")
    doc = Document()
    for text in ["Jane Doe", "LICENSURE", note, "Fictional State Medical License 12345"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "lic.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "lic_h.json", "LIC1",
        hierarchy_with_indices=[{"text": "Licensure", "level": "H1", "element_idx": 1, "children": []}],
        section_boundaries=[{"hierarchy": ["Licensure"], "element_idx_start": 1, "element_idx_end": 3, "has_children": False}],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Licensure": [
            {"element_idx_start": 2, "element_idx_end": 2, "element_type": "paragraph", "confidence": 0.85},
            {"element_idx_start": 3, "element_idx_end": 3, "element_type": "paragraph", "confidence": 0.85},
        ],
    })

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))

    texts = [e["text"] for e in output_data["entries"]]
    assert note not in texts
    assert "Fictional State Medical License 12345" in texts


def test_run_stage_2_cancel_check_raises_mid_run_and_no_output_is_written(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    for text in ["Jane Researcher", "EDUCATION", "PhD content", "AWARDS", "", "Best Paper Award, 2010"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "cancel.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "cancel_h.json", "CANCEL1",
        hierarchy_with_indices=[
            {"text": "Education", "level": "H1", "element_idx": 1, "children": []},
            {"text": "Awards", "level": "H1", "element_idx": 3, "children": []},
        ],
        section_boundaries=[
            {"hierarchy": ["Education"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False},
            {"hierarchy": ["Awards"], "element_idx_start": 3, "element_idx_end": 5, "has_children": False},
        ],
    )
    calls = []
    _route_call_llm(monkeypatch, {}, calls)

    class _Cancelled(Exception):
        pass

    state = {"n": 0}

    def cancel_check():
        state["n"] += 1
        if state["n"] == 2:  # allow the first section (Personal Data) through
            raise _Cancelled("stop")

    # #881 made run_stage_2's default `workers` > 1 (sections run on a pool);
    # this test pins the exact pre-#881 serial call count, so it needs
    # workers=1 explicitly -- the concurrent cancel behavior itself is
    # covered by test_cancel_raised_in_one_section_starts_no_further_llm_call
    # below.
    with pytest.raises(_Cancelled):
        stage2.run_stage_2(str(docx_path), str(hpath), cancel_check=cancel_check, workers=1)

    assert state["n"] == 2
    assert len(calls) == 1  # only Personal Data's section actually ran
    om = _RealOutputManager(str(docx_path), base_output_dir=tmp_path)
    assert not om.get_stage2_path().exists()


def test_run_stage_2_parent_header_and_dedup_of_duplicate_header_record(tmp_path, monkeypatch):
    # A has_children parent whose own header sits before its subsection:
    # the header gets emitted once via the parent_header_indices pre-loop
    # AND once via the enclosing "Personal Data" preamble's own per-section
    # header loop (both cover element_idx_start=0) -- filter_extraction_noise
    # must collapse the exact duplicate down to a single header entry.
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    for text in ["PUBLICATIONS", "Intro paragraph before Books subsection", "BOOKS", "Book Title Two Thousand Twenty"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "nested.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "nested_h.json", "NESTED2",
        hierarchy_with_indices=[{
            "text": "Publications", "level": "H1", "element_idx": 0,
            "children": [{"text": "Books", "level": "H2", "element_idx": 2, "children": []}],
        }],
        section_boundaries=[
            {"hierarchy": ["Publications"], "element_idx_start": 0, "element_idx_end": 3, "has_children": True},
            {"hierarchy": ["Publications", "Books"], "element_idx_start": 2, "element_idx_end": 3, "has_children": False},
        ],
    )
    calls = []
    _route_call_llm(monkeypatch, {
        "Publications > Books": [{"element_idx_start": 3, "element_idx_end": 3, "element_type": "paragraph", "confidence": 0.85}],
        "Publications": [{"element_idx_start": 1, "element_idx_end": 1, "element_type": "paragraph", "confidence": 0.9}],
    }, calls)

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))

    assert len(calls) == 3  # Personal Data (no content claimed there), Publications, Publications > Books
    entries = output_data["entries"]
    assert len(entries) == 4
    headers_at_zero = [e for e in entries if e["element_idx_start"] == 0]
    assert len(headers_at_zero) == 1
    assert headers_at_zero[0]["element_type"] == "header"
    assert headers_at_zero[0]["text"] == "PUBLICATIONS"
    assert headers_at_zero[0]["hierarchy"] == ["Publications"]

    assert [(e["element_idx_start"], e["element_type"], e["text"], e["hierarchy"]) for e in entries] == [
        (0, "header", "PUBLICATIONS", ["Publications"]),
        (1, "paragraph", "Intro paragraph before Books subsection", ["Publications"]),
        (2, "header", "BOOKS", ["Publications", "Books"]),
        (3, "paragraph", "Book Title Two Thousand Twenty", ["Publications", "Books"]),
    ]
    assert output_data["coverage"]["coverage_percentage"] == 100.0


def test_run_stage_2_extracts_parent_body_when_its_child_precedes_it(tmp_path, monkeypatch):
    # #1693: stage 1a nested a child heading under a parent that appears
    # after it, and the parent is the last header in the document. The
    # parent's body (4-6) used to land in coverage.unaccounted_indices.
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    for text in ["Jane Doe", "BOOK CHAPTERS", "Chapter One", "PUBLICATIONS", "Article One", "Article Two", "Article Three"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "child_first.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "child_first_h.json", "CHILD1",
        hierarchy_with_indices=[{
            "text": "Publications", "level": "H1", "element_idx": 3,
            "children": [{"text": "Book Chapters", "level": "H2", "element_idx": 1, "children": []}],
        }],
        section_boundaries=[
            {"hierarchy": ["Publications", "Book Chapters"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False},
            {"hierarchy": ["Publications"], "element_idx_start": 3, "element_idx_end": 6, "has_children": True},
        ],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Publications > Book Chapters": [{"element_idx_start": 2, "element_idx_end": 2, "element_type": "paragraph", "confidence": 0.9}],
        "Publications": [{"element_idx_start": i, "element_idx_end": i, "element_type": "paragraph", "confidence": 0.9} for i in (4, 5, 6)],
    })

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))

    assert output_data["coverage"]["unaccounted_indices"] == []
    assert [(e["element_idx_start"], e["text"], e["hierarchy"]) for e in output_data["entries"] if e["element_type"] == "paragraph" and e["element_idx_start"] >= 4] == [
        (4, "Article One", ["Publications"]),
        (5, "Article Two", ["Publications"]),
        (6, "Article Three", ["Publications"]),
    ]


def _build_table_gap_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Shared fixture for the two table/doc_length coverage tests below: a
    table sandwiched BETWEEN two paragraphs (the realistic shape, not last
    in the doc), one row LLM-claimed and its sibling recovered by the #420
    backstop. With the table mid-document its own unified index (2) falls
    inside range(doc_length), which is what lets the parent-index-tracking
    code (and the coverage_percentage bug below) actually be exercised --
    with the table last, index 2 sits outside range(doc_length) and every
    assertion here would be trivially satisfied regardless."""
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    doc.add_paragraph("Jane Doe")
    doc.add_paragraph("AWARDS")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "2020"
    table.cell(0, 1).text = "Best Paper"
    table.cell(1, 0).text = "2021"
    table.cell(1, 1).text = "Rising Star"
    doc.add_paragraph("Committee reviewer, NIH study section, 2022")
    docx_path = tmp_path / "tbl.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "tbl_h.json", "TBL1",
        hierarchy_with_indices=[{"text": "Awards", "level": "H1", "element_idx": 1, "children": []}],
        section_boundaries=[{"hierarchy": ["Awards"], "element_idx_start": 1, "element_idx_end": 3, "has_children": False}],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Awards": [
            {"element_idx_start": "2.1", "element_idx_end": "2.1", "element_type": "table_row", "confidence": 0.8},
            {"element_idx_start": 3, "element_idx_end": 3, "element_type": "paragraph", "confidence": 0.9},
        ],
    })

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))
    return output_data


def test_run_stage_2_sorts_table_row_string_indices_and_counts_table_element_in_doc_length(tmp_path, monkeypatch):
    output_data = _build_table_gap_fixture(tmp_path, monkeypatch)

    # A whole table occupies exactly ONE unified index. Since #870,
    # document_length is the unified element count (paragraphs + tables),
    # not num_paragraphs + num_empty, so it includes the table's own index
    # (0, 1, 2, 3 -- four elements) even though the table's rows are
    # addressed by string sub-indices within `entries`.
    assert output_data["document_length"] == 4

    entries = output_data["entries"]
    assert [e["element_idx_start"] for e in entries] == [0, 1, "2.0", "2.1", 3]
    row0, row1 = entries[2], entries[3]
    assert row0["text"] == "2020 | Best Paper" and row0["recovered_row"] is True
    assert row1["text"] == "2021 | Rising Star" and row1.get("recovered_row") is not True
    assert row1["confidence"] == 0.8
    assert entries[4]["text"] == "Committee reviewer, NIH study section, 2022"

    # The table's own unified index (2) must be tracked as assigned via its
    # claimed/recovered rows' parent link -- not left to surface as a
    # spurious "break"/unaccounted gap between the header and the trailing
    # paragraph.
    coverage = output_data["coverage"]
    assert coverage["unaccounted_indices"] == []
    assert not any(e["element_type"] == "break" for e in entries)


def test_run_stage_2_coverage_percentage_never_exceeds_100_percent(tmp_path, monkeypatch):
    # Same fixture as the sort-order test above. Every doc index is
    # accounted for there (coverage.unaccounted_indices == []), so a correct
    # coverage metric must read exactly 100% -- never a figure inflated by
    # triple-counting one table row across its string sub-index, its
    # sibling's string sub-index, and their shared artificial int parent
    # marker on top of the real integer positions.
    output_data = _build_table_gap_fixture(tmp_path, monkeypatch)
    coverage = output_data["coverage"]
    assert coverage["coverage_percentage"] <= 100.0
    assert coverage["coverage_percentage"] == pytest.approx(100.0)
    assert coverage["assigned_indices"] <= output_data["document_length"]


def test_run_stage_2_coverage_percentage_bounded_when_table_is_last_section(tmp_path, monkeypatch):
    # Distinct shape from the fixture above: with NO paragraph after the
    # table. Before #870, the table's own unified index (2) sat OUTSIDE
    # range(document_length) == {0, 1} (document_length counted only the 2
    # real paragraphs), so an unbounded integer_assigned would have read
    # len({0, 1, 2}) / 2 == 150% -- only intersecting with
    # range(document_length) (_bound_coverage_indices) kept that at 100%.
    # Since #870, document_length is the unified element count (3: two
    # paragraphs + the table), so index 2 is naturally inside the range and
    # this configuration can no longer overflow by construction -- this is
    # now a plain regression guard that coverage still reads 100% here.
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    doc.add_paragraph("Jane Doe")
    doc.add_paragraph("AWARDS")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "2020"
    table.cell(0, 1).text = "Best Paper"
    table.cell(1, 0).text = "2021"
    table.cell(1, 1).text = "Rising Star"
    docx_path = tmp_path / "tbl_last.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "tbl_last_h.json", "TBL2",
        hierarchy_with_indices=[{"text": "Awards", "level": "H1", "element_idx": 1, "children": []}],
        section_boundaries=[{"hierarchy": ["Awards"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False}],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Awards": [
            {"element_idx_start": "2.1", "element_idx_end": "2.1", "element_type": "table_row", "confidence": 0.8},
        ],
    })

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))

    assert output_data["document_length"] == 3
    coverage = output_data["coverage"]
    assert coverage["unaccounted_indices"] == []
    assert coverage["assigned_indices"] <= output_data["document_length"]
    assert coverage["coverage_percentage"] <= 100.0
    assert coverage["coverage_percentage"] == pytest.approx(100.0)


def test_run_stage_2_no_personal_data_preamble_when_first_element_is_mapped_header(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    doc.add_paragraph("EDUCATION")
    doc.add_paragraph("PhD content here")
    docx_path = tmp_path / "nopre.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "nopre_h.json", "NOPRE1",
        hierarchy_with_indices=[{"text": "Education", "level": "H1", "element_idx": 0, "children": []}],
        section_boundaries=[{"hierarchy": ["Education"], "element_idx_start": 0, "element_idx_end": 1, "has_children": False}],
    )
    calls = []
    _route_call_llm(monkeypatch, {
        "Education": [{"element_idx_start": 1, "element_idx_end": 1, "element_type": "paragraph", "confidence": 0.9}],
    }, calls)

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))

    assert len(calls) == 1  # a single section call -- no separate Personal Data section
    assert not any(e["hierarchy"] == ["Personal Data"] for e in output_data["entries"])
    assert [e["element_type"] for e in output_data["entries"]] == ["header", "paragraph"]


def test_run_stage_2_reports_unaccounted_indices_for_gap_between_sibling_sections(tmp_path, monkeypatch):
    # extract_leaf_sections_with_boundaries only fills the gap between a
    # PARENT header and its first child -- a gap between two unrelated
    # top-level siblings is claimed by neither section's range and is never
    # visited by any header/content/break assignment loop at all.
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    for text in ["Jane Doe", "SECTION A", "A content", "orphan line 1", "orphan line 2", "SECTION B", "B content"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "gap.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "gap_h.json", "GAP1",
        hierarchy_with_indices=[
            {"text": "Section A", "level": "H1", "element_idx": 1, "children": []},
            {"text": "Section B", "level": "H1", "element_idx": 5, "children": []},
        ],
        section_boundaries=[
            {"hierarchy": ["Section A"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False},
            {"hierarchy": ["Section B"], "element_idx_start": 5, "element_idx_end": 6, "has_children": False},
        ],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Section A": [{"element_idx_start": 2, "element_idx_end": 2, "element_type": "paragraph", "confidence": 0.9}],
        "Section B": [{"element_idx_start": 6, "element_idx_end": 6, "element_type": "paragraph", "confidence": 0.9}],
    })

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))

    assert output_data["coverage"]["unaccounted_indices"] == [3, 4]
    assert output_data["coverage"]["coverage_percentage"] == pytest.approx(71.4)
    assert not any(3 <= e["element_idx_start"] <= 4 for e in output_data["entries"] if isinstance(e["element_idx_start"], int))


def test_run_stage_2_autodetects_hierarchy_json_when_not_given(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    doc.add_paragraph("EDUCATION")
    doc.add_paragraph("PhD content here")
    docx_path = tmp_path / "auto.docx"
    doc.save(docx_path)

    # Pre-place the hierarchy JSON exactly where om.get_stage1b_path() looks.
    om = _RealOutputManager(str(docx_path), base_output_dir=tmp_path)
    hpath = om.get_stage1b_path()
    hpath.parent.mkdir(parents=True, exist_ok=True)
    hpath.write_text(json.dumps({
        "document_uid": "AUTO1",
        "hierarchy_with_indices": [{"text": "Education", "level": "H1", "element_idx": 0, "children": []}],
        "section_boundaries": [{"hierarchy": ["Education"], "element_idx_start": 0, "element_idx_end": 1, "has_children": False}],
    }))
    _route_call_llm(monkeypatch, {
        "Education": [{"element_idx_start": 1, "element_idx_end": 1, "element_type": "paragraph", "confidence": 0.9}],
    })

    output_data, _ = stage2.run_stage_2(str(docx_path))

    assert output_data["document_uid"] == "AUTO1"


def test_run_stage_2_doc_length_is_unified_element_count_and_flags_trailing_paragraph(tmp_path, monkeypatch):
    # #870: doc_length used to be num_paragraphs + num_empty (2 real
    # paragraphs + the trailing one = 3 here), one less than the 4-element
    # unified stream (paragraph, header, table, trailing paragraph) because
    # that count ignores the table. A trailing paragraph placed AFTER the
    # last section boundary (element_idx_end=2, stopping at the table) is
    # never visited by any header/content/break assignment loop, so it is
    # never in all_assigned_indices either way -- but under the old
    # doc_length (3) it also fell OUTSIDE range(doc_length), so
    # _bound_coverage_indices could never flag it: range(3) == {0, 1, 2}
    # already reads "fully covered" without index 3 ever being checked.
    # Under the fixed doc_length (4, the real element count), range(4)
    # includes index 3 and the loss becomes visible in unaccounted_indices.
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    doc.add_paragraph("Jane Doe")
    doc.add_paragraph("AWARDS")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "2020"
    table.cell(0, 1).text = "Best Paper"
    doc.add_paragraph("Committee reviewer, NIH study section, 2022")
    docx_path = tmp_path / "trailing.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "trailing_h.json", "TRAIL1",
        hierarchy_with_indices=[{"text": "Awards", "level": "H1", "element_idx": 1, "children": []}],
        # Stops at the table (element_idx_end=2) -- the trailing paragraph
        # (index 3) is outside every section's range, mirroring a stage 1b
        # hierarchy that never mapped it (the real #870 shape).
        section_boundaries=[{"hierarchy": ["Awards"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False}],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Awards": [],  # table row left unclaimed -- recovered as a break, not a content entry
    })

    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath))

    assert output_data["document_length"] == 4
    coverage = output_data["coverage"]
    assert coverage["unaccounted_indices"] == [3]
    # The pre-#870 denominator (3) would have bounded range() to {0, 1, 2},
    # masking index 3 entirely rather than flagging it.
    old_doc_length = 3
    assert 3 not in set(range(old_doc_length))
    assert not any(e["element_idx_start"] == 3 for e in output_data["entries"])


# ================================================ run_stage_2: section pool (#881)
#
# run_stage_2 now extracts each section's entries on a thread pool
# (map_in_order, core/batch_pool.py) instead of one after another -- same
# shape as stage 3b's group pool (_classify_group / _group_progress_printer /
# run_stage_3b's map_in_order call). A synthetic doc with several sibling
# top-level sections (plus the "Personal Data" preamble) gives map_in_order
# real width to fan out over.

_MANY_SECTIONS = [f"SECTION {i:02d}" for i in range(8)]


def _build_many_sections_docx(tmp_path: Path) -> Path:
    doc = Document()
    doc.add_paragraph("Jane Researcher")
    for name in _MANY_SECTIONS:
        doc.add_paragraph(name)
        doc.add_paragraph(f"Entry text for {name}")
    docx_path = tmp_path / "many_sections.docx"
    doc.save(docx_path)
    return docx_path


def _build_many_sections_hierarchy(tmp_path: Path, document_uid: str) -> Path:
    hierarchy_with_indices = []
    section_boundaries = []
    for i, name in enumerate(_MANY_SECTIONS):
        header_idx = 1 + 2 * i
        hierarchy_with_indices.append(
            {"text": name, "level": "H1", "element_idx": header_idx, "children": []}
        )
        section_boundaries.append({
            "hierarchy": [name],
            "element_idx_start": header_idx,
            "element_idx_end": header_idx + 1,
            "has_children": False,
        })
    return _write_hierarchy(
        tmp_path, "many_sections_h.json", document_uid, hierarchy_with_indices, section_boundaries
    )


_MANY_SECTION_KEYS = ["Personal Data", *_MANY_SECTIONS]


def _section_key_from_prompt(prompt: str, keys: list[str]) -> str:
    """Same routing rule as _route_call_llm: the EXACT `CV Section Header`
    prompt line, never a raw substring search of the whole prompt."""
    header_line = next(line for line in prompt.splitlines() if "CV Section Header" in line)
    return next(k for k in keys if f"`{k}`" in header_line)


def _many_section_delimiters(key: str) -> list[dict]:
    if key == "Personal Data":
        return [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}]
    i = _MANY_SECTIONS.index(key)
    header_idx = 1 + 2 * i
    return [{
        "element_idx_start": header_idx + 1, "element_idx_end": header_idx + 1,
        "element_type": "paragraph", "confidence": 0.9,
    }]


def test_parallel_sections_write_the_same_artifact_as_the_serial_loop(tmp_path, monkeypatch):
    """Sections finish in reverse order under the pool; the artifact must not."""
    in_flight = {"now": 0, "peak": 0}
    lock = threading.Lock()
    # Distinct per-section cost: belt-and-braces on top of the full-artifact
    # equality below -- total_cost is a float sum, so an accumulation-order
    # mutant (e.g. completion order) COULD shift the last bit or two of the
    # sum, but in practice reversed(results) still passes this assertion
    # (float addition is associative enough here). The real guard against an
    # accumulation-order mutant is test_tied_start_indices_keep_section_
    # submission_order; this assertion only pins that the totals are
    # order-independent in value, not that ordering is enforced.
    costs = {key: round(0.1 * (i + 1), 4) for i, key in enumerate(_MANY_SECTION_KEYS)}

    def slow_early_sections(**kwargs):
        prompt = kwargs["messages"][1]["content"]
        key = _section_key_from_prompt(prompt, _MANY_SECTION_KEYS)
        idx = _MANY_SECTION_KEYS.index(key)
        with lock:
            in_flight["now"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
        # Later sections answer first: SECTION 07 sleeps least.
        time.sleep((len(_MANY_SECTION_KEYS) - idx) * 0.005)
        with lock:
            in_flight["now"] -= 1
        return _llm_result({"delimiters": _many_section_delimiters(key)}, cost=costs[key])

    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _build_many_sections_docx(tmp_path)
    hpath = _build_many_sections_hierarchy(tmp_path, "MANY1")
    monkeypatch.setattr(stage2, "call_llm", slow_early_sections)

    serial, _ = stage2.run_stage_2(str(docx_path), str(hpath), workers=1)
    assert in_flight["peak"] == 1  # workers=1 really is the serial loop

    parallel, _ = stage2.run_stage_2(str(docx_path), str(hpath), workers=4)
    assert in_flight["peak"] > 1  # and workers=4 really overlapped

    # No generated_at/datetime.now field exists in stage 2's output to strip
    # before comparing -- pin that so a future field addition is noticed here.
    src = inspect.getsource(stage2)
    assert "generated_at" not in src
    assert "datetime.now" not in src

    assert serial == parallel
    # Exact float equality: sum order (not just the final entries list) must
    # match the serial loop too.
    assert serial["total_cost"] == parallel["total_cost"]


def test_section_progress_lines_are_monotonic_and_unspliced(tmp_path, monkeypatch, capsys):
    def slow_early_sections(**kwargs):
        prompt = kwargs["messages"][1]["content"]
        key = _section_key_from_prompt(prompt, _MANY_SECTION_KEYS)
        idx = _MANY_SECTION_KEYS.index(key)
        time.sleep((len(_MANY_SECTION_KEYS) - idx) * 0.005)
        return _llm_result({"delimiters": _many_section_delimiters(key)})

    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _build_many_sections_docx(tmp_path)
    hpath = _build_many_sections_hierarchy(tmp_path, "MANY2")
    monkeypatch.setattr(stage2, "call_llm", slow_early_sections)

    stage2.run_stage_2(str(docx_path), str(hpath), workers=4)

    out = capsys.readouterr().out.splitlines()
    total = len(_MANY_SECTION_KEYS)
    marker = f"/{total}]"
    progress = [line for line in out if line.startswith("[") and marker in line]
    # orchestrator.py's PROGRESS_PATTERNS read "[N/M]"; N must never go backwards.
    assert [int(line[1:line.index("/")]) for line in progress] == list(range(1, total + 1))
    # Each section's block is one atomic print: Processing -> Elements -> summary -> blank.
    for i, line in enumerate(out):
        if line.startswith("[") and marker in line:
            assert out[i + 1].strip().startswith("Elements:"), out[i:i + 4]
            assert out[i + 2].strip().startswith(("✓ Extracted", "- No content")), out[i:i + 4]
            assert out[i + 3] == "", out[i:i + 4]


def test_section_progress_line_is_read_by_progress_patterns(capsys, progress_patterns):
    """mrj4001's point #5 on PR #918: stage 2's ``[N/M] Processing:`` claim
    was asserted by docstring only. Drive the real printer and read its line
    the way orchestrator.py does (first pattern that matches wins), so the
    bar gets (done, total) -- the completion count, not the submission index."""
    printer = stage2._section_progress_printer([["Education"], ["Awards"], ["Grants"]])
    printer(2, stage2._SectionResult([], {}, set(), ["  Elements: 0 to 1"]))  # index 2 finishes first
    line = capsys.readouterr().out.splitlines()[0]
    match = next(m for p in progress_patterns if (m := p.search(line)))
    assert (int(match.group(1)), int(match.group(2))) == (1, 3)
    assert line.endswith("Processing: Grants")


def test_sections_run_inside_the_callers_run_id_context(tmp_path, monkeypatch):
    from unified_pipeline.core import prompt_logger

    seen = set()

    def record(**kwargs):
        seen.add(prompt_logger._current_run_id.get())
        prompt = kwargs["messages"][1]["content"]
        key = _section_key_from_prompt(prompt, _MANY_SECTION_KEYS)
        return _llm_result({"delimiters": _many_section_delimiters(key)})

    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _build_many_sections_docx(tmp_path)
    hpath = _build_many_sections_hierarchy(tmp_path, "MANY3")
    monkeypatch.setattr(stage2, "call_llm", record)

    token = prompt_logger.set_current_run_id("run-stage2")
    try:
        stage2.run_stage_2(str(docx_path), str(hpath), workers=4)
    finally:
        prompt_logger.reset_current_run_id(token)

    assert seen == {"run-stage2"}


class _FakeRoutedStdout:
    """Minimal stand-in for orchestrator.py's ``_RoutedStdout`` -- a dict
    keyed by ``threading.get_ident()``. A registered thread's write lands in
    its own capture; any other thread's write lands in ``leak`` instead. The
    real ``_RoutedStdout`` would not actually lose an unregistered thread's
    write (since #883 it falls back to the ``_capture_var`` ContextVar that
    ``map_in_order`` copies onto every pool thread) -- this fake omits that
    fallback on purpose, to isolate the property this test actually checks:
    output must come from the calling thread's ``on_result`` callback, not
    from a print inside ``_extract_section`` itself.
    """

    def __init__(self, leak):
        self._leak = leak
        self._captures = {}

    def register(self, ident, capture):
        self._captures[ident] = capture

    def write(self, text):
        return self._captures.get(threading.get_ident(), self._leak).write(text)

    def flush(self):
        pass


def test_section_progress_prints_only_from_the_calling_thread(tmp_path, monkeypatch):
    """LEAD defect shape: a print from inside _extract_section would run on
    map_in_order's pool thread instead of the calling thread's on_result
    callback. That would not literally lose the output -- since #883 the
    real _RoutedStdout falls back to a ContextVar map_in_order copies onto
    each pool thread -- but it would break two other guarantees: the
    "[N/M]" number is assigned by completion order on the calling thread
    (on_result), and each section's block (Processing/Elements/summary/
    blank) must go out as one atomic print so concurrent sections' blocks
    cannot splice together. Install a fake routed stdout that only
    registers the main (calling) thread and run a real thread pool
    (workers=4): every "[N/M]" line must land in the registered capture,
    and none may leak.
    """
    def slow_early_sections(**kwargs):
        prompt = kwargs["messages"][1]["content"]
        key = _section_key_from_prompt(prompt, _MANY_SECTION_KEYS)
        idx = _MANY_SECTION_KEYS.index(key)
        time.sleep((len(_MANY_SECTION_KEYS) - idx) * 0.005)
        return _llm_result({"delimiters": _many_section_delimiters(key)})

    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _build_many_sections_docx(tmp_path)
    hpath = _build_many_sections_hierarchy(tmp_path, "MANY4")
    monkeypatch.setattr(stage2, "call_llm", slow_early_sections)

    registered = io.StringIO()
    leak = io.StringIO()
    fake_stdout = _FakeRoutedStdout(leak)
    fake_stdout.register(threading.get_ident(), registered)

    real_stdout = sys.stdout
    monkeypatch.setattr(sys, "stdout", fake_stdout)
    try:
        stage2.run_stage_2(str(docx_path), str(hpath), workers=4)
    finally:
        monkeypatch.setattr(sys, "stdout", real_stdout)

    total = len(_MANY_SECTION_KEYS)
    marker = f"/{total}]"

    def progress_lines(text):
        return [line for line in text.splitlines() if line.startswith("[") and marker in line]

    registered_progress = progress_lines(registered.getvalue())
    leak_progress = progress_lines(leak.getvalue())
    assert [int(line[1:line.index("/")]) for line in registered_progress] == list(range(1, total + 1))
    assert leak_progress == []
    # Not just the "[N/M]" shape: nothing at all -- a mutant that prints the
    # section body (not just the progress line) from the pool thread must
    # fail this test too, not just the narrower progress-line check above.
    assert leak.getvalue() == ""


def test_workers_one_never_overlaps_and_workers_four_does(tmp_path, monkeypatch):
    in_flight = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def track(**kwargs):
        prompt = kwargs["messages"][1]["content"]
        key = _section_key_from_prompt(prompt, _MANY_SECTION_KEYS)
        with lock:
            in_flight["now"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
        time.sleep(0.01)
        with lock:
            in_flight["now"] -= 1
        return _llm_result({"delimiters": _many_section_delimiters(key)})

    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _build_many_sections_docx(tmp_path)
    hpath = _build_many_sections_hierarchy(tmp_path, "MANY5")
    monkeypatch.setattr(stage2, "call_llm", track)

    stage2.run_stage_2(str(docx_path), str(hpath), workers=1)
    assert in_flight["peak"] == 1

    in_flight["peak"] = 0
    stage2.run_stage_2(str(docx_path), str(hpath), workers=4)
    assert in_flight["peak"] >= 2


def test_cancel_raised_in_one_section_starts_no_further_llm_call(tmp_path, monkeypatch):
    workers, cancel_after = 4, 3
    checks = 0
    cancelled = threading.Event()
    started_after_cancel = 0
    lock = threading.Lock()

    class _Cancelled(Exception):
        pass

    def cancel_check():
        nonlocal checks
        with lock:
            checks += 1
            if checks > cancel_after:
                cancelled.set()
                raise _Cancelled("stop")

    def llm(**kwargs):
        nonlocal started_after_cancel
        # cancel_check gates every task before its LLM call, so once it has
        # raised no further section reaches call_llm. In-flight ones finish.
        if cancelled.is_set():
            with lock:
                started_after_cancel += 1
        time.sleep(0.01)
        prompt = kwargs["messages"][1]["content"]
        key = _section_key_from_prompt(prompt, _MANY_SECTION_KEYS)
        return _llm_result({"delimiters": _many_section_delimiters(key)})

    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _build_many_sections_docx(tmp_path)
    hpath = _build_many_sections_hierarchy(tmp_path, "MANY6")
    monkeypatch.setattr(stage2, "call_llm", llm)

    with pytest.raises(_Cancelled):
        stage2.run_stage_2(str(docx_path), str(hpath), cancel_check=cancel_check, workers=workers)

    assert started_after_cancel == 0


def test_detect_entries_for_section_raising_propagates_and_writes_no_output(tmp_path, monkeypatch):
    """#915 review item 5: detect_entries_for_section normally swallows an
    LLM/JSON/network error per batch (logged, next batch continues), but a
    bug outside that guard would raise out of it. Pin what run_stage_2 does
    then: the exception propagates (map_in_order's own contract -- first
    raise cancels the queue and re-raises) and, since that happens before
    the json.dump that writes stage 2's output, no artifact exists."""
    target_section = "SECTION 03"

    def flaky_detect(hierarchy_path, *args, **kwargs):
        if hierarchy_path == [target_section]:
            raise RuntimeError("synthetic detect_entries_for_section failure")
        return [], {"cost": 0, "tokens": 0}

    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _build_many_sections_docx(tmp_path)
    hpath = _build_many_sections_hierarchy(tmp_path, "MANY7")
    monkeypatch.setattr(stage2, "detect_entries_for_section", flaky_detect)

    with pytest.raises(RuntimeError, match="synthetic detect_entries_for_section failure"):
        stage2.run_stage_2(str(docx_path), str(hpath), workers=4)

    om = _RealOutputManager(str(docx_path), base_output_dir=tmp_path)
    assert not om.get_stage2_path().exists()


def test_stage2_workers_config_knob_is_read_from_env(monkeypatch):
    # STAGE2_SECTION_WORKERS itself is bound once, at import time, so it
    # can't observe an env var set by a test -- this pins the reader it's
    # built from instead: workers_from_config("CVICHE_STAGE2_SECTION_WORKERS").
    monkeypatch.setenv("CVICHE_STAGE2_SECTION_WORKERS", "7")
    assert stage2.workers_from_config("CVICHE_STAGE2_SECTION_WORKERS") == 7


def test_run_stage_2_defaults_to_the_config_knob():
    # Pins the default itself, not just the reader: a hardcoded literal
    # default (e.g. `workers: int = 1`) would pass every other test here
    # (they all pass workers= explicitly) while silently dropping the
    # CVICHE_STAGE2_SECTION_WORKERS knob in production.
    default = inspect.signature(stage2.run_stage_2).parameters["workers"].default
    assert default is stage2.STAGE2_SECTION_WORKERS
    assert default == stage2.workers_from_config("CVICHE_STAGE2_SECTION_WORKERS")


def test_assigned_indices_union_matches_the_serial_loop(tmp_path, monkeypatch):
    # Table row fixture (parent-table int path): a claimed "N.M" string
    # sub-index plus its recovered sibling, so section_assigned's string +
    # parent-int bookkeeping is exercised, not just plain integer ranges.
    _redirect_output_manager(monkeypatch, tmp_path)

    doc = Document()
    doc.add_paragraph("Jane Doe")
    doc.add_paragraph("AWARDS")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "2020"
    table.cell(0, 1).text = "Best Paper"
    table.cell(1, 0).text = "2021"
    table.cell(1, 1).text = "Rising Star"
    doc.add_paragraph("Committee reviewer, NIH study section, 2022")
    docx_path = tmp_path / "tbl_union.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "tbl_union_h.json", "TBLUNION",
        hierarchy_with_indices=[{"text": "Awards", "level": "H1", "element_idx": 1, "children": []}],
        section_boundaries=[{"hierarchy": ["Awards"], "element_idx_start": 1, "element_idx_end": 3, "has_children": False}],
    )
    _route_call_llm(monkeypatch, {
        "Personal Data": [{"element_idx_start": 0, "element_idx_end": 0, "element_type": "paragraph", "confidence": 0.9}],
        "Awards": [
            {"element_idx_start": "2.1", "element_idx_end": "2.1", "element_type": "table_row", "confidence": 0.8},
            {"element_idx_start": 3, "element_idx_end": 3, "element_type": "paragraph", "confidence": 0.9},
        ],
    })

    serial, _ = stage2.run_stage_2(str(docx_path), str(hpath), workers=1)
    parallel, _ = stage2.run_stage_2(str(docx_path), str(hpath), workers=4)

    assert serial["coverage"] == parallel["coverage"]
    assert serial["coverage"]["unaccounted_indices"] == []
    assert serial["coverage"]["coverage_percentage"] == pytest.approx(100.0)


def test_string_row_index_never_lands_in_assigned_only_its_parent_int_does(monkeypatch):
    """#915 review item 1: ``section_assigned.add(str(start_idx_entry))``
    was inert -- ``section_assigned`` is later diffed against
    ``section_range = set(range(...))``, which holds only ints, and
    ``_bound_coverage_indices`` (#856) filters ``isinstance(idx, int)`` by
    construction too, so the string form is never read by any consumer.
    Pin the INVARIANT the string-add was removed for rather than the
    deleted line itself: a section whose sole entry carries a "N.M"
    table-row string index still ends up with an int-only ``assigned`` set
    (never the "1.0" string) and the parent table index alone still keeps
    that element out of ``unassigned_in_section`` / the break entries.
    """
    doc_elements = [
        _para(0, "AWARDS"),
        {"unified_idx": 1, "type": "table_content", "data": [["2020", "Best Paper"]]},
    ]
    element_index_map = _idx_map(doc_elements)
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": [
        {"element_idx_start": "1.0", "element_idx_end": "1.0", "element_type": "table_row", "confidence": 0.8},
    ]}))

    context = stage2._DocumentContext(
        doc_elements=doc_elements,
        header_indices={0},
        element_index_map=element_index_map,
        header_info={0: ["Awards"]},
        doc=Document(),
    )
    result = stage2._extract_section(
        context, ["Awards"], 0, 1,
        document_uid="TEST",
        cancel_check=None,
    )

    assert result.assigned == {0, 1}  # header idx 0 + parent table idx 1, ints only
    assert "1.0" not in result.assigned
    break_starts = {e["element_idx_start"] for e in result.entries if e["element_type"] == "break"}
    assert 1 not in break_starts  # the parent int alone kept it out of break_entries


def test_a_grant_span_across_two_tables_is_one_entry_and_leaves_no_break(monkeypatch):
    """#1873 (YDSVDB): one WCM grant is a table, a "Your role" line and a
    table. The model's span "1.0" to "3.1" is one entry: no row is recovered
    on its own, and the line between the tables is not left as a break."""
    doc_elements = [
        _para(0, "RESEARCH"),
        {"unified_idx": 1, "type": "table_content",
         "data": [["Award Source:", "Synthetic Brennic Foundation"], ["Project title:", "Moorland lattice survey"]]},
        _para(2, "Your role*\tCo-PI"),
        {"unified_idx": 3, "type": "table_content",
         "data": [["Your percent (%) effort:", "2%"], ["The major goals of this project are:", "Map the lattices"]]},
    ]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": [
        {"element_idx_start": "1.0", "element_idx_end": "3.1", "element_type": "table_row", "confidence": 0.95},
    ]}))
    context = stage2._DocumentContext(
        doc_elements=doc_elements, header_indices={0}, element_index_map=_idx_map(doc_elements),
        header_info={0: ["Research"]}, doc=Document(),
    )
    result = stage2._extract_section(context, ["Research"], 0, 3, document_uid="TEST", cancel_check=None)

    content = [e for e in result.entries if e["element_type"] not in ("header", "break")]
    assert [(e["element_idx_start"], e["element_idx_end"]) for e in content] == [("1.0", "3.1")]
    assert "Co-PI" in content[0]["text"] and "Map the lattices" in content[0]["text"]
    assert not [e for e in result.entries if e["element_type"] == "break"]
    assert result.assigned == {0, 1, 2, 3}


def test_extract_section_signature_bundles_the_five_constants_into_one_context_param():
    """#915 review item 6: doc_elements, header_indices, element_index_map,
    header_info, doc are constant across every call in a run_stage_2
    invocation; pin the bundled signature shape (context first and
    positional so map_in_order's per-call (hierarchy_path, start_idx,
    end_idx) tuple still binds correctly via partial) rather than just
    trusting the corpus A/B to catch a drift back to five loose params."""
    params = list(inspect.signature(stage2._extract_section).parameters.values())
    names = [p.name for p in params]
    assert names == ["context", "hierarchy_path", "start_idx", "end_idx", "document_uid", "cancel_check"]
    by_name = {p.name: p for p in params}
    assert by_name["context"].kind == inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert by_name["hierarchy_path"].kind == inspect.Parameter.POSITIONAL_OR_KEYWORD
    for kw_only in ("document_uid", "cancel_check"):
        assert by_name[kw_only].kind == inspect.Parameter.KEYWORD_ONLY
    assert stage2._DocumentContext._fields == (
        "doc_elements", "header_indices", "element_index_map", "header_info", "doc", "unlocated_headings",
    )


def test_tied_start_indices_keep_section_submission_order(tmp_path, monkeypatch):
    """A stage-1b leaf section can legitimately enclose another leaf
    section's range (corpus A/B, 21/107 real CVs: a wide catch-all leaf
    alongside a narrower nested leaf sharing an element index). Both
    sections then independently call the LLM over the shared index and can
    each independently claim it as a same-type content entry -- the text
    comes from the shared element_index_map, so it is identical either way
    -- and filter_extraction_noise's (element_type, text, idx) dedup then
    keeps only the FIRST of the two survivors in `all_entries`. Because the
    later `all_entries.sort(key=sort_key)` is stable, "first" means
    accumulation order, not LLM-completion order -- this pins that
    accumulation stays SUBMISSION order (the earlier `reversed(results)`
    mutant flips which section's hierarchy the tied entry carries) even
    when the later-submitted section's call finishes first.
    """
    doc = Document()
    for text in ["Jane Researcher", "CURRENT POSITION", "Professor of Chemistry"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "tie.docx"
    doc.save(docx_path)

    hpath = _write_hierarchy(
        tmp_path, "tie_h.json", "TIE1",
        hierarchy_with_indices=[{"text": "Current Position", "level": "H1", "element_idx": 1, "children": []}],
        section_boundaries=[
            # Wide leaf enclosing the narrower leaf below -- element 2 is in
            # BOTH ranges. Order here fixes submission order: Personal Data
            # is section index 0, Current Position is section index 1.
            {"hierarchy": ["Personal Data"], "element_idx_start": 0, "element_idx_end": 2, "has_children": False},
            {"hierarchy": ["Current Position"], "element_idx_start": 1, "element_idx_end": 2, "has_children": False},
        ],
    )

    submission_order = {"Personal Data": 0, "Current Position": 1}

    def slow_first_submitted_finishes_last(**kwargs):
        prompt = kwargs["messages"][1]["content"]
        key = _section_key_from_prompt(prompt, list(submission_order))
        # Personal Data (submitted first) sleeps longest, so under
        # workers=4 Current Position (submitted second) completes first --
        # completion order is the exact reverse of submission order.
        time.sleep((len(submission_order) - submission_order[key]) * 0.02)
        return _llm_result({"delimiters": [
            {"element_idx_start": 2, "element_idx_end": 2, "element_type": "paragraph", "confidence": 0.9},
        ]})

    _redirect_output_manager(monkeypatch, tmp_path)
    monkeypatch.setattr(stage2, "call_llm", slow_first_submitted_finishes_last)

    serial, _ = stage2.run_stage_2(str(docx_path), str(hpath), workers=1)
    parallel, _ = stage2.run_stage_2(str(docx_path), str(hpath), workers=4)

    assert serial == parallel

    tied = [e for e in parallel["entries"] if e["element_idx_start"] == 2]
    assert len(tied) == 1  # filter_extraction_noise collapsed the duplicate claim
    assert tied[0]["hierarchy"] == ["Personal Data"]  # first-SUBMITTED section wins


def test_batch_progress_goes_to_the_logger_not_stdout(monkeypatch, caplog, capsys):
    # 120 elements / BATCH_SIZE=50 -> 3 batches, so "Processing batch" fires.
    elements = [_para(i, f"Line {i}") for i in range(120)]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": []}))

    with caplog.at_level(logging.INFO, logger=stage2.logger.name):
        stage2.detect_entries_for_section(
            ["Big Section"], elements, 0, 120,
            document_uid="BATCHLOG", header_indices=set(), element_index_map=_idx_map(elements),
        )

    # No "/N": with the #1226 carry the batch count is not known up front.
    messages = [r.message for r in caplog.records]
    assert any("Processing batch 1 (elements 1-50 of 120)" in m for m in messages)
    assert any("Processing batch 2 (elements 51-100 of 120)" in m for m in messages)
    assert any("Processing batch 3 (elements 101-120 of 120)" in m for m in messages)

    out = capsys.readouterr().out
    assert "Processing batch" not in out


def test_batches_reach_call_llm_cut_at_a_record_edge_not_at_element_50(monkeypatch, caplog):
    # #1226 wire test: stacked grants (5 field lines, then a blank) over 80
    # elements put blanks at 41 and 47 and grant lines at 48-52. A fixed
    # 50-element cut sent 48-49 as a headless tail in batch 1 and 50-52 in
    # batch 2; the record-aligned cut ends batch 1 on the blank at 47.
    elements = [{"unified_idx": i, "type": "empty"} if i % 6 == 5 else _para(i, f"Field line {i}")
                for i in range(80)]
    prompts = []

    def capture(**kw):
        prompts.append(kw["messages"][-1]["content"])
        return _llm_result({"delimiters": []})

    monkeypatch.setattr(stage2, "call_llm", capture)
    with caplog.at_level(logging.INFO, logger=stage2.logger.name):
        stage2.detect_entries_for_section(["Grants"], elements, 0, 79, element_index_map=_idx_map(elements))

    assert len(prompts) == 2
    assert "[47] (BLANK LINE)" in prompts[0] and "[48] Field line 48" not in prompts[0]
    assert "[48] Field line 48" in prompts[1] and "[49] Field line 49" in prompts[1]
    messages = [r.message for r in caplog.records]
    assert any("Processing batch 2 (elements 49-80 of 80)" in m for m in messages)


# =============================================================== detail-line fold (#986)

def _detail_fold_docx(tmp_path):
    doc = Document()
    for text in ["MENTORING", "2016 Ana Cruz, Graduate Student", "Project: Study of tides",
                 "2015 Lee Park, Undergraduate", "Project: Study of kelp", "",
                 "ADVISING", "2014 Kim Ortiz, Fellow", "Role: Primary advisor"]:
        doc.add_paragraph(text)
    path = tmp_path / "fold.docx"
    doc.save(path)
    hpath = _write_hierarchy(
        tmp_path, "fold_h.json", "FOLDUID",
        hierarchy_with_indices=[
            {"text": "Mentoring", "level": "H1", "element_idx": 0, "children": []},
            {"text": "Advising", "level": "H1", "element_idx": 6, "children": []},
        ],
        section_boundaries=[
            {"hierarchy": ["Mentoring"], "element_idx_start": 0, "element_idx_end": 5, "has_children": False},
            {"hierarchy": ["Advising"], "element_idx_start": 6, "element_idx_end": 8, "has_children": False},
        ],
    )
    return path, hpath


def test_run_stage_2_folds_detail_lines_whether_detector_missed_or_split_them(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)
    path, hpath = _detail_fold_docx(tmp_path)
    # Mentoring: the detector returns nothing. 1 is long enough to come back
    # gap-filled, with its Project line under it; 3 is too short, so it stays a
    # break and the fold joins its Project line to it. Advising: the detector
    # splits the Role line off as its own entry, and the fold puts it back.
    _route_call_llm(monkeypatch, {
        "Advising": [
            {"element_idx_start": 7, "element_idx_end": 7, "element_type": "paragraph", "confidence": 0.9},
            {"element_idx_start": 8, "element_idx_end": 8, "element_type": "paragraph", "confidence": 0.9},
        ],
    })

    output_data, _ = stage2.run_stage_2(str(path), str(hpath))

    rows = [(e["element_idx_start"], e["element_idx_end"], e["element_type"], e["text"])
            for e in output_data["entries"] if e["element_type"] != "header"]
    assert rows == [
        (1, 2, "paragraph", "2016 Ana Cruz, Graduate Student\tProject: Study of tides"),
        (3, 4, "break", "2015 Lee Park, Undergraduate\tProject: Study of kelp"),
        (5, 5, "break", ""),
        (7, 8, "paragraph", "2014 Kim Ortiz, Fellow\tRole: Primary advisor"),
    ]
    assert output_data["coverage"]["coverage_percentage"] == 100.0
    assert output_data["coverage"]["unaccounted_indices"] == []
    assert output_data["coverage"]["content_entries"] == 2  # folded breaks are 3b-visible breaks


def test_run_stage_2_fold_gives_the_same_artifact_serial_and_parallel(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)
    path, hpath = _detail_fold_docx(tmp_path)
    _route_call_llm(monkeypatch, {})
    serial, _ = stage2.run_stage_2(str(path), str(hpath), workers=1)
    parallel, _ = stage2.run_stage_2(str(path), str(hpath), workers=4)
    assert serial["entries"] == parallel["entries"]


def _header_row_table(idx=50):
    return {
        "unified_idx": idx, "type": "table", "table_index": 6, "header_row": True,
        "data": [
            [{"text": "Title"}, {"text": "Institution/Location"}],
            [{"text": "Example Role"}, {"text": "Example Org"}],
        ],
        "rows": 2, "cols": 2,
    }


def test_flagged_header_row_is_never_an_entry_and_never_sent_to_the_llm(monkeypatch):
    # #424: row 0 is skipped at the source. Row indices are unchanged, the
    # header is neither offered to the model nor recovered as an unclaimed row.
    elements = [_header_row_table()]
    seen = []
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: seen.append(kw["messages"]) or _llm_result({"delimiters": []}))
    entries, _ = stage2.detect_entries_for_section(["Service"], elements, 50, 50, element_index_map=_idx_map(elements))
    assert [e["element_idx_start"] for e in entries] == ["50.1"]
    assert entries[0]["text"] == "Example Role | Example Org"
    assert "Institution/Location" not in json.dumps(seen)


def test_unflagged_table_row_zero_still_becomes_an_entry(monkeypatch):
    elements = [_header_row_table()]
    del elements[0]["header_row"]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": []}))
    entries, _ = stage2.detect_entries_for_section(["Service"], elements, 50, 50, element_index_map=_idx_map(elements))
    assert [e["element_idx_start"] for e in entries] == ["50.0", "50.1"]


def test_flagged_header_row_stays_out_of_a_whole_table_span_and_the_parent_still_collapses(monkeypatch):
    # The header line is over the #418 coverage floor (12 chars). Were it in
    # the whole-table span's text, no sibling row could cover it and the parent
    # would survive beside its own rows (a double render).
    elements = [_header_row_table()]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": [
        {"element_idx_start": 50, "element_idx_end": 50, "element_type": "table", "confidence": 0.9},
        {"element_idx_start": "50.1", "element_idx_end": "50.1", "element_type": "table_row", "confidence": 0.9},
    ]}))
    entries, _ = stage2.detect_entries_for_section(["Service"], elements, 50, 50, element_index_map=_idx_map(elements))
    assert [e["element_idx_start"] for e in entries] == ["50.1"]
    assert stage2.get_element_text(elements[0]) == "Example Role\tExample Org"


def test_llm_outage_fails_the_section_while_other_errors_skip_the_batch(monkeypatch):
    # #810: an outage past the budget must propagate out of the batch loop;
    # any other call_llm error still skips just that batch.
    from unified_pipeline.llm.retry import LLMOutageError

    elements = [_para(1, "Invented entry text")]

    def outage(**kw):
        raise LLMOutageError("provider down", seconds_waited=1800.0)

    monkeypatch.setattr(stage2, "call_llm", outage)
    with pytest.raises(LLMOutageError):
        stage2.detect_entries_for_section(["S"], elements, 1, 1, element_index_map=_idx_map(elements))

    def blip(**kw):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(stage2, "call_llm", blip)
    entries, _ = stage2.detect_entries_for_section(["S"], elements, 1, 1, element_index_map=_idx_map(elements))
    assert entries == []


# =============================================================== batch-edge carry (#1226)

_PROMPT_INDEX_RE = re.compile(r"^\[([^\]]+)\] ", re.MULTILINE)


def _prompt_indices(prompt: str) -> list[str]:
    """The element indices a batch prompt lists, in order."""
    return _PROMPT_INDEX_RE.findall(prompt)


def _phase_model(record_len: int, prompts: list, fail_from_call: int | None = None,
                 error: type[Exception] = RuntimeError):
    """A stub that answers like the model on a cut record: it takes the batch's
    first line as a record head and groups every ``record_len`` lines from
    there, blank lines included, so its phase is set by where the batch opens.
    Entries span the first to the last non-blank line of each group."""

    def fake(**kw):
        prompt = kw["messages"][-1]["content"]
        prompts.append(prompt)
        if fail_from_call is not None and len(prompts) >= fail_from_call:
            raise error("simulated batch failure")
        lines = prompt.split("**Raw Data (Paragraphs):**\n", 1)[1].split("\n\n-----", 1)[0].splitlines()
        groups = [lines[i:i + record_len] for i in range(0, len(lines), record_len)]
        delimiters = []
        for group in groups:
            filled = [int(_PROMPT_INDEX_RE.match(line).group(1)) for line in group
                      if not line.endswith("(BLANK LINE)")]
            if filled:
                delimiters.append({"element_idx_start": filled[0], "element_idx_end": filled[-1],
                                   "element_type": "paragraph", "confidence": 0.9})
        return _llm_result({"delimiters": delimiters})

    return fake


def _spans(entries):
    return [(e["element_idx_start"], e["element_idx_end"]) for e in entries]


def _seven_line_records(n_records):
    """Role / name / program / university / date / title / note, no blanks, no
    labels: nothing tells the cut where a record ends."""
    return [_para(i, f"Field {i % 7} of record {i // 7}") for i in range(7 * n_records)]


def test_carry_keeps_seven_line_records_whole_across_hard_cuts(monkeypatch):
    # 126 elements: hard cuts at 50 and 100 land 1 and 2 lines into a record.
    elements = _seven_line_records(18)
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _phase_model(7, prompts))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Mentoring"], elements, 0, 125, element_index_map=_idx_map(elements))

    assert _spans(entries) == [(7 * k, 7 * k + 6) for k in range(18)]
    # Each later batch opens on the record the batch before it cut.
    assert [_prompt_indices(p)[0] for p in prompts] == ["0", "49", "98"]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=2, carried=2)
    assert cost_info["cost"] == pytest.approx(0.003)


def test_without_carry_the_same_records_shift_one_line_off(monkeypatch):
    # Positive control for the test above: with the carry off, the batch that
    # opens mid-record groups out of phase -- so the test above can fail.
    monkeypatch.setattr(stage2, "STAGE2_CARRY_MAX", 0)
    elements = _seven_line_records(18)
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _phase_model(7, prompts))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Mentoring"], elements, 0, 125, element_index_map=_idx_map(elements))

    assert [_prompt_indices(p)[0] for p in prompts] == ["0", "50", "100"]
    assert (49, 49) in _spans(entries) and (50, 56) in _spans(entries)
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=2, skipped_over_max=2)


_URL_PREFIX = "https://pubmed.ncbi.nlm.nih.gov/"


def _citation_then_url_records(n_records):
    """One single-line record, then ``n_records`` publications laid out as a
    citation paragraph followed by its own URL paragraph (#2233). Citations sit
    on odd indices, so the hard cut at 50 lands between citation 49 and its
    URL at 50. No blank lines or labels: nothing moves the cut."""
    elements = [_para(0, "Invented list preamble line")]
    for k in range(n_records):
        elements += [_para(1 + 2 * k, f"Author{k} A, Coauthor B. Invented study {k}. J Example Med. 2020;{k}:1-9."),
                     _para(2 + 2 * k, f"{_URL_PREFIX}{99000000 + k}/")]
    return elements


def _citation_url_model(prompts: list):
    """A stub that answers like the model did on TMQETQ: each non-URL line
    heads a record and takes the URL line after it. A batch that opens on a URL
    line is read out of phase instead -- every two lines from there, so each
    URL is grouped with the citation after it."""

    def fake(**kw):
        prompt = kw["messages"][-1]["content"]
        prompts.append(prompt)
        lines = prompt.split("**Raw Data (Paragraphs):**\n", 1)[1].split("\n\n-----", 1)[0].splitlines()
        indexed = [(int(m.group(1)), line[m.end():]) for line in lines if (m := _PROMPT_INDEX_RE.match(line))]
        if indexed[0][1].startswith(_URL_PREFIX):
            groups = [indexed[i:i + 2] for i in range(0, len(indexed), 2)]
        else:
            groups = []
            for idx, text in indexed:
                if text.startswith(_URL_PREFIX) and groups:
                    groups[-1].append((idx, text))
                else:
                    groups.append([(idx, text)])
        delimiters = [{"element_idx_start": g[0][0], "element_idx_end": g[-1][0],
                       "element_type": "paragraph", "confidence": 0.9} for g in groups]
        return _llm_result({"delimiters": delimiters})

    return fake


def _url_led_spans(entries, elements):
    url_idx = {e["unified_idx"] for e in elements if e["text"].startswith(_URL_PREFIX)}
    return [span for span in _spans(entries) if span[0] in url_idx]


def test_carry_keeps_each_url_with_its_own_citation_across_the_cut(monkeypatch):
    # TMQETQ (#2233): the cut fell between a citation and its URL, and every
    # later entry opened on the previous paper's URL.
    elements = _citation_then_url_records(35)  # 71 elements, one cut
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _citation_url_model(prompts))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Peer-reviewed Research Articles"], elements, 0, 70, element_index_map=_idx_map(elements))

    assert _url_led_spans(entries, elements) == []
    assert _spans(entries) == [(0, 0)] + [(1 + 2 * k, 2 + 2 * k) for k in range(35)]
    # The second batch opens on the cut citation, its URL in view.
    assert [_prompt_indices(p)[0] for p in prompts] == ["0", "49"]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, carried=1)


def test_without_carry_entries_open_on_the_previous_paper_s_url(monkeypatch):
    # Positive control for the test above: with the carry off, batch 2 opens on
    # URL 50 and pairs each URL with the next citation -- so the test above can fail.
    monkeypatch.setattr(stage2, "STAGE2_CARRY_MAX", 0)
    elements = _citation_then_url_records(35)
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _citation_url_model(prompts))
    entries, _ = stage2.detect_entries_for_section(
        ["Peer-reviewed Research Articles"], elements, 0, 70, element_index_map=_idx_map(elements))

    assert [_prompt_indices(p)[0] for p in prompts] == ["0", "50"]
    assert (49, 49) in _spans(entries)
    assert (50, 51) in _url_led_spans(entries, elements)


def _date_blank_text_blank(n_records):
    """Date, blank, text, blank: a blank after every line, so the blank the
    record-aligned cut finds is as likely inside a record as between two."""
    elements = []
    for k in range(n_records):
        base = 4 * k
        elements += [_para(base, f"200{k % 10}"), {"unified_idx": base + 1, "type": "empty"},
                     _para(base + 2, f"Committee text {k}"), {"unified_idx": base + 3, "type": "empty"}]
    return elements


def test_carry_leaves_no_bare_date_when_a_blank_follows_every_line(monkeypatch):
    elements = _date_blank_text_blank(30)  # 120 elements; batch 1 ends on the blank at 49
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _phase_model(4, prompts))
    entries, _ = stage2.detect_entries_for_section(
        ["Committees"], elements, 0, 119, element_index_map=_idx_map(elements))

    assert _spans(entries) == [(4 * k, 4 * k + 2) for k in range(30)]
    assert all(start != end for start, end in _spans(entries))  # no date stands alone


def _records_with_an_inner_blank(n_records):
    """Course, blank, level, date: the blank sits inside the record."""
    elements = []
    for k in range(n_records):
        base = 4 * k
        elements += [_para(base, f"Course {k}"), {"unified_idx": base + 1, "type": "empty"},
                     _para(base + 2, f"Level {k}"), _para(base + 3, f"20{k:02d}")]
    return elements


def test_carry_keeps_a_record_whole_when_the_blank_is_inside_it(monkeypatch):
    elements = _records_with_an_inner_blank(30)  # the cut takes the blank at 49, inside record 12
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _phase_model(4, prompts))
    entries, _ = stage2.detect_entries_for_section(
        ["Teaching"], elements, 0, 119, element_index_map=_idx_map(elements))

    assert _spans(entries) == [(4 * k, 4 * k + 3) for k in range(30)]
    assert _prompt_indices(prompts[1])[0] == "48"


def _rows_table(n_rows, unified_idx=474):
    return {"unified_idx": unified_idx, "type": "table_content", "table_index": 0,
            "data": [[f"Row {r} cell", f"Detail {r}"] for r in range(n_rows)]}


def test_carry_reopens_on_row_ten_not_row_one_and_replaces_recovered_rows(monkeypatch):
    # 38 paragraphs then a 20-row table: batch 1 ends on row 474.11. The model
    # opens a record at 474.10 (written as a bare JSON number) and leaves 474.11
    # unclaimed, so #420 recovers it -- inside the carried range.
    elements = [_para(i, f"Line {i}") for i in range(38)] + [_rows_table(20)]
    prompts = []
    paragraph_singles = ", ".join(
        f'{{"element_idx_start": {i}, "element_idx_end": {i}}}' for i in range(38))

    def fake(**kw):
        prompts.append(kw["messages"][-1]["content"])
        if len(prompts) == 1:
            rows = ", ".join(f'{{"element_idx_start": 474.{r}, "element_idx_end": 474.{r}}}' for r in range(10))
            return _raw_llm_result(f'[{paragraph_singles}, {rows}, '
                                   f'{{"element_idx_start": 474.10, "element_idx_end": 474.10}}]')
        rows = ", ".join(f'{{"element_idx_start": 474.{r}, "element_idx_end": 474.{r}}}' for r in range(12, 20))
        return _raw_llm_result(f'[{{"element_idx_start": 474.10, "element_idx_end": 474.11}}, {rows}]')

    monkeypatch.setattr(stage2, "call_llm", fake)
    entries, cost_info = stage2.detect_entries_for_section(
        ["Grants"], elements, 0, 474, element_index_map=_idx_map(elements))

    assert _prompt_indices(prompts[1])[:2] == ["474.10", "474.11"]
    row_entries = [e for e in entries if e["element_type"] == "table_row"]
    assert [e["element_idx_start"] for e in row_entries] == (
        [f"474.{r}" for r in range(10)] + ["474.10"] + [f"474.{r}" for r in range(12, 20)])
    ten = next(e for e in row_entries if e["element_idx_start"] == "474.10")
    assert ten["element_idx_end"] == "474.11"
    assert not any(e.get("recovered_row") for e in entries)  # batch 2 claimed 474.11
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, carried=1)


def test_a_failed_carried_batch_restores_the_tail_and_loses_nothing_the_old_path_kept(monkeypatch):
    elements = _seven_line_records(18)

    def run(carry_max):
        monkeypatch.setattr(stage2, "STAGE2_CARRY_MAX", carry_max)
        monkeypatch.setattr(stage2, "call_llm", _phase_model(7, [], fail_from_call=2))
        return stage2.detect_entries_for_section(
            ["Mentoring"], elements, 0, 125, element_index_map=_idx_map(elements))

    with_carry, carry_cost = run(stage2.BATCH_CUT_LOOKBACK)
    without_carry, _ = run(0)
    assert _spans(with_carry) == _spans(without_carry)  # batch 1's whole reply, tail included
    assert (49, 49) in _spans(with_carry)
    # Batch 2 failed, so batch 3 has no reply to carry from.
    assert carry_cost["batch_carry"] == stage2.BatchCarryCounts(
        edges=2, carried=1, skipped_no_entry=1, failed_batches=2, restored_after_failure=1)
    assert carry_cost["cost"] == pytest.approx(0.001)  # only batch 1's call returned


def test_a_failed_last_batch_restores_the_carried_tail(monkeypatch):
    elements = _seven_line_records(9)  # 63 elements: two batches, the second is the last
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _phase_model(7, prompts, fail_from_call=2))
    entries, _ = stage2.detect_entries_for_section(
        ["Mentoring"], elements, 0, 62, element_index_map=_idx_map(elements))
    assert _prompt_indices(prompts[1])[0] == "49"
    assert _spans(entries) == [(7 * k, 7 * k + 6) for k in range(7)] + [(49, 49)]


def test_an_outage_in_a_carried_batch_still_fails_the_section(monkeypatch):
    from unified_pipeline.llm.retry import LLMOutageError

    class _Outage(LLMOutageError):
        def __init__(self, message):
            super().__init__(message, seconds_waited=1800.0)

    elements = _seven_line_records(18)
    monkeypatch.setattr(stage2, "call_llm", _phase_model(7, [], fail_from_call=2, error=_Outage))
    with pytest.raises(LLMOutageError):
        stage2.detect_entries_for_section(
            ["Mentoring"], elements, 0, 125, element_index_map=_idx_map(elements))


def test_no_carry_when_one_entry_spans_the_batch_and_the_next_batch_opens_at_its_end(monkeypatch):
    elements = [_para(i, f"Line {i}") for i in range(80)]
    prompts = []

    def one_entry_per_batch(**kw):
        prompts.append(kw["messages"][-1]["content"])
        listed = _prompt_indices(prompts[-1])
        return _llm_result({"delimiters": [{"element_idx_start": int(listed[0]),
                                            "element_idx_end": int(listed[-1])}]})

    monkeypatch.setattr(stage2, "call_llm", one_entry_per_batch)
    entries, cost_info = stage2.detect_entries_for_section(
        ["Big"], elements, 0, 79, element_index_map=_idx_map(elements))
    assert [_prompt_indices(p)[0] for p in prompts] == ["0", "50"]
    assert _spans(entries) == [(0, 49), (50, 79)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, skipped_no_progress=1)


def test_no_carry_past_the_cap_and_the_next_batch_opens_at_the_cut(monkeypatch):
    elements = [_para(i, f"Line {i}") for i in range(80)]
    prompts = []

    def long_last_entry(**kw):
        prompts.append(kw["messages"][-1]["content"])
        listed = [int(i) for i in _prompt_indices(prompts[-1])]
        # The last entry starts 16 elements before the batch's end: over the cap.
        return _llm_result({"delimiters": [
            {"element_idx_start": listed[0], "element_idx_end": listed[-17]},
            {"element_idx_start": listed[-16], "element_idx_end": listed[-1]},
        ]})

    monkeypatch.setattr(stage2, "call_llm", long_last_entry)
    _, cost_info = stage2.detect_entries_for_section(
        ["Big"], elements, 0, 79, element_index_map=_idx_map(elements))
    assert [_prompt_indices(p)[0] for p in prompts] == ["0", "50"]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, skipped_over_max=1)


def test_a_single_batch_section_reports_no_batch_carry(monkeypatch):
    elements = [_para(i, f"Line {i}") for i in range(50)]  # exactly one full batch
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _phase_model(7, prompts))
    _, cost_info = stage2.detect_entries_for_section(
        ["Small"], elements, 0, 49, element_index_map=_idx_map(elements))
    assert len(prompts) == 1
    assert "batch_carry" not in cost_info


def test_batch_progress_line_stays_out_of_the_progress_bar(monkeypatch, caplog, progress_patterns):
    elements = _seven_line_records(18)
    monkeypatch.setattr(stage2, "call_llm", _phase_model(7, []))
    with caplog.at_level(logging.INFO, logger=stage2.logger.name):
        stage2.detect_entries_for_section(
            ["Mentoring"], elements, 0, 125, element_index_map=_idx_map(elements))
    lines = [r.message for r in caplog.records if "Processing batch" in r.message]
    assert lines == ["    Processing batch 1 (elements 1-50 of 126)",
                     "    Processing batch 2 (elements 50-99 of 126)",
                     "    Processing batch 3 (elements 99-126 of 126)"]
    assert not any(p.search(line) for p in progress_patterns for line in lines)


def test_run_stage_2_writes_the_batch_carry_counts_to_the_artifact(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)
    doc = Document()
    doc.add_paragraph("MENTORING")
    for i in range(63):
        doc.add_paragraph(f"Field {i % 7} of record {i // 7}")
    docx_path = tmp_path / "carry.docx"
    doc.save(docx_path)
    hpath = _write_hierarchy(
        tmp_path, "carry_h.json", "CARRYU",
        hierarchy_with_indices=[{"text": "Mentoring", "level": "H1", "element_idx": 0, "children": []}],
        section_boundaries=[{"hierarchy": ["Mentoring"], "element_idx_start": 0, "element_idx_end": 63,
                             "has_children": False}],
    )
    monkeypatch.setattr(stage2, "call_llm", _phase_model(7, []))
    output_data, output_path = stage2.run_stage_2(str(docx_path), str(hpath), workers=1)

    counts = {"edges": 1, "carried": 1, "skipped_no_entry": 0, "skipped_no_progress": 0, "skipped_over_max": 0,
              "failed_batches": 0, "restored_after_failure": 0, "restored_unclaimed": 0,
              "gap_filled_entries": 0, "gap_filled_attached": 0, "truncated_calls": 0, "truncated_single_lines": 0}
    assert output_data["batch_carry"] == counts
    assert output_data["batch_carry_sections"] == [
        {"hierarchy": ["Mentoring"], "element_idx_start": 0, **counts}]
    content = [(e["element_idx_start"], e["element_idx_end"]) for e in output_data["entries"]
               if e["element_type"] == "paragraph"]
    assert content == [(1 + 7 * k, 7 + 7 * k) for k in range(9)]
    assert json.loads(output_path.read_text())["batch_carry"] == output_data["batch_carry"]


def test_run_stage_2_gap_fills_unclaimed_records_but_leaves_an_unplaced_heading_to_promote(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)
    doc = Document()
    for text in ["EMPLOYMENT", "April 2005 - March 2013 Example Assistant Professor, Department of Examples", "",
                 "ABSTRACTS (selected, 2001 to 2009 for the example unit)",
                 "2008 Example abstract title presented at the yearly meeting"]:
        doc.add_paragraph(text)
    docx_path = tmp_path / "unclaimed.docx"
    doc.save(docx_path)
    hpath = _write_hierarchy(
        tmp_path, "unclaimed_h.json", "UNCLMD",
        hierarchy_with_indices=[{"text": "Employment", "level": "H1", "element_idx": 0, "children": []},
                                {"text": "ABSTRACTS", "level": "H1", "element_idx": None, "children": []}],
        section_boundaries=[{"hierarchy": ["Employment"], "element_idx_start": 0, "element_idx_end": 4,
                             "has_children": False}],
    )
    _route_call_llm(monkeypatch, {})  # the model claims nothing
    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath), workers=1)
    rows = [(e["element_idx_start"], e["element_type"], e.get("gap_filled", False), e["hierarchy"])
            for e in output_data["entries"] if e["element_type"] != "break"]
    assert rows == [(0, "header", False, ["Employment"]), (1, "paragraph", True, ["Employment"]),
                    (3, "header", False, ["ABSTRACTS"]), (4, "paragraph", True, ["ABSTRACTS"])]
    assert output_data["batch_carry"]["gap_filled_entries"] == 2
    assert output_data["batch_carry_sections"] == [
        {"hierarchy": ["Employment"], "element_idx_start": 0, **output_data["batch_carry"]}]


def test_the_carry_cap_is_the_cut_lookback_and_a_fifteen_element_carry_is_taken(monkeypatch):
    assert stage2.STAGE2_CARRY_MAX == stage2.BATCH_CUT_LOOKBACK == 15
    elements = [_para(i, f"Line {i}") for i in range(80)]
    prompts = []

    def last_entry_at_35(**kw):
        prompts.append(kw["messages"][-1]["content"])
        listed = [int(i) for i in _prompt_indices(prompts[-1])]
        if len(prompts) > 1:
            return _llm_result({"delimiters": [{"element_idx_start": listed[0], "element_idx_end": listed[-1]}]})
        return _llm_result({"delimiters": [{"element_idx_start": 0, "element_idx_end": 34},
                                           {"element_idx_start": 35, "element_idx_end": 49}]})

    monkeypatch.setattr(stage2, "call_llm", last_entry_at_35)
    entries, cost_info = stage2.detect_entries_for_section(
        ["Big"], elements, 0, 79, element_index_map=_idx_map(elements))
    assert [_prompt_indices(p)[0] for p in prompts] == ["0", "35"]
    assert _spans(entries) == [(0, 34), (35, 79)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, carried=1)


def _two_batch_rows_model(prompts, second_reply):
    """38 paragraphs then a 20-row table. Batch 1 claims every paragraph and
    rows 0-10 and leaves 474.11 for #420 to recover, so the carry re-opens at
    474.10 and holds back two entries. Batch 2 answers ``second_reply``."""
    singles = ", ".join(f'{{"element_idx_start": {i}, "element_idx_end": {i}}}' for i in range(38))
    rows = ", ".join(f'{{"element_idx_start": 474.{r}, "element_idx_end": 474.{r}}}' for r in range(11))

    def fake(**kw):
        prompts.append(kw["messages"][-1]["content"])
        if len(prompts) == 1:
            return _raw_llm_result(f"[{singles}, {rows}]")
        return second_reply()

    return fake


def _row_starts(entries):
    return [e["element_idx_start"] for e in entries if e["element_type"] == "table_row"]


def test_a_failed_carried_batch_restores_every_held_back_entry(monkeypatch):
    def fail():
        raise RuntimeError("simulated batch failure")

    prompts = []
    elements = [_para(i, f"Line {i}") for i in range(38)] + [_rows_table(20)]
    monkeypatch.setattr(stage2, "call_llm", _two_batch_rows_model(prompts, fail))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Grants"], elements, 0, 474, element_index_map=_idx_map(elements))
    assert _prompt_indices(prompts[1])[:2] == ["474.10", "474.11"]
    assert _row_starts(entries) == [f"474.{r}" for r in range(12)]  # 474.10 and the recovered 474.11
    assert next(e for e in entries if e["element_idx_start"] == "474.11").get("recovered_row")
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(
        edges=1, carried=1, failed_batches=1, restored_after_failure=2)


@pytest.mark.parametrize("reply", ['[]', '{"delimiters": []}', '"just a string"'])
def test_a_carried_reply_that_claims_nothing_keeps_the_tail_once(monkeypatch, reply):
    prompts = []
    elements = [_para(i, f"Line {i}") for i in range(38)] + [_rows_table(20)]
    monkeypatch.setattr(stage2, "call_llm", _two_batch_rows_model(prompts, lambda: _raw_llm_result(reply)))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Grants"], elements, 0, 474, element_index_map=_idx_map(elements))
    # Batch 1's two held-back entries stand; #420 recovers rows 12-19 in batch 2,
    # and never re-emits 474.10 or 474.11 a second time.
    assert _row_starts(entries) == [f"474.{r}" for r in range(20)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, carried=1, restored_unclaimed=2)
    assert cost_info["cost"] == pytest.approx(0.002)


def test_a_carried_reply_that_opens_past_the_carried_lines_keeps_the_tail(monkeypatch):
    elements = _seven_line_records(9)  # 63 elements: batch 2 re-opens at 49
    prompts = []

    def skips_the_carried_record(**kw):
        prompts.append(kw["messages"][-1]["content"])
        listed = [int(i) for i in _prompt_indices(prompts[-1])]
        if len(prompts) == 1:
            return _phase_model(7, [])(**kw)
        return _llm_result({"delimiters": [{"element_idx_start": 56, "element_idx_end": listed[-1]}]})

    monkeypatch.setattr(stage2, "call_llm", skips_the_carried_record)
    entries, cost_info = stage2.detect_entries_for_section(
        ["Mentoring"], elements, 0, 62, element_index_map=_idx_map(elements))
    assert _prompt_indices(prompts[1])[0] == "49"
    # The held-back head stands, and the six lines the reply skipped before its
    # first claim come back one by one: none runs on from the line above it.
    assert _spans(entries) == ([(7 * k, 7 * k + 6) for k in range(7)] + [(49, 49)]
                               + [(i, i) for i in range(50, 56)] + [(56, 62)])
    assert all(e.get("gap_filled") for e in entries if 50 <= e["element_idx_start"] <= 55)
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, carried=1, restored_unclaimed=1,
                                                               gap_filled_entries=6)


def _skipping_model(prompts, first_claim_by_call):
    """Claims one entry per batch, from ``first_claim_by_call[n]`` (or the
    batch's first line) to the batch's last line."""

    def fake(**kw):
        prompts.append(kw["messages"][-1]["content"])
        listed = [int(i) for i in _prompt_indices(prompts[-1])]
        first = first_claim_by_call.get(len(prompts), listed[0])
        return _llm_result({"delimiters": [{"element_idx_start": first, "element_idx_end": listed[-1]}]})

    return fake


def _record_line(i):
    """A line ``_gap_fill`` reads as a record: long, with a number."""
    return f"Visiting professor of medicine at hospital number {i}"


def test_every_reply_s_unclaimed_record_lines_are_filled_carried_or_not(monkeypatch):
    elements = [_para(i, _record_line(i)) for i in range(80)]
    prompts = []
    # Batch 1 skips lines 0-4 and spans to its end, so no carry: batch 2 opens
    # at 50, uncarried, and skips 50-54 too. Both gaps come back line by line.
    monkeypatch.setattr(stage2, "call_llm", _skipping_model(prompts, {1: 5, 2: 55}))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Big"], elements, 0, 80, element_index_map=_idx_map(elements))
    assert [_prompt_indices(p)[0] for p in prompts] == ["0", "50"]
    assert sorted(_spans(entries)) == sorted([(i, i) for i in range(5)] + [(5, 49)]
                                             + [(i, i) for i in range(50, 55)] + [(55, 79)])
    assert all(e.get("gap_filled") for e in entries if e["element_idx_start"] == e["element_idx_end"])
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, skipped_over_max=1, gap_filled_entries=10)


def test_short_unclaimed_lines_are_never_filled(monkeypatch):
    elements = [_para(i, f"Line {i}") for i in range(80)]
    monkeypatch.setattr(stage2, "call_llm", _skipping_model([], {1: 5, 2: 55}))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Big"], elements, 0, 80, element_index_map=_idx_map(elements))
    assert _spans(entries) == [(5, 49), (55, 79)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, skipped_over_max=1)


@pytest.mark.parametrize("reply", [
    [{"element_idx_start": 2, "element_idx_end": 2}],
    [],  # the model claimed nothing: its unclaimed records still come back
])
def test_a_single_batch_reply_s_unclaimed_records_are_filled_and_reported(monkeypatch, reply):
    elements = [_para(0, "Director of Example Research, Example Care Center, 2003-present"),
                {"unified_idx": 1, "type": "empty", "text": ""}, _para(2, "Professor of Example Studies"),
                _para(3, "Chief, Example Services, Example Regional Care Center, 2011-2016")]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": reply}))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Positions"], elements, 0, 4, element_index_map=_idx_map(elements))
    filled = [(e["element_idx_start"], e["confidence"]) for e in entries if e.get("gap_filled")]
    assert filled == [(0, stage2.GAP_FILL_CONFIDENCE), (3, stage2.GAP_FILL_CONFIDENCE)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(gap_filled_entries=2)


def _detect_with_empty_reply(monkeypatch, elements):
    """``_detect_in_batches`` over one batch whose reply claims nothing."""
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result({"delimiters": []}))
    section = stage2._section_elements(elements, 0, len(elements), set())
    return stage2._detect_in_batches(section, "Positions", 0, len(elements), _idx_map(elements))


def test_a_running_header_or_a_caps_heading_never_joins_a_filled_record_but_a_near_repeat_does(monkeypatch):
    texts = ["Jordan Example, MD", "March 2004 - June 2009 Staff Technologist", "Example Regional Hospital",
             "Springfield, Exampleshire", "", "April 2009 - May 2012 Senior Technologist", "PUBLICATIONS", "",
             "June 2012 - August 2015 Lead Technologist", "Springfield, Exampleshire", "Jordan Example, MD"]
    elements = [_para(i, t) if t else {"unified_idx": i, "type": "empty", "text": ""} for i, t in enumerate(texts)]
    entries, cost_info = _detect_with_empty_reply(monkeypatch, elements)
    # 10 repeats 0 a page on: a running header. 9 repeats 3 six lines on: the
    # city of two consecutive posts, so it stays with its record. 6 is a heading.
    assert sorted(_spans(entries)) == [(1, 3), (5, 5), (8, 9)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(gap_filled_entries=3, gap_filled_attached=3)


def test_a_column_header_row_is_never_filled_but_a_line_with_a_record_s_punctuation_is(monkeypatch):
    elements = [_para(0, "Program Name Role Title Start Date End Date Location"),
                {"unified_idx": 1, "type": "empty", "text": ""},
                _para(2, "I) Course Director Role For The Example School Teaching Program")]
    entries, cost_info = _detect_with_empty_reply(monkeypatch, elements)
    assert _spans(entries) == [(2, 2)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(gap_filled_entries=1)


def test_a_failed_batch_fills_only_the_carried_lines_the_reply_before_it_saw(monkeypatch):
    elements = [_para(i, f"Committee member number {i} of the hospital board") for i in range(63)]
    prompts = []

    def model(**kw):
        prompts.append(kw["messages"][-1]["content"])
        if len(prompts) == 1:  # the last entry opens at 48 and 49 is left unclaimed: 48-49 are carried
            return _llm_result({"delimiters": [{"element_idx_start": 0, "element_idx_end": 44},
                                               {"element_idx_start": 45, "element_idx_end": 46},
                                               {"element_idx_start": 48, "element_idx_end": 48}]})
        raise RuntimeError("simulated batch failure")

    monkeypatch.setattr(stage2, "call_llm", model)
    entries, cost_info = stage2.detect_entries_for_section(
        ["Board"], elements, 0, 63, element_index_map=_idx_map(elements))
    assert _prompt_indices(prompts[1])[0] == "48"
    # 47 is batch 1's to settle, 49 its carried line; batch 2's own lines were never seen.
    assert sorted(_spans(entries)) == [(0, 44), (45, 46), (47, 47), (48, 48), (49, 49)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(
        edges=1, carried=1, failed_batches=1, restored_after_failure=1, gap_filled_entries=2)


def test_a_carried_gap_appends_run_on_lines_and_leaves_furniture_as_break(monkeypatch):
    texts = {5: "Dr Name CV running footer", 50: "Taught the residents course on emergency care and triage",
             51: "with two co-directors.", 52: "Dr Name CV running footer", 53: "Comments:",
             54: "Very clear teaching of the course, rated 5 of 5", 55: "Weaknesses:", 57: "Next claimed record"}
    elements = [_para(i, texts.get(i, f"Line {i}")) if i != 56 else {"unified_idx": i, "type": "empty", "text": ""}
                for i in range(70)]
    prompts = []

    def model(**kw):
        prompts.append(kw["messages"][-1]["content"])
        listed = [int(i) for i in _prompt_indices(prompts[-1])]
        if len(prompts) == 1:  # the last entry opens at 45: lines 45-49 are carried
            return _llm_result({"delimiters": [{"element_idx_start": 0, "element_idx_end": 44},
                                               {"element_idx_start": 45, "element_idx_end": 49}]})
        return _llm_result({"delimiters": [{"element_idx_start": 57, "element_idx_end": listed[-1]}]})

    monkeypatch.setattr(stage2, "call_llm", model)
    entries, cost_info = stage2.detect_entries_for_section(
        ["Teaching"], elements, 0, 70, element_index_map=_idx_map(elements))
    assert _prompt_indices(prompts[1])[0] == "45"
    # 50 is its own entry and 51 runs on from it; 52, a running footer (it
    # repeats at 5), and the labels 53 and 55 stay unclaimed; 54 is a record.
    assert _spans(entries) == [(0, 44), (45, 49), (50, 51), (54, 54), (57, 69)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, carried=1, restored_unclaimed=1,
                                                               gap_filled_entries=2, gap_filled_attached=1)


def test_a_carried_reply_that_claims_any_held_back_line_replaces_that_entry(monkeypatch):
    elements = _seven_line_records(9)
    prompts = []
    monkeypatch.setattr(stage2, "call_llm", _phase_model(7, prompts))
    entries, cost_info = stage2.detect_entries_for_section(
        ["Mentoring"], elements, 0, 62, element_index_map=_idx_map(elements))
    assert (49, 49) not in _spans(entries) and (49, 55) in _spans(entries)
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(edges=1, carried=1)


def test_malformed_json_in_a_carried_batch_restores_the_tail_and_counts_the_call(monkeypatch):
    elements = _seven_line_records(9)
    prompts = []

    def truncated_second_reply(**kw):
        prompts.append(kw["messages"][-1]["content"])
        if len(prompts) == 1:
            return _phase_model(7, [])(**kw)
        return _raw_llm_result('{"delimiters": [{"element_id')

    monkeypatch.setattr(stage2, "call_llm", truncated_second_reply)
    entries, cost_info = stage2.detect_entries_for_section(
        ["Mentoring"], elements, 0, 62, element_index_map=_idx_map(elements))
    assert _spans(entries) == [(7 * k, 7 * k + 6) for k in range(7)] + [(49, 49)]
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(
        edges=1, carried=1, failed_batches=1, restored_after_failure=1)
    assert cost_info["cost"] == pytest.approx(0.002)  # the unreadable reply was still paid for
    assert (cost_info["tokens"], cost_info["prompt_tokens"], cost_info["completion_tokens"]) == (20, 16, 4)


def test_a_reply_that_raises_in_validation_is_still_counted(monkeypatch):
    elements = [_para(1, "Invented entry text")]
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _raw_llm_result('{"delimiters": [null]}'))
    entries, cost_info = stage2.detect_entries_for_section(
        ["S"], elements, 1, 1, element_index_map=_idx_map(elements))
    assert entries == []
    assert cost_info["cost"] == pytest.approx(0.001) and cost_info["tokens"] == 10
    # A single-batch section has no edge, but its failed batch is still reported.
    assert cost_info["batch_carry"] == stage2.BatchCarryCounts(failed_batches=1)


def _course_dates_docx(tmp_path):
    """Course, blank, level, blank, date records: the date line stands alone."""
    doc = Document()
    doc.add_paragraph("TEACHING")
    for k in range(3):
        doc.add_paragraph(f"Course {k}")
        doc.add_paragraph("")
        doc.add_paragraph(f"Level {k}")
        doc.add_paragraph("")
        doc.add_paragraph(f"June 201{k}")
    path = tmp_path / "dates.docx"
    doc.save(path)
    return path


def test_run_stage_2_folds_a_bare_trailing_date_into_its_record(tmp_path, monkeypatch):
    _redirect_output_manager(monkeypatch, tmp_path)
    docx_path = _course_dates_docx(tmp_path)
    hpath = _write_hierarchy(
        tmp_path, "dates_h.json", "DATESU",
        hierarchy_with_indices=[{"text": "Teaching", "level": "H1", "element_idx": 0, "children": []}],
        section_boundaries=[{"hierarchy": ["Teaching"], "element_idx_start": 0, "element_idx_end": 15,
                             "has_children": False}],
    )
    # The model keeps course and level together and emits each date on its own.
    reply = {"delimiters": [d for k in range(3) for d in (
        {"element_idx_start": 1 + 5 * k, "element_idx_end": 3 + 5 * k, "element_type": "paragraph"},
        {"element_idx_start": 5 + 5 * k, "element_idx_end": 5 + 5 * k, "element_type": "paragraph"})]}
    monkeypatch.setattr(stage2, "call_llm", lambda **kw: _llm_result(reply))
    output_data, _ = stage2.run_stage_2(str(docx_path), str(hpath), workers=1)

    content = [e for e in output_data["entries"] if e["element_type"] == "paragraph"]
    assert [(e["element_idx_start"], e["element_idx_end"]) for e in content] == [(1, 5), (6, 10), (11, 15)]
    assert [e["text"] for e in content] == [f"Course {k}\tLevel {k}\tJune 201{k}" for k in range(3)]
    assert not any(e["element_type"] == "break" and e["element_idx_start"] in (4, 9, 14)
                   for e in output_data["entries"])  # the blank before each date is inside its record
