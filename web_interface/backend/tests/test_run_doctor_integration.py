"""Auto-run doctor and repair integration.

Covers the orchestrator hook that runs unified_pipeline.run_doctor on a
finished document, and the automatic repair that follows, before the run is
marked complete:

  * CVICHE_RUN_DOCTOR=0 disables it (no doctor call, no report file);
  * default-on: the report JSON is written under the pipeline outputs dir
    (stage_7_doctor/<uid>_doctor.json), registered on the check step's
    output_files, and summarized as a "Doctor" fact on the terminal Teams card;
  * a doctor crash is logged and swallowed -- the run still completes and the
    terminal notification still goes out (without the Doctor line).
"""
import asyncio
import contextlib
import functools
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("CVICHE_SESSION_SECRET", "test-secret-not-for-production")

# Make unified_pipeline.* importable directly (tests/ -> backend/ ->
# web_interface/ -> project_root/ -> src/), matching test_run_duration_coverage.
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / "src"))

import unified_pipeline.run_doctor as run_doctor_mod
from app.services import notifications
from unified_pipeline.llm.retry import LLMOutageError


def _doctor_payload():
    """A canned run_doctor report with one substantive (WARN) finding."""
    return {
        "document_uid": "DOC_ON",
        "root": "unused",
        "artifacts": {},
        "findings": [
            {"lint": "segmentation", "severity": "WARN",
             "message": "1 substantive source line(s) unaccounted for",
             "evidence": []},
        ],
        "counts": {"ERROR": 0, "WARN": 1, "INFO": 0},
        "worst_severity": "WARN",
    }


def _orchestrator(monkeypatch, tmp_path, db, run_id):
    """A run-to-completion orchestrator with the real pipeline stubbed out
    (mirrors test_run_duration_coverage) and pipeline outputs redirected to
    tmp_path so the doctor report never lands in the repo's outputs dir."""
    from app.models import Run, Step
    from app.pipeline import orchestrator as orch
    from app.pipeline.step_registry import CHECK_STAGE_ID, get_step_by_stage_id

    db.add(Run(
        id=run_id, filename="cv.docx", file_type="docx", status="running",
        started_at=datetime(2026, 7, 1, 12, 0, 0),
    ))
    # Stage 6's step row; the check step adds its own.
    db.add(Step(
        run_id=run_id, step_number=12, stage_id="6", step_name="WCM Template Population",
        status="complete", output_files=json.dumps(["/x/cv_wcm.docx"]),
    ))
    db.commit()

    monkeypatch.setattr(orch, "event_emitter", AsyncMock())
    monkeypatch.setattr(
        orch, "STEP_REGISTRY",
        [SimpleNamespace(number=1, stage_id="1a", name="Hierarchy Extraction"),
         get_step_by_stage_id(CHECK_STAGE_ID)],
    )

    o = orch.PipelineOrchestrator(run_id, tmp_path / f"{run_id}.docx", db)
    monkeypatch.setattr(o, "_copy_to_pipeline_input", lambda: str(tmp_path / "cv.docx"))
    execute_step = o.execute_step

    async def only_the_check_step(number, stage_id, cv_path):
        if stage_id == CHECK_STAGE_ID:
            await execute_step(number, stage_id, cv_path)

    monkeypatch.setattr(o, "execute_step", only_the_check_step)
    monkeypatch.setattr(o, "pipeline_output_dir", tmp_path / "outputs")
    return o


def _check(o):
    """Run the check step alone."""
    from app.pipeline.step_registry import CHECK_STAGE_ID, get_step_by_stage_id

    asyncio.run(o.execute_step(get_step_by_stage_id(CHECK_STAGE_ID).number, CHECK_STAGE_ID, ""))


def _check_row(db, run_id):
    from app.models import Step

    db.expire_all()
    return db.query(Step).filter(Step.run_id == run_id, Step.stage_id == "7").one()


def _capture_posts(monkeypatch):
    """Record every Teams webhook POST payload (started + terminal cards)."""
    posts = []

    def _ok_post(url, json=None, timeout=None):
        posts.append(json)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(notifications._SESSION, "post", _ok_post)
    return posts


def _facts(payload):
    """{name: value} from the card's FactSet (as in test_notifications)."""
    card = payload["attachments"][0]["content"]
    factset = next(b for b in card["body"] if b["type"] == "FactSet")
    return {f["title"]: f["value"] for f in factset["facts"]}


def test_knob_off_skips_doctor(monkeypatch, tmp_path, db):
    """CVICHE_RUN_DOCTOR=0: run_doctor is never called and no report is written."""
    from app.models import Run

    monkeypatch.setenv("CVICHE_RUN_DOCTOR", "0")
    monkeypatch.delenv("CVICHE_TEAMS_WEBHOOK_URL", raising=False)

    called = []
    monkeypatch.setattr(
        run_doctor_mod, "run_doctor",
        lambda *a, **k: called.append(a) or _doctor_payload(),
    )

    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_OFF")
    asyncio.run(o.execute())

    db.expire_all()
    assert db.query(Run).filter(Run.id == "DOC_OFF").first().status == "complete"
    assert called == []
    assert not (tmp_path / "outputs" / "stage_7_doctor").exists()


