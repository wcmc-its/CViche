"""Authorization matrix for the steps.py endpoints (#780 review r3965862896#3):
owner / non-owner / admin / staff (read-only) / unauthenticated, for /step/{n}, /data/{f},
/prompt-logs and /json/{f} -- plus the non-admin .json preview/data gate.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import object_session

import app.services.artifact_service as artifact_service_mod
from app.auth import COOKIE_NAME, create_session_cookie
from app.models import Run, Step, User
from app.pipeline.step_registry import CHECK_STAGE_ID


def _user_and_run(db, role="user", suffix=""):
    user = User(email=f"authz{suffix}@example.com", display_name="T", role=role)
    db.add(user)
    db.commit()
    db.refresh(user)
    run = Run(id=f"az{suffix or '1'}", user_id=user.id, status="complete",
              filename="cv.docx", file_type="docx")
    db.add(run)
    db.commit()
    return user, run


def _auth(client, user):
    client.cookies.set(COOKIE_NAME, create_session_cookie(user, object_session(user)))


class _EmptyStorage:
    """Never has the file -- forces every route onto the local-filesystem path."""

    def exists(self, run_id, key):
        return False

    def get_download_url(self, run_id, key, download_name=None):
        return None

    def get_file(self, run_id, key):
        raise FileNotFoundError(key)

    def list_files(self, run_id, prefix):
        return []


def _seed_local_file(monkeypatch, tmp_path, run_id, filename, content=b"data"):
    monkeypatch.setattr(artifact_service_mod, "_WEB_OUTPUTS_ROOT", tmp_path / "outputs")
    monkeypatch.setattr(artifact_service_mod, "_PIPELINE_OUTPUTS_ROOT", tmp_path / "pipeline_outputs")
    run_dir = tmp_path / "outputs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / filename).write_bytes(content)


class TestStepDetailAuthorization:
    def test_owner_gets_200(self, client, db, seed_simple_mode):
        user, run = _user_and_run(db, suffix="-step-owner")
        db.add(Step(run_id=run.id, step_number=1, stage_id="1a", step_name="Hierarchy",
                    status="complete"))
        db.commit()
        _auth(client, user)
        resp = client.get(f"/api/run/{run.id}/step/1")
        assert resp.status_code == 200

    def test_non_owner_gets_403(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-step-o")
        other, _ = _user_and_run(db, suffix="-step-other")
        _auth(client, other)
        resp = client.get(f"/api/run/{run.id}/step/1")
        assert resp.status_code == 403

    def test_admin_gets_200(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-step-a-owner")
        admin, _ = _user_and_run(db, role="admin", suffix="-step-admin")
        db.add(Step(run_id=run.id, step_number=1, stage_id="1a", step_name="Hierarchy",
                    status="complete"))
        db.commit()
        _auth(client, admin)
        resp = client.get(f"/api/run/{run.id}/step/1")
        assert resp.status_code == 200

    def test_staff_gets_200_on_another_users_run(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-step-s-owner")
        staff, _ = _user_and_run(db, role="staff", suffix="-step-staff")
        db.add(Step(run_id=run.id, step_number=1, stage_id="1a", step_name="Hierarchy",
                    status="complete"))
        db.commit()
        _auth(client, staff)
        resp = client.get(f"/api/run/{run.id}/step/1")
        assert resp.status_code == 200

    def test_unauthenticated_gets_401(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-step-u")
        resp = client.get(f"/api/run/{run.id}/step/1")
        assert resp.status_code == 401

    @pytest.mark.parametrize("role, expected", [("admin", 0.42), ("user", None), ("staff", None)])
    def test_step_cost_is_admin_only(self, client, db, seed_simple_mode, role, expected):
        """#1111: the owner sees a step's cost only when they are an admin --
        staff's elevated read access does not extend to cost."""
        user, run = _user_and_run(db, role=role, suffix=f"-step-cost-{role}")
        db.add(Step(run_id=run.id, step_number=1, stage_id="1a", step_name="Hierarchy",
                    status="complete", cost=0.42))
        db.commit()
        _auth(client, user)
        resp = client.get(f"/api/run/{run.id}/step/1")
        assert resp.status_code == 200
        assert resp.json()["cost_usd"] == expected


