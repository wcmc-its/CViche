"""The automatic repair of one CV (`repair/auto_repair.py`), with stage 6 and
the model stood in for: what it changes, what it takes back, and that a model
or a render that fails never leaves a half-corrected document."""
import json
import re

import pytest
from docx import Document

from unified_pipeline.doctor.lints.model_review import KIND_LABELS, MODEL_REVIEW_LINT
from unified_pipeline.llm.retry import LLMOutageError
from unified_pipeline.llm_client import LLMTruncatedError, LlmUsage
from unified_pipeline.repair.auto_repair import RepairInputs, repair_cv, sidecar_path
from unified_pipeline.stage6.dedup import REPAIR_KEEP_KEY

UID = "SYN001"
SOURCE_LINES = ["HONORS", "Example Award, City Society 2021", "Other Prize, State Society 1999",
                "Third Medal, Royal Society 2005"]
KIND = next(kind for kind in KIND_LABELS if kind != "record_lost")


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _docx(path, lines, rows=()):
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    if rows:
        table = doc.add_table(rows=0, cols=3)
        for row in rows:
            for cell, text in zip(table.add_row().cells, row, strict=True):
                cell.text = text
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    return path


def _stage6(entries_json, document):
    """A row per award. One that repeats an earlier award's name is dropped."""
    rows, dropped, seen = [], [], {}
    for entry in json.loads(entries_json.read_text())["entries"]:
        fields = entry["extracted_fields"]
        name = fields["award_name"] or ""
        first = seen.setdefault(name, entry)
        if first is not entry and not entry.get(REPAIR_KEEP_KEY):
            dropped.append({"dropped_idx": str(entry["element_idx_start"]), "code": "H", "dropped_text": entry["text"],
                            "kept_idx": str(first["element_idx_start"]), "kept_text": first["text"]})
        else:
            rows.append((name, fields["granting_body"] or "", fields["date"] or ""))
    summary = entries_json.parent.parent / "stage_4_5" / f"{UID}_summary.json"
    text = json.loads(summary.read_text())["research_summary"]["text"] if summary.exists() else ""
    _docx(document, ["HONORS", *([text] if text else [])], rows)
    _write(sidecar_path(document, UID), {"dedup_decisions": dropped, "row_receipts": [], "warnings": []})


@pytest.fixture
def cv(tmp_path):
    """A run whose stage 4 read the first award's year wrong."""
    entries = [{"element_idx_start": i, "taxonomy_code": "H", "hierarchy": ["HONORS"], "text": line,
                "extracted_fields": {"award_name": name, "granting_body": body, "date": date}}
               for i, (line, name, body, date) in enumerate([
                   (SOURCE_LINES[1], "Example Award", "City Society", "2012"),
                   (SOURCE_LINES[2], "Other Prize", "State Society", "1999"),
                   (SOURCE_LINES[3], "Third Medal", "Royal Society", "2005")], 1)]
    inputs = RepairInputs(
        uid=UID, entries_json=_write(tmp_path / "stage_5d" / f"{UID}_5d.json", {"entries": entries}),
        document=tmp_path / "stage_6" / f"{UID}_wcm.docx", source_docx=_docx(tmp_path / "source.docx", SOURCE_LINES),
        template=_docx(tmp_path / "template.docx", ["HONORS"]),
        stage_2_json=_write(tmp_path / "stage_2" / f"{UID}_entries.json",
                            {"entries": [{k: e[k] for k in ("element_idx_start", "text")} for e in entries]}),
        summary_json=_write(tmp_path / "stage_4_5" / f"{UID}_summary.json",
                            {"research_summary": {"text": "I study valves. I run a circus."}}))
    _stage6(inputs.entries_json, inputs.document)
    return inputs


def _stage6_with(change):
    """`_stage6`, whose entries or sidecar `change(entries, sidecar)` alters."""
    def render(entries_json, document):
        artifact = json.loads(entries_json.read_text())
        sidecar = {"row_receipts": [], "warnings": []}
        change(artifact["entries"], sidecar)
        _stage6(_write(entries_json, artifact), document)
        path = sidecar_path(document, UID)
        _write(path, {**json.loads(path.read_text()), **sidecar})
    return render