def test_doctor_runs_by_default_and_publishes(monkeypatch, tmp_path, db):
    """Knob unset: the report is written where the stage-JSON viewer serves
    pipeline outputs, attached to the final step's output_files, and the
    terminal Teams card carries the Doctor summary line."""
    from app.models import Run

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    monkeypatch.setenv("CVICHE_TEAMS_WEBHOOK_URL", "https://webhook.example/teams")
    monkeypatch.delenv("CVICHE_ALLOWED_ORIGINS", raising=False)

    payload = _doctor_payload()
    kwargs = []
    monkeypatch.setattr(run_doctor_mod, "run_doctor", lambda *a, **k: kwargs.append(k) or payload)
    posts = _capture_posts(monkeypatch)

    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_ON")
    asyncio.run(o.execute())

    # #1174: the doctor reads this run's prompt logs for fallback-served calls.
    from app.pipeline.orchestrator import PROMPT_LOGS_DIR
    assert kwargs[-1]["prompt_log_dir"] == PROMPT_LOGS_DIR / "DOC_ON"

    db.expire_all()
    assert db.query(Run).filter(Run.id == "DOC_ON").first().status == "complete"

    # Report written under the pipeline outputs dir (document_uid = run id).
    report = tmp_path / "outputs" / "stage_7_doctor" / "DOC_ON_doctor.json"
    assert json.loads(report.read_text()) == payload

    # Registered on the check step's output_files (what the viewer lists).
    step = _check_row(db, "DOC_ON")
    files = json.loads(step.output_files)
    assert files == [str(report)]

    # Two cards posted (started + terminal); the terminal one has the line.
    notifications.flush()
    assert len(posts) == 2
    assert _facts(posts[-1])["Doctor"] == "1 findings (top: segmentation)"


def _stage6_docx(tmp_path, uid, content=None):
    from docx import Document

    path = tmp_path / "outputs" / "stage_6_wcm_documents" / f"{uid}_wcm.docx"
    path.parent.mkdir(parents=True)
    if content is None:
        doc = Document()
        doc.add_paragraph("Example Medical College")
        doc.save(str(path))
    else:
        path.write_bytes(content)
    return path


def test_doctor_publishes_the_review_copy_beside_its_report(monkeypatch, tmp_path, db):
    """#1388: the doctor's findings as Word comments, attached after the
    report and mirrored to storage with it; the clean document is untouched."""
    from docx import Document


    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    payload = _doctor_payload()
    payload["findings"] = [{"lint": "output_hygiene", "severity": "WARN", "status": "ran",
                            "message": "1 boilerplate line(s)", "evidence": ["Insert dates here (MM/YYYY)"]}]
    monkeypatch.setattr(run_doctor_mod, "run_doctor", lambda *a, **k: payload)
    clean = _stage6_docx(tmp_path, "DOC_RV")
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_RV")
    persisted = []
    monkeypatch.setattr(o, "_persist_outputs_to_storage", persisted.extend)

    _check(o)

    report = tmp_path / "outputs" / "stage_7_doctor" / "DOC_RV_doctor.json"
    review = clean.with_name("DOC_RV_wcm_review.docx")
    comment_map = clean.with_name("DOC_RV_wcm_review_comments.json")  # #1654
    files = json.loads(_check_row(db, "DOC_RV").output_files)
    assert files == [str(report), str(review), str(comment_map)]
    assert persisted == [str(report), str(review), str(comment_map)]
    assert json.loads(comment_map.read_text()) == []  # the one finding is a review note, not a comment
    # The quoted text is not in the document, so it is a review note: the
    # one comment, by the notes' own author, on the first paragraph.
    (comment,) = Document(str(review)).comments
    notes = [p.text for p in comment.paragraphs]
    assert notes[1:4] == ["Stray text to delete (1)", "Stray text: delete it.", '\u2022 "Insert dates here (MM/YYYY)"']
    assert len(list(Document(str(clean)).comments)) == 0


def test_the_review_copy_reads_the_runs_stage4_artifact_for_the_owner_role_fix(monkeypatch, tmp_path, db):
    """#1591: the orchestrator hands the run's stage-4 artifact to the review
    copy, so a grant table naming the owner as PI gets "PI" as a tracked
    insertion in its empty role cell."""
    from docx import Document
    from docx.oxml.ns import qn

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    payload = {**_doctor_payload(), "findings": [{
        "lint": "role_consistency", "severity": "WARN", "status": "ran", "evidence": ["Example Project"],
        "message": "entry 5: 'Name of Principal Investigator:' names the CV owner, and 'Your role:' "
                   "is empty (owner_pi_role_empty, #1403)"}]}
    monkeypatch.setattr(run_doctor_mod, "run_doctor", lambda *a, **k: payload)
    clean = _stage6_docx(tmp_path, "DOC_PI")
    doc = Document(str(clean))
    table = doc.add_table(rows=3, cols=2)
    for row, (label, value) in zip(table.rows, [("Project title:", "Example Project"),
                                                ("Name of Principal Investigator:", "Ada Testowner"),
                                                ("Your role:", "")], strict=True):
        row.cells[0].text, row.cells[1].text = label, value
    doc.save(str(clean))
    stage4 = tmp_path / "outputs" / "stage_4_field_extraction" / "DOC_PI_fields.json"
    stage4.parent.mkdir(parents=True)
    stage4.write_text(json.dumps({"cv_owner": {"first_name": "Ada", "last_name": "Testowner"}, "entries": [
        {"taxonomy_code": "M2B", "element_idx_start": 5, "text": "A grant",
         "extracted_fields": {"title": "Example Project", "pi_name": "Testowner"}}]}))
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_PI")
    monkeypatch.setattr(o, "_persist_outputs_to_storage", lambda files: None)

    _check(o)

    review = Document(str(clean.with_name("DOC_PI_wcm_review.docx")))
    role_cell = review.tables[0].rows[2].cells[1]._tc
    assert ["".join(t.text for t in ins.iter(qn("w:t"))) for ins in role_cell.iter(qn("w:ins"))] == ["PI"]