class TestStepDetailPreview:
    def test_absolute_output_path_still_gets_200_and_a_preview(
            self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        """The orchestrator stores absolute paths in Step.output_files (every
        completed prod step checked, 2026-09-28). The preview must resolve the
        basename, not 400 the whole step-detail request on the leading "/"."""
        user, run = _user_and_run(db, suffix="-step-abs")
        _seed_local_file(monkeypatch, tmp_path, run.id, "cv_entries.json",
                         content=json.dumps({"entries": [{"text": "x"}]}).encode())
        db.add(Step(run_id=run.id, step_number=3, stage_id="2", step_name="Entries",
                    status="complete", output_files=json.dumps(
                        ["/app/src/unified_pipeline/outputs/stage_2_entry_extraction/cv_entries.json"])))
        db.commit()
        _auth(client, user)
        resp = client.get(f"/api/run/{run.id}/step/3")
        assert resp.status_code == 200, resp.text
        assert resp.json()["output_preview"] is not None

    @pytest.mark.parametrize("role, previewed", [("user", False), ("staff", True)])
    def test_only_staff_get_the_check_steps_preview(
            self, client, db, seed_simple_mode, monkeypatch, tmp_path, role, previewed):
        """Its first file lists what the repair changed, which the owner never sees."""
        user, run = _user_and_run(db, role=role, suffix=f"-step-check-{role}")
        _seed_local_file(monkeypatch, tmp_path, run.id, "cv_repair_changes.json",
                         content=json.dumps({"entries": [{"text": "x"}]}).encode())
        db.add(Step(run_id=run.id, step_number=13, stage_id=CHECK_STAGE_ID, step_name="Check",
                    status="complete", output_files=json.dumps(["/o/cv_repair_changes.json"])))
        db.commit()
        _auth(client, user)
        resp = client.get(f"/api/run/{run.id}/step/13")
        assert resp.status_code == 200
        assert (resp.json()["output_preview"] is not None) == previewed


class TestDataFileAuthorization:
    def test_owner_gets_200(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        user, run = _user_and_run(db, suffix="-data-owner")
        _auth(client, user)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "cv.docx")
        resp = client.get(f"/api/run/{run.id}/data/cv.docx")
        assert resp.status_code == 200

    def test_non_owner_gets_403(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        _, run = _user_and_run(db, suffix="-data-o")
        other, _ = _user_and_run(db, suffix="-data-other")
        _auth(client, other)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "cv.docx")
        resp = client.get(f"/api/run/{run.id}/data/cv.docx")
        assert resp.status_code == 403

    def test_admin_gets_200(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        _, run = _user_and_run(db, suffix="-data-a-owner")
        admin, _ = _user_and_run(db, role="admin", suffix="-data-admin")
        _auth(client, admin)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "cv.docx")
        resp = client.get(f"/api/run/{run.id}/data/cv.docx")
        assert resp.status_code == 200

    def test_staff_gets_200_on_another_users_run(
        self, client, db, seed_simple_mode, monkeypatch, tmp_path
    ):
        _, run = _user_and_run(db, suffix="-data-s-owner")
        staff, _ = _user_and_run(db, role="staff", suffix="-data-staff")
        _auth(client, staff)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "cv.docx")
        resp = client.get(f"/api/run/{run.id}/data/cv.docx")
        assert resp.status_code == 200

    def test_staff_json_data_not_forbidden(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        """Staff see stage JSON on any run -- the same gate the non-admin owner
        tests above hit, opened by can_view_all_runs."""
        _, run = _user_and_run(db, suffix="-data-json-s-owner")
        staff, _ = _user_and_run(db, role="staff", suffix="-data-json-staff")
        _auth(client, staff)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "stage1a.json", b"{}")
        resp = client.get(f"/api/run/{run.id}/data/stage1a.json")
        assert resp.status_code == 200

    def test_unauthenticated_gets_401(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-data-u")
        resp = client.get(f"/api/run/{run.id}/data/cv.docx")
        assert resp.status_code == 401

    def test_non_admin_json_data_forbidden(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        """r3965862896#3: non-admin users cannot access stage JSON, download
        or preview, even as the run owner."""
        user, run = _user_and_run(db, suffix="-data-json-owner")
        _auth(client, user)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "stage1a.json", b"{}")
        resp = client.get(f"/api/run/{run.id}/data/stage1a.json")
        assert resp.status_code == 403

    def test_owner_can_download_the_review_copy(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        """#1591: the run owner gets the review copy, like the finished document."""
        user, run = _user_and_run(db, suffix="-data-review-owner")
        _auth(client, user)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "DOC_wcm_review.docx")
        resp = client.get(f"/api/run/{run.id}/data/DOC_wcm_review.docx")
        assert resp.status_code == 200

    def test_non_owner_member_cannot_download_the_review_copy(
        self, client, db, seed_simple_mode, monkeypatch, tmp_path
    ):
        """#1591: opening the review copy to owners goes through check_run_access,
        so another member still cannot read it."""
        _, run = _user_and_run(db, suffix="-data-review-o2")
        other, _ = _user_and_run(db, suffix="-data-review-other")
        _auth(client, other)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "DOC_wcm_review.docx")
        resp = client.get(f"/api/run/{run.id}/data/DOC_wcm_review.docx")
        assert resp.status_code == 403

    def test_staff_can_download_the_review_copy(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        _, run = _user_and_run(db, suffix="-data-review-s-owner")
        staff, _ = _user_and_run(db, role="staff", suffix="-data-review-staff")
        _auth(client, staff)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "DOC_wcm_review.docx")
        resp = client.get(f"/api/run/{run.id}/data/DOC_wcm_review.docx")
        assert resp.status_code == 200

    @pytest.mark.parametrize("role, status", [("member", 403), ("staff", 200)])
    def test_only_staff_can_download_the_document_before_its_repair(
        self, client, db, seed_simple_mode, monkeypatch, tmp_path, role, status
    ):
        user, run = _user_and_run(db, role=role, suffix=f"-data-unrepaired-{role}")
        _auth(client, user)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "DOC_unrepaired.docx")
        for name in ("DOC_unrepaired.docx", "DOC_unrepaired.docx/", "DOC_unrepaired.docx%2F", "x/DOC_unrepaired.docx/%2E"):
            assert client.get(f"/api/run/{run.id}/data/{name}").status_code == status, name

    def test_non_admin_json_preview_forbidden(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        user, run = _user_and_run(db, suffix="-data-json-prev")
        _auth(client, user)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "stage1a.json", b"{}")
        resp = client.get(f"/api/run/{run.id}/data/stage1a.json", params={"preview": "true"})
        assert resp.status_code == 403

    def test_non_admin_uppercase_json_data_forbidden(
        self, client, db, seed_simple_mode, monkeypatch, tmp_path
    ):
        """r3965801468, wire-level: a mutation check (restoring
        `Path(filename).name.endswith(".json")` at the admin gate) leaves
        FOO.JSON ungated for a non-admin owner -- this must go red under
        that mutant."""
        user, run = _user_and_run(db, suffix="-data-json-upper")
        _auth(client, user)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "STAGE1A.JSON", b"{}")
        resp = client.get(f"/api/run/{run.id}/data/STAGE1A.JSON")
        assert resp.status_code == 403

    def test_non_admin_uppercase_json_preview_forbidden(
        self, client, db, seed_simple_mode, monkeypatch, tmp_path
    ):
        user, run = _user_and_run(db, suffix="-data-json-upper-prev")
        _auth(client, user)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "STAGE1A.JSON", b"{}")
        resp = client.get(f"/api/run/{run.id}/data/STAGE1A.JSON", params={"preview": "true"})
        assert resp.status_code == 403

    def test_admin_uppercase_json_data_not_forbidden(
        self, client, db, seed_simple_mode, monkeypatch, tmp_path
    ):
        """The same FOO.JSON name is not blocked for an admin -- proves the
        403 above is the JSON gate, not a generic filename problem."""
        _, run = _user_and_run(db, suffix="-data-json-upper-owner")
        admin, _ = _user_and_run(db, role="admin", suffix="-data-json-upper-admin")
        _auth(client, admin)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "STAGE1A.JSON", b"{}")
        resp = client.get(f"/api/run/{run.id}/data/STAGE1A.JSON")
        assert resp.status_code != 403