def _found(quote, *entries):
    return {"lint": MODEL_REVIEW_LINT, "message": f"{KIND_LABELS[KIND]}: wrong",
            "evidence": [f"row {quote}", quote, *(f"entry {e}" for e in entries)]}


WRONG_YEAR = _found(SOURCE_LINES[1], 1)
FIX_YEAR = {"op": "set_field", "entry": 1, "field": "extracted_fields.date", "value": "2021", "finding": "F1"}


class _Model:
    """Answers each call with the next reply; an exception is raised instead."""

    def __init__(self, *replies):
        self.replies, self.asked = list(replies), []

    def __call__(self, stage, messages, **kwargs):
        self.asked.append(messages[-1]["content"])
        reply = self.replies.pop(0) if self.replies else []
        if isinstance(reply, Exception):
            raise reply
        content = reply if isinstance(reply, str) else json.dumps({"findings": reply})
        return {"content": content, "cost": 0.1, "prompt_tokens": 10, "completion_tokens": 1}


def _repair(cv, tmp_path, model, *, findings=(WRONG_YEAR,), render=_stage6, check=lambda: None):
    usage = LlmUsage()
    work = tmp_path / "work"
    work.mkdir()
    return repair_cv(cv, findings, render=render, call=model, usage=usage, work_dir=work, check=check), usage


def _rows(document):
    return [tuple(c.text for c in row.cells) for row in Document(str(document)).tables[0].rows]


def test_a_correction_reaches_the_document_and_closes_its_finding(cv, tmp_path):
    before = cv.document.read_bytes(), cv.entries_json.read_bytes()
    out, usage = _repair(cv, tmp_path, _Model([FIX_YEAR]), findings=[{"lint": "x", "message": "y"}, WRONG_YEAR])
    assert _rows(out.document)[0] == ("Example Award", "City Society", "2021")
    assert out.fixed == {1} and sidecar_path(out.document, UID).exists()
    assert (out.changes["document_changed"], [f["status"] for f in out.changes["findings"]]) == (True, ["fixed"])
    assert out.changes["entries"][0]["extracted_fields"]["date"] == "2021"
    assert usage.cost == pytest.approx(0.1)
    assert (cv.document.read_bytes(), cv.entries_json.read_bytes()) == before
    json.dumps(out.changes)


def test_no_review_finding_means_no_call(cv, tmp_path):
    model = _Model()
    assert _repair(cv, tmp_path, model, findings=[{"lint": "pipe_leaks", "message": "x"}])[0] is None
    assert not model.asked


@pytest.mark.parametrize("reply", [
    "Sorry, I cannot help with that.", '{"findings": [{"op": "set_field", ', "", RuntimeError("bedrock said no"), [],
    LLMTruncatedError("cut", stop_reason="max_tokens", result={"content": "[", "cost": 0.1, "finish_reason": "length"}),
], ids=["refusal", "bad json", "empty", "error", "no answer", "cut off"])
def test_a_call_that_gives_no_operations_changes_nothing(cv, tmp_path, reply):
    out, _ = _repair(cv, tmp_path, _Model(reply, reply))
    assert out.document is None and out.fixed == frozenset()
    assert out.changes["findings"][0]["status"] == "open" and not out.changes["document_changed"]


def test_one_failed_section_does_not_stop_the_others(cv, tmp_path):
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR], RuntimeError("no")),
                     findings=[WRONG_YEAR, {**_found("Invented row"), "evidence": ["Invented row"]}])
    assert out.fixed == {0} and _rows(out.document)[0][2] == "2021"


def test_an_outage_stops_the_repair(cv, tmp_path):
    with pytest.raises(LLMOutageError):
        _repair(cv, tmp_path, _Model(LLMOutageError("down", 900)))