def test_a_corrupt_stage4_artifact_leaves_the_review_copy_comments_only(monkeypatch, tmp_path, db, caplog):
    """#1591: a stage-4 JSON that does not parse costs only the tracked fix;
    the review copy is still written, with the finding as a comment."""
    from docx import Document

    from app.services.review_comments import COMMENT_AUTHOR, REVIEW_NOTES_AUTHOR

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    payload = {**_doctor_payload(), "findings": [{
        "lint": "role_consistency", "severity": "WARN", "status": "ran", "evidence": ["Example Project"],
        "message": "entry 5: 'Name of Principal Investigator:' names the CV owner, and 'Your role:' "
                   "is empty (owner_pi_role_empty, #1403)"}]}
    monkeypatch.setattr(run_doctor_mod, "run_doctor", lambda *a, **k: payload)
    clean = _stage6_docx(tmp_path, "DOC_BAD4")
    doc = Document(str(clean))
    doc.add_paragraph("Example Project")
    doc.save(str(clean))
    stage4 = tmp_path / "outputs" / "stage_4_field_extraction" / "DOC_BAD4_fields.json"
    stage4.parent.mkdir(parents=True)
    stage4.write_text('{"cv_owner": ')
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_BAD4")
    monkeypatch.setattr(o, "_persist_outputs_to_storage", lambda files: None)

    with caplog.at_level(logging.WARNING):
        _check(o)

    review = Document(str(clean.with_name("DOC_BAD4_wcm_review.docx")))
    assert [c.author for c in review.comments] == [COMMENT_AUTHOR, REVIEW_NOTES_AUTHOR]
    assert any("Stage-4 JSON unreadable" in r.message for r in caplog.records)
    assert not any("Review-comment docx failed" in r.message for r in caplog.records)


def test_a_run_with_nothing_to_flag_still_publishes_its_review_copy(monkeypatch, tmp_path, db):
    """#1589: no WARN finding is not a clean document; the copy is attached
    and mirrored anyway, closing with what CViche does not check."""
    from docx import Document

    from app.services.review_comments import NOT_CHECKED_TITLE, REVIEW_NOTES_AUTHOR

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    payload = {**_doctor_payload(), "findings": []}
    monkeypatch.setattr(run_doctor_mod, "run_doctor", lambda *a, **k: payload)
    clean = _stage6_docx(tmp_path, "DOC_QT")
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_QT")
    persisted = []
    monkeypatch.setattr(o, "_persist_outputs_to_storage", persisted.extend)

    _check(o)

    review = clean.with_name("DOC_QT_wcm_review.docx")
    files = json.loads(_check_row(db, "DOC_QT").output_files)
    assert str(review) in files and str(review) in persisted
    (notes,) = [c for c in Document(str(review)).comments if c.author == REVIEW_NOTES_AUTHOR]
    assert [p.text for p in notes.paragraphs][1] == NOT_CHECKED_TITLE


def test_an_unreadable_document_still_publishes_the_report(monkeypatch, tmp_path, db, caplog):

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    monkeypatch.setattr(run_doctor_mod, "run_doctor", lambda *a, **k: _doctor_payload())
    _stage6_docx(tmp_path, "DOC_BAD", content=b"not a zip")
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_BAD")
    monkeypatch.setattr(o, "_persist_outputs_to_storage", lambda files: None)

    with caplog.at_level(logging.WARNING):
        _check(o)

    report = tmp_path / "outputs" / "stage_7_doctor" / "DOC_BAD_doctor.json"
    files = json.loads(_check_row(db, "DOC_BAD").output_files)
    assert files == [str(report)]
    assert any("Review-comment docx failed" in r.message for r in caplog.records)


def test_doctor_crash_never_fails_run(monkeypatch, tmp_path, db, caplog):
    """A doctor exception is logged and swallowed: the run stays complete and
    the terminal notification still goes out, just without a Doctor fact."""
    from app.models import Run

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    monkeypatch.setenv("CVICHE_TEAMS_WEBHOOK_URL", "https://webhook.example/teams")
    monkeypatch.delenv("CVICHE_ALLOWED_ORIGINS", raising=False)

    def _boom(*args, **kwargs):
        raise RuntimeError("doctor exploded")

    monkeypatch.setattr(run_doctor_mod, "run_doctor", _boom)
    posts = _capture_posts(monkeypatch)

    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_BOOM")
    with caplog.at_level(logging.WARNING):
        asyncio.run(o.execute())

    db.expire_all()
    assert db.query(Run).filter(Run.id == "DOC_BOOM").first().status == "complete"
    assert any("Run doctor failed" in r.message for r in caplog.records)
    notifications.flush()
    assert len(posts) == 2
    assert "Doctor" not in _facts(posts[-1])


