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
    _write(sidecar_path(document, UID), {"dedup_decisions": dropped, "row_receipts": []})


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