def test_a_cancel_between_two_attempts_of_a_call_stops_the_repair(cv, tmp_path):
    """`call_llm` runs `check` between attempts; what it raises is not a failed call."""
    class Cancelled(Exception):
        pass
    asked = []

    def check():
        if asked:
            raise Cancelled

    def call(stage, messages, *, cancel_check, **kwargs):
        asked.append(stage)
        cancel_check()
    with pytest.raises(Cancelled):
        _repair(cv, tmp_path, call, check=check)


def test_a_crashing_render_raises_and_leaves_the_first_document(cv, tmp_path):
    before = cv.document.read_bytes()

    def crash(entries_json, document):
        raise ValueError("stage 6 crashed")
    with pytest.raises(ValueError, match="stage 6 crashed"):
        _repair(cv, tmp_path, _Model([FIX_YEAR]), render=crash)
    assert cv.document.read_bytes() == before


def test_a_refused_operation_goes_back_once_with_the_reason(cv, tmp_path):
    model = _Model([{**FIX_YEAR, "value": "2031"}], [FIX_YEAR])
    out, _ = _repair(cv, tmp_path, model)
    assert len(model.asked) == 2 and "not stated in the source" in model.asked[1]
    assert out.fixed == {0} and _rows(out.document)[0][2] == "2021"


def test_a_finding_with_a_flag_or_a_refusal_keeps_its_comment(cv, tmp_path):
    flag = {"op": "flag", "finding": "F1", "why": "not sure"}
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR, flag]))
    assert out.document is not None and out.fixed == frozenset()
    assert out.changes["findings"][0]["reason"] == "left for a person: not sure"


def test_a_correction_that_loses_a_row_is_taken_back(cv, tmp_path):
    """The model renames the third award to the second's name, so stage 6 drops it."""
    rename = {"op": "set_field", "entry": 3, "field": "extracted_fields.award_name", "value": "Other Prize",
              "finding": "F2"}
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR, rename]), findings=[WRONG_YEAR, _found(SOURCE_LINES[3], 3)])
    assert [row[0] for row in _rows(out.document)] == ["Example Award", "Other Prize", "Third Medal"]
    assert _rows(out.document)[0][2] == "2021" and out.fixed == {0}
    assert re.match("withdrawn|refused", out.changes["findings"][1]["reason"])


def test_a_passage_is_cut_from_a_copy_of_the_summary(cv, tmp_path):
    before = cv.summary_json.read_bytes()
    out, _ = _repair(cv, tmp_path, _Model([{"op": "cut_summary", "text": "I run a circus.", "finding": "F1"}]),
                     findings=[{**_found("x"), "evidence": ["I run a circus."]}])
    text = "\n".join(p.text for p in Document(str(out.document)).paragraphs)
    assert "I study valves." in text and "circus" not in text and out.fixed == {0}
    assert cv.summary_json.read_bytes() == before


# --- what a model can write, and what a render can do with it ------------------------

@pytest.mark.parametrize("reply, year", [
    ([{**FIX_YEAR, "value": 2021}, {"op": "add_entry", "_idx": 1e999, "after": 3, "clone_from": 3, "finding": "F1",
      "text": SOURCE_LINES[0], "fields": {"award_name": "HONORS"}}], "2021"),  # a number; a key of this package's own
    ([{**FIX_YEAR, "value": "2021\u0000\ud800"}], "2021"),            # nothing a Word file can hold
    ([{**FIX_YEAR, "finding": "F1, F2"}], None),                      # another section's finding
    ([{k: v for k, v in FIX_YEAR.items() if k != "finding"}], None),
    ('{"findings": [{"op": ' + "[" * 200_000, None),
    ([{**FIX_YEAR, "value": json.loads("[" * 500 + "]" * 500)}], None),
], ids=["number", "unwritable", "foreign finding", "no finding", "very deep", "deep"])
def test_a_reply_is_read_as_data_from_outside(cv, tmp_path, reply, year):
    out, _ = _repair(cv, tmp_path, _Model(reply))
    assert (out.document and _rows(out.document)[0][2]) == year
    assert out.fixed == (frozenset({0}) if year else frozenset())
    json.dumps(out.changes, ensure_ascii=False).encode("utf-8")