class TestJsonContentAuthorization:
    """/json/{f} is require_admin -- only role=='admin' ever reaches 200; a
    non-admin owner is blocked before check_run_access even runs."""

    def test_non_admin_owner_gets_403(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        user, run = _user_and_run(db, suffix="-json-owner")
        _auth(client, user)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "stage1a.json", b'{"x": 1}')
        resp = client.get(f"/api/run/{run.id}/json/stage1a.json")
        assert resp.status_code == 403

    def test_admin_gets_200(self, client, db, seed_simple_mode, monkeypatch, tmp_path):
        _, run = _user_and_run(db, suffix="-json-a-owner")
        admin, _ = _user_and_run(db, role="admin", suffix="-json-admin")
        _auth(client, admin)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "stage1a.json", b'{"x": 1}')
        resp = client.get(f"/api/run/{run.id}/json/stage1a.json")
        assert resp.status_code == 200

    def test_staff_gets_200_on_another_users_run(
        self, client, db, seed_simple_mode, monkeypatch, tmp_path
    ):
        _, run = _user_and_run(db, suffix="-json-s-owner")
        staff, _ = _user_and_run(db, role="staff", suffix="-json-staff")
        _auth(client, staff)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "stage1a.json", b'{"x": 1}')
        resp = client.get(f"/api/run/{run.id}/json/stage1a.json")
        assert resp.status_code == 200

    def test_malformed_local_json_returns_500_and_logs_warning(
        self, client, db, seed_simple_mode, monkeypatch, tmp_path, caplog
    ):
        """r3965796995/get_json_content: the local-branch read must narrow
        its except and log, not swallow silently -- a mutation check
        (restoring `except Exception: raise internal_error(...)` with no log)
        leaves this warning missing while the 500 stays the same, so this
        must check caplog, not just the status code."""
        admin, run = _user_and_run(db, role="admin", suffix="-json-malformed")
        _auth(client, admin)
        monkeypatch.setattr("app.api.steps.get_storage", lambda: _EmptyStorage())
        _seed_local_file(monkeypatch, tmp_path, run.id, "broken.json", b"{not valid json")

        with caplog.at_level(logging.WARNING):
            resp = client.get(f"/api/run/{run.id}/json/broken.json")

        assert resp.status_code == 500
        assert any("JSON viewer read failed" in r.getMessage() for r in caplog.records)

    def test_unauthenticated_gets_401(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-json-u")
        resp = client.get(f"/api/run/{run.id}/json/stage1a.json")
        assert resp.status_code == 401


class TestPromptLogsAuthorization:
    def test_owner_gets_200(self, client, db, seed_simple_mode):
        user, run = _user_and_run(db, suffix="-pl-owner")
        _auth(client, user)
        resp = client.get(f"/api/run/{run.id}/prompt-logs")
        assert resp.status_code == 200

    def test_non_owner_gets_403(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-pl-o")
        other, _ = _user_and_run(db, suffix="-pl-other")
        _auth(client, other)
        resp = client.get(f"/api/run/{run.id}/prompt-logs")
        assert resp.status_code == 403

    def test_admin_gets_200(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-pl-a-owner")
        admin, _ = _user_and_run(db, role="admin", suffix="-pl-admin")
        _auth(client, admin)
        resp = client.get(f"/api/run/{run.id}/prompt-logs")
        assert resp.status_code == 200

    def test_staff_gets_200_on_another_users_run(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-pl-s-owner")
        staff, _ = _user_and_run(db, role="staff", suffix="-pl-staff")
        _auth(client, staff)
        resp = client.get(f"/api/run/{run.id}/prompt-logs")
        assert resp.status_code == 200

    @pytest.mark.parametrize("role, listed", [("user", 0), ("staff", 1)])
    def test_only_staff_read_the_check_steps_prompts(
            self, client, db, seed_simple_mode, monkeypatch, role, listed):
        """They quote the review's findings, which the owner never sees (#1589)."""
        user, run = _user_and_run(db, role=role, suffix=f"-pl-check-{role}")
        run.started_at = datetime(2026, 1, 1)
        db.add(Step(run_id=run.id, step_number=13, stage_id=CHECK_STAGE_ID, step_name="Check", status="complete"))
        db.commit()
        _auth(client, user)
        key = "prompt_logs/2026-01-01_00-00-00_auto_repair_0123456789ab.txt"
        monkeypatch.setattr("app.api.steps.get_storage", lambda: SimpleNamespace(
            list_files=lambda run_id, prefix: [key], get_file=lambda run_id, key: b"the prompt"))

        body = client.get(f"/api/run/{run.id}/prompt-logs", params={"step": 13}).json()

        assert len(body["logs"]) == listed
        assert ("message" in body) == (not listed)

    def test_unauthenticated_gets_401(self, client, db, seed_simple_mode):
        _, run = _user_and_run(db, suffix="-pl-u")
        resp = client.get(f"/api/run/{run.id}/prompt-logs")
        assert resp.status_code == 401


class TestPromptLogsBounds:
    """r3965818983: unbounded prompt-log count -- limit/offset now bound and
    page the file listing."""

    def _seed_run_with_logs(self, db, monkeypatch, suffix, n):
        user, run = _user_and_run(db, suffix=suffix)
        db.add(Step(run_id=run.id, step_number=1, stage_id="3a", step_name="Taxonomy",
                    status="complete"))
        db.commit()
        filenames = [f"2026-01-0{min(i, 9)}_00-00-{i:02d}_stage_3a_{i:012x}.txt" for i in range(n)]
        files = {f"prompt_logs/{name}": b"content" for name in filenames}

        class _Storage:
            def exists(self, run_id, key):
                return False

            def get_download_url(self, run_id, key, download_name=None):
                return None

            def list_files(self, run_id, prefix):
                return list(files.keys())

            def get_file(self, run_id, key):
                return files[key]

        monkeypatch.setattr("app.api.steps.get_storage", lambda: _Storage())
        return user, run

    def test_default_limit_caps_response_and_reports_total(self, client, db, seed_simple_mode, monkeypatch):
        user, run = self._seed_run_with_logs(db, monkeypatch, "-pl-bounds", 60)
        _auth(client, user)
        resp = client.get(f"/api/run/{run.id}/prompt-logs")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["logs"]) == 50  # default limit
        assert body["total"] == 60
        assert body["truncated"] is True

    def test_limit_and_offset_page_through(self, client, db, seed_simple_mode, monkeypatch):
        user, run = self._seed_run_with_logs(db, monkeypatch, "-pl-page", 10)
        _auth(client, user)
        resp = client.get(f"/api/run/{run.id}/prompt-logs", params={"limit": 5, "offset": 5})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["logs"]) == 5
        assert body["total"] == 10
        assert body["truncated"] is False

    def test_limit_over_max_is_rejected(self, client, db, seed_simple_mode, monkeypatch):
        user, run = self._seed_run_with_logs(db, monkeypatch, "-pl-overmax", 1)
        _auth(client, user)
        resp = client.get(f"/api/run/{run.id}/prompt-logs", params={"limit": 500})
        assert resp.status_code == 422