def test_doctor_source_is_the_runs_private_input_copy(monkeypatch, tmp_path, db):
    """#299: the doctor reads the same per-run copy _copy_to_pipeline_input wrote."""
    from app.pipeline import orchestrator as orch

    monkeypatch.setattr(orch, "PARENT_DIR", tmp_path / "repo")
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_SRC")
    copied = o._pipeline_input_path()
    copied.parent.mkdir(parents=True)
    copied.write_bytes(b"x")

    seen = {}
    monkeypatch.setattr(
        run_doctor_mod, "run_doctor",
        lambda out_dir, uid, source=None, prompt_log_dir=None, **kwargs: seen.update(source=source) or _doctor_payload(),
    )
    o._doctor_report()

    assert seen["source"] == copied


def test_doctor_report_records_the_executing_image_tag(monkeypatch, tmp_path, db):
    """#1239: the doctor json names the image that ran its lints."""
    from app.pipeline import orchestrator as orch

    monkeypatch.setattr(orch, "PARENT_DIR", tmp_path / "repo")
    monkeypatch.setenv("CVICHE_IMAGE_TAG", "dev-7.tag")
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_TAG")
    monkeypatch.setattr(
        run_doctor_mod, "run_doctor",
        lambda out_dir, uid, source=None, prompt_log_dir=None, **kwargs: _doctor_payload(),
    )

    payload = o._doctor_report()
    out_path = o._write_doctor_report(payload)

    assert payload["image_tag"] == "dev-7.tag"
    assert json.loads(out_path.read_text())["image_tag"] == "dev-7.tag"


def test_completed_run_gets_its_quality_columns(monkeypatch, tmp_path, db):
    """The run-end score is copied onto runs.quality_* on the orchestrator's thread."""
    from app.models import Run
    from app.services import quality_score_service

    monkeypatch.setenv("CVICHE_RUN_DOCTOR", "0")
    monkeypatch.delenv("CVICHE_TEAMS_WEBHOOK_URL", raising=False)
    score = {"totalScore": 62, "raw_score_before_caps": 62.0, "hard_fail_caps_applied": []}
    monkeypatch.setattr(quality_score_service, "compute_and_cache_score", lambda _rid, _outcome: score)

    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_SCORE")
    asyncio.run(o.execute())

    db.expire_all()
    run = db.query(Run).filter(Run.id == "DOC_SCORE").first()
    assert (run.quality_score, run.quality_band, run.quality_cap) == (62, "YELLOW", None)


class _ScoreStorage:
    """Durable storage holding one scorable output; records what is put."""

    def __init__(self):
        self.files = {"outputs/DOC_fields.json": b"{}"}

    def list_files(self, run_id, prefix=""):
        return [k for k in self.files if k.startswith(prefix)]

    def get_file(self, run_id, key):
        return self.files[key]

    def put_file(self, run_id, key, data):
        self.files[key] = data


def _score_against(monkeypatch, storage):
    """Real compute_and_cache_score over ``storage``, with the scorer stubbed."""
    from app.services import quality_score_service

    monkeypatch.setattr(quality_score_service, "get_storage", lambda: storage)
    monkeypatch.setattr("unified_pipeline.quality_score.score_run",
                        lambda _d, _r: {"totalScore": 97, "data_complete": True})


def test_a_run_whose_doctor_raises_is_scored_not_checked(monkeypatch, tmp_path, db):
    """#1593 (IXJMKS): a run the doctor never checked must not read as a clean
    GREEN -- its cached score says not checked and incomplete, and so does the card."""
    from app.services import quality_score_service as svc

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    monkeypatch.setenv("CVICHE_TEAMS_WEBHOOK_URL", "https://webhook.example/teams")
    monkeypatch.delenv("CVICHE_ALLOWED_ORIGINS", raising=False)
    storage = _ScoreStorage()
    _score_against(monkeypatch, storage)
    posts = _capture_posts(monkeypatch)

    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_UNCK")
    monkeypatch.setattr(o, "_run_doctor", AsyncMock(side_effect=RuntimeError("doctor exploded")))
    asyncio.run(o.execute())

    cached = json.loads(storage.files[svc.CACHE_KEY])
    assert cached[svc.DOCTOR_STATUS_KEY] == svc.DOCTOR_FAILED
    assert cached["data_complete"] is False
    notifications.flush()
    assert "not checked (the doctor failed)" in _facts(posts[-1])["Quality score"]


def test_a_run_with_the_doctor_switched_off_is_scored_skipped(monkeypatch, tmp_path, db):
    """#1593: CVICHE_RUN_DOCTOR=0 is recorded as skipped, not as a failure."""
    from app.services import quality_score_service as svc

    monkeypatch.setenv("CVICHE_RUN_DOCTOR", "0")
    monkeypatch.delenv("CVICHE_TEAMS_WEBHOOK_URL", raising=False)
    storage = _ScoreStorage()
    _score_against(monkeypatch, storage)

    asyncio.run(_orchestrator(monkeypatch, tmp_path, db, "DOC_SKIP").execute())

    cached = json.loads(storage.files[svc.CACHE_KEY])
    assert cached[svc.DOCTOR_STATUS_KEY] == svc.DOCTOR_SKIPPED
    assert cached["data_complete"] is False