def test_a_call_that_failed_is_billed_and_its_error_text_not_logged(cv, tmp_path, caplog):
    empty = RuntimeError("Example Award in the message")
    empty.cost = 0.3
    cut = LLMTruncatedError("cut", stop_reason="max_tokens", result={"cost": 0.2, "finish_reason": "length"})
    _, usage = _repair(cv, tmp_path, _Model(empty, cut))
    assert usage.cost == pytest.approx(0.5)
    assert "a call failed (RuntimeError" in caplog.text and "Example Award" not in caplog.text


def test_a_refusal_the_model_never_answers_keeps_the_comment(cv, tmp_path):
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR, {**FIX_YEAR, "field": "extracted_fields.granting_body",
                                                      "value": "Lunar Society"}]))
    assert out.document is not None and out.fixed == frozenset()
    assert out.changes["findings"][0]["reason"].startswith("refused: value not stated")


CUT = {"op": "cut_summary", "text": "I run a circus.", "finding": "F2"}
IN_SUMMARY = {**_found("x"), "evidence": ["I run a circus."]}


def test_a_value_that_does_not_print_keeps_the_comment(cv, tmp_path):
    def hide_the_year(entries, sidecar):
        entries[0]["extracted_fields"]["date"] = ""
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR], [CUT]), findings=[WRONG_YEAR, IN_SUMMARY],
                     render=_stage6_with(hide_the_year))
    assert out.fixed == {1} and out.changes["findings"][0]["reason"] == "a corrected value does not print"


def test_correcting_an_entry_that_stage_6_leaves_out_fixes_nothing(cv, tmp_path):
    artifact = json.loads(cv.entries_json.read_text())
    artifact["entries"].append({**artifact["entries"][0], "element_idx_start": 4})
    _write(cv.entries_json, artifact)
    _stage6(cv.entries_json, cv.document)
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR, {**FIX_YEAR, "entry": 4}]))
    assert _rows(out.document)[0][2] == "2021" and out.fixed == frozenset()
    assert "dropped as a duplicate" in out.changes["findings"][0]["reason"]


def _corrected(entries):
    return entries[0]["extracted_fields"]["date"] == "2021"


def test_a_correction_that_stops_a_section_is_taken_back(cv, tmp_path):
    def fail(entries, sidecar):
        if _corrected(entries):
            sidecar["warnings"].append({"check": "section_render_failed", "section": "Honors"})
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR], [CUT]), findings=[WRONG_YEAR, IN_SUMMARY],
                     render=_stage6_with(fail))
    assert _rows(out.document)[0][2] == "2012" and out.fixed == {1}


def test_a_correction_that_moves_its_record_is_taken_back(cv, tmp_path, monkeypatch):
    monkeypatch.setattr("unified_pipeline.repair.auto_repair.misplaced", lambda before, after, original, now, ops, _:
                        {"1": "it moved"} if any(op.get("entry") == 1 for op in ops) else {})
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR]))
    assert out.document is None and out.changes["findings"][0]["reason"] == "withdrawn: it moved"


def test_a_line_that_two_corrections_cost_together_comes_back(cv, tmp_path):
    """Either alone is enough to push the third award out, so neither is the
    culprit by itself. The third correction has no part in it and stays."""
    body = {"op": "set_field", "entry": 2, "field": "extracted_fields.granting_body", "value": "State", "finding": "F3"}

    def push_out(entries, sidecar):
        if _corrected(entries) or entries[1]["extracted_fields"]["granting_body"] == "State":
            del entries[2]
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR, {**CUT, "finding": "F1"}], [], [{**body, "finding": "F2"}]),
                     findings=[WRONG_YEAR, _found(SOURCE_LINES[2], 2)], render=_stage6_with(push_out))
    assert [row[0] for row in _rows(out.document)] == ["Example Award", "Other Prize", "Third Medal"]
    assert out.fixed == frozenset() and out.changes["lines_lost"] == []