def test_the_score_sees_the_report_the_doctor_just_stored(monkeypatch, tmp_path, db):
    """#1593: the doctor runs before the score, so a run it checked is scored checked."""
    from app.services import quality_score_service as svc

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    monkeypatch.delenv("CVICHE_TEAMS_WEBHOOK_URL", raising=False)
    storage = _ScoreStorage()
    _score_against(monkeypatch, storage)

    async def _doctor_stores_its_report(step_number, files):
        storage.files[f"outputs/DOC{svc.DOCTOR_SUFFIX}"] = b"{}"
        return _doctor_payload()

    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_CHKD")
    monkeypatch.setattr(o, "_run_doctor", _doctor_stores_its_report)
    asyncio.run(o.execute())

    cached = json.loads(storage.files[svc.CACHE_KEY])
    assert cached[svc.DOCTOR_STATUS_KEY] == svc.DOCTOR_RAN
    assert cached["data_complete"] is True


def test_the_model_review_is_on_by_default_and_its_cost_joins_the_run(monkeypatch, tmp_path, db):
    """#2172: the orchestrator switches lint 14bi on, the doctor's thread carries
    the run's context (so the review's prompt logs land in the run's own
    directory), and what the review cost is added to the run's total."""
    from app.models import Run
    from unified_pipeline.core import prompt_logger

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    monkeypatch.delenv("CVICHE_DOCTOR_MODEL_REVIEW", raising=False)
    monkeypatch.delenv("CVICHE_TEAMS_WEBHOOK_URL", raising=False)
    seen = []

    def fake_run_doctor(*args, **kwargs):
        seen.append((kwargs.get("model_review"), prompt_logger._current_run_id.get()))
        spent = {"cost": 0.04, "prompt_tokens": 9000, "completion_tokens": 600, "cache_read_tokens": 8000}
        kwargs["review_caller"].usage.add(spent)
        return {**_doctor_payload(), "model_review": {"stage": "doctor_model_review", "prompt_sha256": "x", **spent}}

    monkeypatch.setattr(run_doctor_mod, "run_doctor", fake_run_doctor)
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_MR")
    asyncio.run(o.execute())

    assert seen == [(True, "DOC_MR")]
    db.expire_all()
    run = db.query(Run).filter(Run.id == "DOC_MR").first()
    assert run.total_cost == 0.04
    assert (run.input_tokens, run.output_tokens, run.cache_read_tokens) == (9000, 600, 8000)


def test_the_model_review_switch_turns_it_off(monkeypatch, tmp_path, db):
    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    monkeypatch.setenv("CVICHE_DOCTOR_MODEL_REVIEW", "0")
    monkeypatch.delenv("CVICHE_TEAMS_WEBHOOK_URL", raising=False)
    kwargs = []
    monkeypatch.setattr(run_doctor_mod, "run_doctor", lambda *a, **k: kwargs.append(k) or _doctor_payload())
    asyncio.run(_orchestrator(monkeypatch, tmp_path, db, "DOC_MR_OFF").execute())
    assert kwargs[-1]["model_review"] is False


def test_the_review_prompt_logs_reach_run_storage(monkeypatch, tmp_path, db):
    """#2180: the doctor runs after the last step's prompt-log sync, so its own
    sync must copy the model review's logs, and only those written since it began."""
    from app.pipeline import orchestrator as orch

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    run_logs = tmp_path / "prompt_logs" / "DOC_PL"
    run_logs.mkdir(parents=True)
    old = run_logs / "earlier_stage_6.json"
    old.write_text("{}")
    os.utime(old, (1_000_000_000, 1_000_000_000))
    monkeypatch.setattr(orch, "PROMPT_LOGS_DIR", tmp_path / "prompt_logs")
    uploaded = []
    monkeypatch.setattr(orch, "get_storage", lambda: SimpleNamespace(
        put_file=lambda run_id, key, data: uploaded.append((run_id, key))))

    def fake_run_doctor(*args, **kwargs):
        (run_logs / "doctor_model_review_ab12.json").write_text("{}")
        return _doctor_payload()

    monkeypatch.setattr(run_doctor_mod, "run_doctor", fake_run_doctor)
    o = _orchestrator(monkeypatch, tmp_path, db, "DOC_PL")
    monkeypatch.setattr(o, "_persist_outputs_to_storage", lambda files: None)

    _check(o)

    assert uploaded == [("DOC_PL", "prompt_logs/doctor_model_review_ab12.json")]


# --- the automatic repair, between the review and "complete" --------------------

REVIEWED = ["the first finding", "the second finding"]


def _reviewed_payload(lint="model_review"):
    findings = [{"lint": lint, "severity": "WARN", "message": message, "evidence": []} for message in REVIEWED]
    return {**_doctor_payload(), "findings": findings, "model_review": {"stage": "doctor_model_review", "cost": 0.5}}


def _doctor(review=_reviewed_payload):
    """A run_doctor whose model review costs 0.5."""
    def run_doctor(*args, model_review, review_caller, **kwargs):
        if not model_review:
            return _free_payload()
        review_caller.usage.add({"cost": 0.5})
        return review()
    return run_doctor


def _free_payload():
    return {**_doctor_payload(), "findings": [
        {"lint": "pipe_leaks", "severity": "INFO", "message": "seen on the corrected document", "evidence": []}]}


def _write_corrected(work_dir, uid):
    """What a repair leaves in its work directory."""
    from docx import Document

    tree = work_dir / "render000" / "document"
    tree.mkdir(parents=True)
    doc = Document()
    doc.add_paragraph("Corrected Medical College")
    doc.save(str(tree / f"{uid}_wcm.docx"))
    (tree / f"{uid}_render_warnings.json").write_text('{"of": "corrected"}')
    return tree / f"{uid}_wcm.docx"


def _changes(uid):
    return {"document_uid": uid, "document_changed": True, "entries": [], "operations": [{"op": "set_field"}],
            "findings": [{"id": "F1", "status": "fixed"}, {"id": "F2", "status": "open"}]}


def _with_repair(monkeypatch, tmp_path, db, run_id, repair):
    """An orchestrator whose stage 6 built a document, whose review found two
    defects and whose repair is ``repair(work_dir, check, usage)``."""
    from app.pipeline import orchestrator as orch
    from app.pipeline.run_repair import FirstRender

    monkeypatch.delenv("CVICHE_RUN_DOCTOR", raising=False)
    monkeypatch.delenv("CVICHE_DOCTOR_MODEL_REVIEW", raising=False)
    monkeypatch.delenv("CVICHE_TEAMS_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(run_doctor_mod, "run_doctor", _doctor())
    monkeypatch.setattr(orch, "repair_run", lambda first, paths, uid, source, report, usage, work_dir, check:
                        repair(work_dir, check, usage))
    document = _stage6_docx(tmp_path, run_id)
    document.with_name(f"{run_id}_render_warnings.json").write_text('{"of": "first"}')
    o = _orchestrator(monkeypatch, tmp_path, db, run_id)
    o._first_render = FirstRender(lambda **kwargs: "", Path("entries.json"), Path("template.docx"))
    o.persisted = []
    monkeypatch.setattr(o, "_persist_outputs_to_storage", o.persisted.extend)
    return o, document


def _text(document):
    from docx import Document

    return [p.text for p in Document(str(document)).paragraphs]


def _run_row(db, run_id):
    from app.models import Run

    db.expire_all()
    return db.query(Run).filter(Run.id == run_id).first()


def test_the_corrected_document_becomes_the_runs(monkeypatch, tmp_path, db):
    """The finished document, its report and its review copy are the corrected
    one's; staff keep the first document and the list of changes; all of it is
    in place, and paid for, before the run says complete."""
    from unified_pipeline.repair.auto_repair import RepairOutcome

    status_during = []

    def repair(work_dir, check, usage):
        check()
        assert not o.db.in_transaction()  # one held for minutes would read the run's row as it was
        usage.add({"cost": 0.25, "prompt_tokens": 7, "completion_tokens": 3})
        with db.get_bind().connect() as connection:
            status_during.append(connection.exec_driver_sql("select status from runs where id='REP_OK'").scalar())
        return RepairOutcome(_write_corrected(work_dir, "REP_OK"), frozenset({0}), _changes("REP_OK"))

    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_OK", repair)
    asyncio.run(o.execute())

    assert status_during == ["running"]
    run = _run_row(db, "REP_OK")
    assert run.status == "complete" and run.total_cost == 0.75
    assert _text(document) == ["Corrected Medical College"]
    assert _text(document.with_name("REP_OK_unrepaired.docx")) == ["Example Medical College"]
    assert "Corrected Medical College" in _text(document.with_name("REP_OK_wcm_review.docx"))
    assert json.loads(document.with_name("REP_OK_render_warnings.json").read_text()) == {"of": "corrected"}
    assert json.loads(document.with_name("REP_OK_repair_changes.json").read_text()) == _changes("REP_OK")

    report = json.loads((tmp_path / "outputs" / "stage_7_doctor" / "REP_OK_doctor.json").read_text())
    assert [f["message"] for f in report["findings"]] == ["seen on the corrected document", REVIEWED[1]]
    assert report["counts"] == {"ERROR": 0, "WARN": 1, "INFO": 1} and report["model_review"]["cost"] == 0.5
    assert (report["auto_repair"]["status"], report["auto_repair"]["fixed"], report["auto_repair"]["cost"]) == (
        "applied", 1, 0.25)

    listed = {Path(f).name for f in json.loads(_check_row(db, "REP_OK").output_files)}
    assert {"REP_OK_unrepaired.docx", "REP_OK_repair_changes.json", "REP_OK_doctor.json",
            "REP_OK_wcm_review.docx"} <= listed
    assert {str(document.with_name(f"REP_OK_{name}")) for name in (
        "wcm.docx", "unrepaired.docx", "render_warnings.json", "repair_changes.json")} <= set(o.persisted)
    assert not list((tmp_path / "outputs").glob(".repair_*"))
    row = _check_row(db, "REP_OK")
    assert (row.step_name, row.status, row.cost) == ("Check and Repair", "complete", 0.75)
    assert row.started_at and row.completed_at and row.duration_seconds is not None


def _raises(error):
    def repair(work_dir, check, usage):
        _write_corrected(work_dir, "ANY")
        usage.add({"cost": 0.25})
        raise error
    return repair


def _never_ends(work_dir, check, usage):
    import time

    usage.add({"cost": 0.25})
    while True:
        check()
        time.sleep(0.01)


@pytest.mark.parametrize("repair", [
    _raises(RuntimeError("stage 6 crashed")), _raises(LLMOutageError("down", 900)), _never_ends,
], ids=["crash", "outage", "timeout"])
def test_a_repair_that_fails_delivers_the_first_document(monkeypatch, tmp_path, db, repair):
    from app.pipeline import orchestrator as orch

    if repair is _never_ends:
        monkeypatch.setattr(orch, "REPAIR_TIMEOUT_S", 0.1)
    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_BAD", repair)
    before = document.read_bytes()
    asyncio.run(o.execute())

    run = _run_row(db, "REP_BAD")
    assert run.status == "complete" and run.total_cost == 0.75  # what it spent before it failed is counted
    assert document.read_bytes() == before
    assert not document.with_name("REP_BAD_unrepaired.docx").exists()
    assert json.loads(document.with_name("REP_BAD_repair_changes.json").read_text())["document_changed"] is False
    report = json.loads((tmp_path / "outputs" / "stage_7_doctor" / "REP_BAD_doctor.json").read_text())
    assert [f["message"] for f in report["findings"]] == REVIEWED and report["auto_repair"]["status"] == "failed"
    assert document.with_name("REP_BAD_wcm_review.docx").exists()
    row = _check_row(db, "REP_BAD")
    assert (row.status, row.cost, row.error_message) == ("complete", 0.75, None)
    assert not list((tmp_path / "outputs").glob(".repair_*"))


@pytest.mark.parametrize("found", [True, False])
def test_a_repair_with_nothing_to_change_leaves_the_document(monkeypatch, tmp_path, db, found):
    from unified_pipeline.repair.auto_repair import RepairOutcome

    changes = {**_changes("REP_NO"), "document_changed": False}
    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_NO", lambda *_:
                               RepairOutcome(None, frozenset(), changes) if found else None)
    before = document.read_bytes()
    asyncio.run(o.execute())

    assert _run_row(db, "REP_NO").status == "complete" and document.read_bytes() == before
    report = json.loads((tmp_path / "outputs" / "stage_7_doctor" / "REP_NO_doctor.json").read_text())
    assert [f["message"] for f in report["findings"]] == REVIEWED and report["auto_repair"]["status"] == "unchanged"