def test_a_correction_that_needed_a_withdrawn_one_goes_with_it(cv, tmp_path):
    """The model replaces entry 3 with a new one that gets no row: the new one
    is withdrawn, so the deletion that named it cannot stand either."""
    add = {"op": "add_entry", "after": 3, "clone_from": 3, "as": "new1", "text": SOURCE_LINES[3], "finding": "F2",
           "fields": {"award_name": "Third Medal", "granting_body": "Royal Society", "date": "2005"}}
    delete = {"op": "delete_entry", "entry": 3, "duplicate_of": "new1", "finding": "F2"}

    def lose_new_rows(entries, sidecar):
        sidecar["row_receipts"] = [{"lost": [e for e in entries if e.get("added_by_repair")]}]
        entries[:] = [e for e in entries if not e.get("added_by_repair")]
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR, add, delete]), render=_stage6_with(lose_new_rows),
                     findings=[WRONG_YEAR, WRONG_YEAR])
    assert [row[0] for row in _rows(out.document)] == ["Example Award", "Other Prize", "Third Medal"]
    assert out.fixed == {0}
    assert [w["reason"] for w in out.changes["withdrawn"]] == ["no longer printed",
                                                               "it needs a correction that was withdrawn"]


def test_the_change_list_holds_no_ready_made_rendering(cv, tmp_path):
    artifact = json.loads(cv.entries_json.read_text())
    artifact["entries"][0]["extracted_fields"]["formatted_text"] = "x"
    _write(cv.entries_json, artifact)
    out, _ = _repair(cv, tmp_path, _Model([FIX_YEAR]))
    assert set(out.changes["entries"][0]["extracted_fields"]) == {"award_name", "granting_body", "date"}


def test_a_correction_that_changes_nothing_goes_back_and_keeps_the_comment(cv, tmp_path):
    """Stage 6 prints a value of its own where the entry's is cleared."""
    def always_a_society(entries, sidecar):
        entries[1]["extracted_fields"]["granting_body"] = "State Society"
    clear = {"op": "set_field", "entry": 2, "field": "extracted_fields.granting_body", "value": "Society",
             "finding": "F2"}
    model = _Model([FIX_YEAR, clear])
    out, _ = _repair(cv, tmp_path, model, findings=[WRONG_YEAR, _found(SOURCE_LINES[2], 2)],
                     render=_stage6_with(always_a_society))
    told = model.asked[1].split('"changed_nothing": [')[1]
    assert "extracted_fields.granting_body" in told and "extracted_fields.date" not in told
    assert out.fixed == {0} and out.changes["findings"][1]["reason"] == "a correction changed nothing that prints"


def test_a_cleared_value_that_another_column_holds_is_a_real_correction(cv, tmp_path):
    """The row still says "Medal", in the award's name."""
    artifact = json.loads(cv.entries_json.read_text())
    artifact["entries"][2]["extracted_fields"]["granting_body"] = "Medal"
    _write(cv.entries_json, artifact)
    _stage6(cv.entries_json, cv.document)
    clear = {"op": "set_field", "entry": 3, "field": "extracted_fields.granting_body", "value": None, "finding": "F1"}
    out, _ = _repair(cv, tmp_path, _Model([clear]), findings=[_found(SOURCE_LINES[3], 3)])
    assert _rows(out.document)[2] == ("Third Medal", "", "2005") and out.fixed == {0}


def test_a_split_that_costs_a_record_its_place_is_taken_back_whole(cv, tmp_path, monkeypatch):
    monkeypatch.setattr("unified_pipeline.repair.auto_repair.split_losses", lambda original, now, ops, quotes:
                        {"1": {"city"}} if any(op.get("entry") == 1 for op in ops) else {})
    beside = {"op": "add_entry", "after": 3, "clone_from": 3, "text": SOURCE_LINES[1], "finding": "F1",
              "fields": {"award_name": "Example Award, City Society", "date": "2021"}}
    model = _Model([FIX_YEAR, beside])
    out, _ = _repair(cv, tmp_path, model)
    assert '"place_taken_from_a_record": {' in model.asked[1]
    assert out.document is None and out.changes["operations"] == []
    assert "lost its place" in out.changes["findings"][0]["reason"]