def test_a_cancel_during_the_repair_cancels_the_run(monkeypatch, tmp_path, db):
    from app.pipeline import orchestrator as orch

    cancelled = []
    monkeypatch.setattr(orch, "is_cancelled", lambda run_id: bool(cancelled))

    def repair(work_dir, check, usage):
        cancelled.append(True)
        check()

    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_CAN", repair)
    before = document.read_bytes()
    with contextlib.suppress(orch.CancelledException):
        asyncio.run(o.execute())

    assert _run_row(db, "REP_CAN").status == "cancelled" and document.read_bytes() == before


def test_a_review_that_outlasts_its_limit_leaves_the_free_checks(monkeypatch, tmp_path, db):
    """No review, so nothing to repair; the abandoned review writes no report."""
    import time

    from app.pipeline import orchestrator as orch

    repairs = []
    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_SLOW", lambda *_: repairs.append(1))
    monkeypatch.setattr(orch, "REVIEW_TIMEOUT_S", 0.05)
    monkeypatch.setattr(run_doctor_mod, "run_doctor", _doctor(lambda: (time.sleep(0.3), _reviewed_payload())[1]))
    asyncio.run(o.execute())

    run = _run_row(db, "REP_SLOW")
    assert run.status == "complete" and run.total_cost == 0.5 and not repairs
    report = json.loads((tmp_path / "outputs" / "stage_7_doctor" / "REP_SLOW_doctor.json").read_text())
    assert [f["message"] for f in report["findings"]] == ["seen on the corrected document"]


def test_a_cancel_stops_the_review_before_its_next_call(monkeypatch, tmp_path, db):
    from app.pipeline import orchestrator as orch

    cancelled = []
    monkeypatch.setattr(orch, "is_cancelled", lambda run_id: bool(cancelled))
    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_STOP", lambda *_: pytest.fail("repaired"))

    def run_doctor(*args, model_review, review_caller, **kwargs):
        cancelled.append(True)
        with pytest.raises(orch.CancelledException):
            review_caller.check()
        return _reviewed_payload()
    monkeypatch.setattr(run_doctor_mod, "run_doctor", run_doctor)
    with contextlib.suppress(orch.CancelledException):
        asyncio.run(o.execute())
    assert _run_row(db, "REP_STOP").status == "cancelled"


def test_a_corrected_document_that_cannot_be_put_in_place_is_not_reported(monkeypatch, tmp_path, db):
    from app.pipeline import run_repair
    from unified_pipeline.repair.auto_repair import RepairOutcome

    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_FULL", lambda work_dir, check, usage: RepairOutcome(
        _write_corrected(work_dir, "REP_FULL"), frozenset({0}), _changes("REP_FULL")))
    before = document.read_bytes()

    def disk_full(*args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(run_repair.shutil, "copy2", disk_full)
    asyncio.run(o.execute())

    assert _run_row(db, "REP_FULL").status == "complete" and document.read_bytes() == before
    assert json.loads(document.with_name("REP_FULL_repair_changes.json").read_text())["document_changed"] is False


def test_a_corrected_document_is_stored_even_when_its_report_cannot_be_written(monkeypatch, tmp_path, db):
    """Downloads come from storage: the first document there would not be the one in place."""
    from unified_pipeline.repair.auto_repair import RepairOutcome

    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_NOREP", lambda work_dir, check, usage: RepairOutcome(
        _write_corrected(work_dir, "REP_NOREP"), frozenset({0}), _changes("REP_NOREP")))

    def disk_full(payload):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(o, "_write_doctor_report", disk_full)
    asyncio.run(o.execute())

    assert _run_row(db, "REP_NOREP").status == "complete"
    assert _text(document) == ["Corrected Medical College"] and str(document) in o.persisted


def test_the_stage_timeout_does_not_fail_the_check_step(monkeypatch, tmp_path, db):
    import time

    from app.pipeline import orchestrator as orch

    monkeypatch.setattr(orch, "_get_stage_timeout_seconds", lambda: 0.01)
    o, _ = _with_repair(monkeypatch, tmp_path, db, "REP_LONG", lambda *_: time.sleep(0.1))
    asyncio.run(o.execute())
    assert _run_row(db, "REP_LONG").status == _check_row(db, "REP_LONG").status == "complete"


def test_the_corrected_document_is_put_in_place_last(monkeypatch, tmp_path):
    """A crash part way leaves the first document standing, not a corrected
    one beside the first one's sidecars."""
    from app.pipeline import run_repair

    work, finished = tmp_path / "work", tmp_path / "REP_ORDER_wcm.docx"
    work.mkdir()
    finished.write_bytes(b"first")
    for name in ("REP_ORDER_wcm.docx", "REP_ORDER_render_warnings.json", "REP_ORDER_z.json"):
        (work / name).write_text("{}")
    placed, replace = [], os.replace
    monkeypatch.setattr(run_repair.os, "replace", lambda a, b: (placed.append(Path(b).name), replace(a, b)))
    run_repair.install(work / "REP_ORDER_wcm.docx", finished, _changes("REP_ORDER"))
    assert placed[-1] == "REP_ORDER_wcm.docx" and "REP_ORDER_render_warnings.json" in placed


def test_a_cost_that_cannot_be_recorded_does_not_cost_the_report(monkeypatch, tmp_path, db):
    o, _ = _with_repair(monkeypatch, tmp_path, db, "REP_COST", lambda *_: None)
    monkeypatch.setattr(o, "_track_llm_cost", AsyncMock(side_effect=RuntimeError("row changed")))
    asyncio.run(o.execute())
    assert _run_row(db, "REP_COST").status == "complete"
    assert (tmp_path / "outputs" / "stage_7_doctor" / "REP_COST_doctor.json").exists()



def test_a_run_out_of_time_is_not_repaired(monkeypatch, tmp_path, db):
    """The repair may not run into the time at which the worker fails the run."""
    from app.pipeline import orchestrator as orch

    repairs = []
    o, _ = _with_repair(monkeypatch, tmp_path, db, "REP_LATE", lambda *_: repairs.append(1))
    review = o._review_document

    async def review_until_the_end():
        report = await review()
        o._finish_by = orch._now()
        return report
    monkeypatch.setattr(o, "_review_document", review_until_the_end)
    asyncio.run(o.execute())

    assert _run_row(db, "REP_LATE").status == "complete" and not repairs


def test_a_run_past_its_time_still_gets_the_free_checks(monkeypatch, tmp_path, db):
    from app.pipeline import orchestrator as orch

    monkeypatch.setattr(orch, "RUN_END_RESERVE_S", orch.RUN_TIMEOUT_S)
    o, _ = _with_repair(monkeypatch, tmp_path, db, "REP_PAST", lambda *_: None)
    asyncio.run(o.execute())

    report = json.loads((tmp_path / "outputs" / "stage_7_doctor" / "REP_PAST_doctor.json").read_text())
    assert [f["message"] for f in report["findings"]] == ["seen on the corrected document"]


def test_a_retried_runs_old_change_list_does_not_reach_the_doctor(monkeypatch, tmp_path, db):
    seen = []
    o, document = _with_repair(monkeypatch, tmp_path, db, "REP_OLD", lambda *_: None)
    old = document.with_name("REP_OLD_repair_changes.json")
    old.write_text(json.dumps(_changes("REP_OLD")))
    monkeypatch.setattr(run_doctor_mod, "run_doctor", lambda *a, **k:
                        seen.append(json.loads(old.read_text())["document_changed"]) or _reviewed_payload())
    asyncio.run(o.execute())
    assert seen == [False]


def test_the_repair_renders_with_the_runs_own_stage_6_call(monkeypatch, tmp_path):
    """Same options and source as the first render; only the files, the
    verbosity and the usage are the repair's."""
    from app.pipeline import run_repair

    rendered, usage = [], object()

    def repair_cv(inputs, findings, *, render, call, usage, work_dir, check):
        render(tmp_path / "in.json", tmp_path / "out.docx")
        return inputs, findings, call
    monkeypatch.setattr(run_repair, "repair_cv", repair_cv)
    first = run_repair.FirstRender(functools.partial(lambda **k: rendered.append(k), emit_comments=False),
                                   tmp_path / "5d.json", tmp_path / "template.docx")
    inputs, findings, call = run_repair.repair_run(
        first, {"6": tmp_path / "X_wcm.docx", "2": tmp_path / "2.json", "4.5": tmp_path / "45.json"}, "X",
        tmp_path / "cv.docx", {"findings": [1]}, usage, tmp_path, lambda: None)

    assert rendered == [{"emit_comments": False, "input_path": str(tmp_path / "in.json"), "verbose": False,
                         "output_path": str(tmp_path / "out.docx"), "llm_usage": usage}]
    assert (inputs.entries_json, inputs.document.name, inputs.source_docx.name) == (
        tmp_path / "5d.json", "X_wcm.docx", "cv.docx")
    assert findings == [1] and call is run_repair.call_llm
