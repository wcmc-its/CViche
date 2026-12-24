"""Tests for the service layer (ARCH-01 through ARCH-06 regression)."""
import json
import os
import sys
from pathlib import Path

os.environ.setdefault("CVICHE_SESSION_SECRET", "test-secret-not-for-production")
# get_estimated_run_cost imports unified_pipeline lazily and silently falls back
# to a flat per-token rate when it can't; put src/ on the path so the cost tests
# exercise the real model whether this file runs alone or in the full suite.
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / "src"))

import logging
import threading
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.errors import bad_request, forbidden, not_found, validation_error
from app.models import Run, Step, User
from app.services import run_service
from app.services.config_service import (
    BASE_OVERHEAD_SECONDS,
    LOGIN_RATE_LIMIT_MAX,
    LOGIN_RATE_LIMIT_WINDOW,
    MAX_UPLOAD_SIZE,
    SESSION_TTL,
    TIME_PER_1K_TOKENS,
    get_cost_per_1k_tokens,
    get_estimated_run_cost,
)
from app.services.run_service import (
    ClaimResult,
    check_run_access,
    claim_queued,
    flip_to_queued,
    mark_failed,
    revert_queued,
)
from app.services.user_service import provision_user


class TestCheckRunAccess:
    """ARCH-02: check_run_access defined once and working correctly."""

    def test_returns_run_when_owner(self, db):
        user = User(email="owner@example.com", display_name="Owner", role="user", auth_method="simple")
        db.add(user)
        db.commit()
        db.refresh(user)
        run = Run(id="ABC123", filename="cv.docx", file_type="docx", status="created", user_id=user.id)
        db.add(run)
        db.commit()

        result = check_run_access("ABC123", user, db)
        assert result.id == "ABC123"

    def test_returns_run_when_admin(self, db):
        owner = User(email="owner@example.com", display_name="Owner", role="user", auth_method="simple")
        admin = User(email="admin@example.com", display_name="Admin", role="admin", auth_method="simple")
        db.add_all([owner, admin])
        db.commit()
        db.refresh(owner)
        db.refresh(admin)
        run = Run(id="ABC123", filename="cv.docx", file_type="docx", status="created", user_id=owner.id)
        db.add(run)
        db.commit()

        result = check_run_access("ABC123", admin, db)
        assert result.id == "ABC123"

    def test_raises_404_when_not_found(self, db):
        user = User(email="user@example.com", display_name="User", role="user", auth_method="simple")
        db.add(user)
        db.commit()
        db.refresh(user)

        with pytest.raises(HTTPException) as exc_info:
            check_run_access("NONEXISTENT", user, db)
        assert exc_info.value.status_code == 404
        assert exc_info.value.detail["error"] == "not_found"

    def test_raises_403_when_not_owner(self, db):
        owner = User(email="owner@example.com", display_name="Owner", role="user", auth_method="simple")
        other = User(email="other@example.com", display_name="Other", role="user", auth_method="simple")
        db.add_all([owner, other])
        db.commit()
        db.refresh(owner)
        db.refresh(other)
        run = Run(id="ABC123", filename="cv.docx", file_type="docx", status="created", user_id=owner.id)
        db.add(run)
        db.commit()

        with pytest.raises(HTTPException) as exc_info:
            check_run_access("ABC123", other, db)
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["error"] == "forbidden"

    def test_denies_unowned_run_to_non_admin(self, db):
        """Runs with user_id=None fail closed: a non-admin is denied (issue #112)."""
        user = User(email="user@example.com", display_name="User", role="user", auth_method="simple")
        db.add(user)
        db.commit()
        db.refresh(user)
        run = Run(id="ABC123", filename="cv.docx", file_type="docx", status="created", user_id=None)
        db.add(run)
        db.commit()

        with pytest.raises(HTTPException) as exc_info:
            check_run_access("ABC123", user, db)
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["error"] == "forbidden"

    def test_allows_unowned_run_to_admin(self, db):
        """Admins may still access an unowned run."""
        admin = User(email="admin@example.com", display_name="Admin", role="admin", auth_method="simple")
        db.add(admin)
        db.commit()
        db.refresh(admin)
        run = Run(id="ABC123", filename="cv.docx", file_type="docx", status="created", user_id=None)
        db.add(run)
        db.commit()

        result = check_run_access("ABC123", admin, db)
        assert result.id == "ABC123"


SEEDED_QUEUE_AT = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


class TestQueueRunTransitions:
    """#701: claim_queued / mark_failed / flip_to_queued / revert_queued --
    the named DB-state transitions shared by the queue producer
    (app/api/runs.py's _dispatch_queue), the queue worker and the queued-run
    reconciler, replacing each hand-writing its own conditional UPDATE with
    inline status literals (CODING STANDARDS section 1.5)."""

    @pytest.fixture(autouse=True)
    def _own_session_talks_to_test_db(self, monkeypatch):
        # claim_queued/mark_failed open their own short session (mirroring the
        # pre-existing worker._claim/_mark_failed pattern this replaces), so it
        # must be pointed at the shared in-memory test DB -- the same fix
        # test_worker.py's `wired` fixture applies for worker.SessionLocal.
        from tests.conftest import TestingSessionLocal
        monkeypatch.setattr(run_service, "SessionLocal", TestingSessionLocal)

    def _seed_run(self, db, **overrides):
        defaults = dict(id="QRT001", filename="cv.docx", file_type="docx",
                         status="queued", resume_from_step=None)
        defaults.update(overrides)
        run = Run(**defaults)
        db.add(run)
        db.commit()
        return run

    def _reload(self, db, run_id="QRT001"):
        db.expire_all()
        return db.query(Run).filter(Run.id == run_id).one()

    def test_mark_failed_puts_the_step_a_dead_run_was_on_in_error(self, db):
        """The running one; the last when all were complete (its document was being checked)."""
        for run_id, statuses, want in (("QRT010", ["complete", "running", "pending"], ["complete", "error", "pending"]),
                                       ("QRT011", ["complete", "complete"], ["complete", "error"])):
            self._seed_run(db, id=run_id, status="running")
            db.add_all([Step(run_id=run_id, step_number=n, step_name=str(n), status=status)
                        for n, status in enumerate(statuses, 1)])
            db.commit()
            assert mark_failed(run_id, "gone", from_statuses=("running",)) == 1
            db.expire_all()
            rows = db.query(Step).filter(Step.run_id == run_id).order_by(Step.step_number)
            assert [step.status for step in rows] == want

    # --- claim_queued ---

    def test_claim_queued_wins_and_returns_resume_from_step(self, db):
        self._seed_run(db, resume_from_step=3)
        result = claim_queued("QRT001")
        assert result == ClaimResult(won=True, status="running", file_type="docx", resume_from_step=3)
        assert self._reload(db).status == "running"

    def test_claim_queued_loses_when_not_queued(self, db):
        self._seed_run(db, status="running")
        result = claim_queued("QRT001")
        assert result.won is False
        assert result.status == "running"

    def test_claim_queued_records_the_executing_image_tag(self, db, monkeypatch):
        """The tag is stamped at the claim (the worker's image), not at upload."""
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "dev-1.2026-01-01.00.00.00.abcd1234")
        self._seed_run(db)
        claim_queued("QRT001")
        assert self._reload(db).image_tag == "dev-1.2026-01-01.00.00.00.abcd1234"

    def test_claim_queued_with_no_image_tag_records_null_and_still_wins(self, db, monkeypatch):
        monkeypatch.delenv("CVICHE_IMAGE_TAG", raising=False)
        self._seed_run(db, image_tag="stale-tag")
        assert claim_queued("QRT001").won is True
        assert self._reload(db).image_tag is None

    def test_empty_image_tag_env_is_treated_as_unset(self, monkeypatch):
        """A Dockerfile built without --build-arg bakes in an empty ENV."""
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "")
        assert run_service.current_image_tag() is None

    def test_whitespace_image_tag_env_is_treated_as_unset(self, monkeypatch):
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "   ")
        assert run_service.current_image_tag() is None

    def test_claim_run_as_running_records_the_image_tag(self, db, monkeypatch):
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "dev-2.tag")
        self._seed_run(db, status="created")
        assert run_service.claim_run_as_running(db, "QRT001", Run.status == "created") is True
        db.commit()
        run = self._reload(db)
        assert run.image_tag == "dev-2.tag"
        assert json.loads(run.image_tag_history) == ["dev-2.tag"]

    def test_claim_queued_starts_the_image_history(self, db, monkeypatch):
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "dev-1.tag")
        self._seed_run(db)
        claim_queued("QRT001")
        assert json.loads(self._reload(db).image_tag_history) == ["dev-1.tag"]

    def test_claim_on_a_new_image_appends_to_the_history(self, db, monkeypatch):
        """A run split across a deploy keeps both images, oldest first."""
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "dev-2.tag")
        self._seed_run(db, image_tag="dev-1.tag", image_tag_history=json.dumps(["dev-1.tag"]))
        claim_queued("QRT001")
        run = self._reload(db)
        assert run.image_tag == "dev-2.tag"
        assert json.loads(run.image_tag_history) == ["dev-1.tag", "dev-2.tag"]

    def test_claim_on_the_same_image_does_not_repeat_it(self, db, monkeypatch):
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "dev-1.tag")
        self._seed_run(db, status="failed", image_tag_history=json.dumps(["dev-1.tag"]))
        assert run_service.claim_run_as_running(db, "QRT001", Run.status == "failed") is True
        db.commit()
        assert json.loads(self._reload(db).image_tag_history) == ["dev-1.tag"]

    def test_untagged_image_leaves_the_history_alone(self, db, monkeypatch):
        monkeypatch.delenv("CVICHE_IMAGE_TAG", raising=False)
        self._seed_run(db, image_tag_history=json.dumps(["dev-1.tag"]))
        assert claim_queued("QRT001").won is True
        assert json.loads(self._reload(db).image_tag_history) == ["dev-1.tag"]

    def test_lost_claim_does_not_touch_the_history(self, db, monkeypatch):
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "dev-2.tag")
        self._seed_run(db, status="running", image_tag_history=json.dumps(["dev-1.tag"]))
        assert claim_queued("QRT001").won is False
        assert run_service.claim_run_as_running(db, "QRT001", Run.status == "created") is False
        db.commit()
        assert json.loads(self._reload(db).image_tag_history) == ["dev-1.tag"]

    def test_corrupt_history_is_restarted_not_fatal(self, db, monkeypatch, caplog):
        monkeypatch.setenv("CVICHE_IMAGE_TAG", "dev-2.tag")
        self._seed_run(db, image_tag_history="{not json")
        assert claim_queued("QRT001").won is True
        assert json.loads(self._reload(db).image_tag_history) == ["dev-2.tag"]
        assert "unreadable image_tag_history" in caplog.text

    @pytest.mark.parametrize("raw", ['{"a": 1}', '["ok", 3]'])
    def test_parse_image_tag_history_rejects_a_non_list_of_tags(self, raw):
        with pytest.raises(ValueError):
            run_service.parse_image_tag_history(raw)

    def test_parse_image_tag_history_reads_null_as_empty(self):
        assert run_service.parse_image_tag_history(None) == []

    def test_claim_queued_reports_none_for_an_unknown_run(self, db):
        result = claim_queued("NOSUCH")
        assert result == ClaimResult(won=False, status=None, file_type=None, resume_from_step=None)

    def test_claim_queued_clears_stale_error_and_completed_fields(self, db):
        """A run being re-claimed can still carry a previous attempt's
        error_message/completed_at; the claim clears both."""
        self._seed_run(db, error_message="boom", completed_at=SEEDED_QUEUE_AT)
        claim_queued("QRT001")
        row = self._reload(db)
        assert row.error_message is None
        assert row.completed_at is None

    # --- mark_failed ---

    def test_mark_failed_transitions_and_errors_running_steps(self, db):
        self._seed_run(db, status="running")
        db.add(Step(run_id="QRT001", step_number=1, step_name="s1", status="running"))
        db.add(Step(run_id="QRT001", step_number=2, step_name="s2", status="complete"))
        db.commit()

        rowcount = mark_failed("QRT001", "worker crashed", from_statuses=("running",))

        assert rowcount == 1
        row = self._reload(db)
        assert row.status == "failed"
        assert row.error_message == "worker crashed"
        assert row.completed_at is not None
        steps = {s.step_number: s.status for s in db.query(Step).filter(Step.run_id == "QRT001").all()}
        assert steps == {1: "error", 2: "complete"}, "only the still-running step is touched"

    def test_mark_failed_of_the_last_run_of_an_email_batch_sends_the_completion_email(self, db, monkeypatch):
        from app.models import RunBatch, User
        from app.services import batch_completion, mailer
        from tests.conftest import TestingSessionLocal
        monkeypatch.setattr(batch_completion, "SessionLocal", TestingSessionLocal)
        mails = []
        monkeypatch.setattr(mailer, "send", lambda mail: mails.append(mail) or True)
        user = User(email="pat@med.cornell.edu", display_name="Pat Example")
        db.add(user)
        db.commit()
        db.add(RunBatch(id="BATCHA", user_id=user.id, files_submitted=1, source="email"))
        db.commit()
        self._seed_run(db, status="running", batch_id="BATCHA")

        mark_failed("QRT001", "worker crashed", from_statuses=("running",))

        assert [m.subject for m in mails] == ["Your CV failed to process"]

    def test_mark_failed_is_a_noop_when_status_does_not_match(self, db):
        self._seed_run(db, status="complete")
        rowcount = mark_failed("QRT001", "too late", from_statuses=("running", "queued"))
        assert rowcount == 0
        assert self._reload(db).status == "complete"

    # --- flip_to_queued / revert_queued ---

    def test_flip_to_queued_sets_queued_at_and_resume_from_step(self, db):
        self._seed_run(db, status="failed", started_at=SEEDED_QUEUE_AT, resume_from_step=None)
        result = flip_to_queued(db, "QRT001", ("failed",), resume_from_step=5)
        assert result.flipped is True
        assert result.prior_status == "failed"
        row = self._reload(db)
        assert row.status == "queued"
        assert row.resume_from_step == 5
        assert row.queued_at is not None
        assert row.started_at == SEEDED_QUEUE_AT, "started_at is untouched by the flip -- only the claim re-stamps it"

    def test_flip_to_queued_nulls_resume_from_step_for_a_fresh_start(self, db):
        self._seed_run(db, status="created", resume_from_step=7)
        flip_to_queued(db, "QRT001", ("created", "paused"), resume_from_step=None)
        assert self._reload(db).resume_from_step is None

    def test_flip_to_queued_reports_already_queued_without_writing(self, db):
        self._seed_run(db, status="queued", resume_from_step=9)
        result = flip_to_queued(db, "QRT001", ("created", "paused"), resume_from_step=1)
        assert result.flipped is False
        assert result.prior_status == "queued"
        assert self._reload(db).resume_from_step == 9, "already-queued must not be overwritten by a second flip"

    def test_flip_to_queued_does_not_flip_a_disallowed_status(self, db):
        self._seed_run(db, status="running")
        result = flip_to_queued(db, "QRT001", ("created", "paused"))
        assert result.flipped is False
        assert result.prior_status == "running"
        assert self._reload(db).status == "running"

    def test_revert_queued_restores_prior_state(self, db):
        self._seed_run(db, status="failed", error_message="old error", started_at=SEEDED_QUEUE_AT)
        flip = flip_to_queued(db, "QRT001", ("failed",), resume_from_step=2)
        assert flip.flipped is True

        applied = revert_queued(db, "QRT001", flip)

        assert applied is True
        row = self._reload(db)
        assert row.status == "failed"
        assert row.error_message == "old error"
        assert row.queued_at is None

    def test_claim_queued_is_won_by_exactly_one_of_two_racing_workers(self, tmp_path, monkeypatch):
        """#701 worker.py point 5: this is claim_queued's own atomicity proof,
        moved here from test_worker.py's former worker._claim (removed --
        the worker now calls this function directly, section 1.5). Logic-layer
        proof only: SQLite serializes writers, so this shows exactly one of
        two concurrent conditional UPDATEs sees rowcount 1; InnoDB row locking
        is design §17 layer 2. A file-backed DB with per-thread connections
        (not the shared-connection StaticPool test fixture) so the two
        threads hold separate transactions; the busy timeout makes the loser
        wait, not raise."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from app.database import Base

        engine = create_engine(f"sqlite:///{tmp_path}/race.db", connect_args={"timeout": 5})
        Base.metadata.create_all(engine)
        RaceSession = sessionmaker(bind=engine)
        monkeypatch.setattr(run_service, "SessionLocal", RaceSession)
        with RaceSession() as s:
            s.add(Run(id="RACE01", filename="cv.docx", file_type="docx", status="queued"))
            s.commit()
        results, errors, start = [], [], threading.Barrier(2)

        def race():
            start.wait()
            try:
                results.append(claim_queued("RACE01").won)
            except Exception as e:  # a thread crash must fail the test, not shrink the list
                errors.append(e)

        threads = [threading.Thread(target=race) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert sorted(results) == [False, True]
        with RaceSession() as s:
            assert s.query(Run).filter(Run.id == "RACE01").one().status == "running"

    def test_revert_queued_is_a_noop_once_the_worker_has_claimed_it(self, db):
        """#701 runs.py point 1: a revert must never clobber a claim that
        landed between the flip and the revert -- the follow-up XADD can time
        out client-side after the server already applied it (probed)."""
        self._seed_run(db, status="failed")
        flip = flip_to_queued(db, "QRT001", ("failed",))
        assert flip.flipped is True
        claim_queued("QRT001")  # the worker wins the claim: queued -> running

        applied = revert_queued(db, "QRT001", flip)

        assert applied is False
        assert self._reload(db).status == "running", "the worker's claim must survive the revert"

    def test_flip_to_queued_runs_on_flip_before_its_single_commit(self, db):
        """B3: on_flip must run inside the SAME transaction as the flip --
        called before flip_to_queued's one db.commit(), not committed
        separately. A mutant that does commit -> on_flip -> a second commit
        still ends up in the same final DB state, so every other test here
        (which only asserts end state) passes it too; only counting commits
        and recording whether on_flip had already run at each commit catches
        it."""
        self._seed_run(db, status="failed")

        commit_count = 0
        on_flip_seen_at_commit = []
        flip_called = {"value": False}
        real_commit = db.commit

        def counting_commit():
            nonlocal commit_count
            commit_count += 1
            on_flip_seen_at_commit.append(flip_called["value"])
            return real_commit()

        def on_flip():
            flip_called["value"] = True
            return ()

        db.commit = counting_commit

        result = flip_to_queued(db, "QRT001", ("failed",), on_flip=on_flip)

        assert result.flipped is True
        assert commit_count == 1, "flip_to_queued must commit exactly once"
        assert on_flip_seen_at_commit == [True], "on_flip must run before the single commit"


class TestProvisionUser:
    """ARCH-03: provision_user handles both create and update."""

    def test_creates_new_user(self, db):
        user = provision_user(db, display_name="New User", auth_method="simple",
                              email="new@example.com", role="user")
        assert user.email == "new@example.com"
        assert user.display_name == "New User"
        assert user.auth_method == "simple"
        assert user.role == "user"
        assert user.id is not None

    def test_updates_existing_user(self, db):
        # Create initial user (simple auth -- email anchor)
        provision_user(db, display_name="Old Name", auth_method="simple",
                       email="existing@example.com", role="user")
        # Update by the same email
        user = provision_user(db, display_name="New Name", auth_method="simple",
                              email="existing@example.com", role="admin")
        assert user.display_name == "New Name"
        assert user.role == "admin"

    def test_preserves_role_when_none(self, db):
        """When role=None, existing user's role is preserved (SAML without ED)."""
        provision_user(db, display_name="Keep Role", auth_method="saml",
                       cwid="keep0001", role="admin")
        user = provision_user(db, display_name="Keep Role Updated", auth_method="saml",
                              cwid="keep0001", role=None)
        assert user.role == "admin"  # Preserved, not overwritten

    def test_new_user_defaults_to_user_role(self, db):
        """When role=None for a new user, defaults to 'user'."""
        user = provision_user(db, display_name="Default Role", auth_method="saml",
                              cwid="dfl0001", role=None)
        assert user.role == "user"

    def test_simple_auth_with_admin_role(self, db):
        user = provision_user(db, display_name="Admin", auth_method="simple",
                              email="admin@example.com", role="admin")
        assert user.role == "admin"
        assert user.auth_method == "simple"

    # --- CWID anchoring (#326) ---

    def test_saml_user_anchored_on_cwid(self, db):
        user = provision_user(db, display_name="SAML User", auth_method="saml",
                              cwid="abc1234", email="abc1234@med.cornell.edu", role="admin")
        assert user.cwid == "abc1234"
        assert user.role == "admin"
        assert user.auth_method == "saml"

    def test_saml_user_without_email(self, db):
        """Affiliate with no ED mail -- provisioned by cwid, email stays NULL."""
        user = provision_user(db, display_name="No Mail", auth_method="saml",
                              cwid="nom1001", email=None)
        assert user.cwid == "nom1001"
        assert user.email is None
        assert user.id is not None

    def test_saml_upsert_by_cwid_not_email(self, db):
        """Second login with the same cwid updates the same row even if email changed."""
        u1 = provision_user(db, display_name="V1", auth_method="saml",
                            cwid="dup2002", email="old@example.com")
        u2 = provision_user(db, display_name="V2", auth_method="saml",
                            cwid="dup2002", email="new@example.com")
        assert u1.id == u2.id
        assert u2.email == "new@example.com"

    def test_legacy_email_row_upgraded_in_place(self, db):
        """A pre-CWID row (email only) is adopted and its cwid set -- no duplicate."""
        legacy = provision_user(db, display_name="Legacy", auth_method="saml",
                                email="legacy@med.cornell.edu")
        assert legacy.cwid is None
        upgraded = provision_user(db, display_name="Legacy", auth_method="saml",
                                  cwid="legacy", email="legacy@med.cornell.edu")
        assert upgraded.id == legacy.id
        assert upgraded.cwid == "legacy"

    def test_survives_concurrent_insert(self, db):
        """#359: if a concurrent login inserts the row during our lookup->insert
        window, the losing request returns the existing user instead of raising
        IntegrityError. Rebased onto CWID anchoring: for SSO the constraint that
        fires is unique(cwid), so the recovery lookup must key on cwid. Uses two
        email-less affiliates -- which #326 now permits -- because that is the
        case an email-keyed recovery gets wrong.
        """
        from unittest.mock import patch

        from sqlalchemy.orm import Query

        # A second email-less SSO user, so recovering by email would be ambiguous.
        provision_user(db, display_name="Decoy", auth_method="saml",
                       cwid="decoy9009", email=None, role="user")
        winner = provision_user(db, display_name="Winner", auth_method="saml",
                                cwid="race3003", email=None, role="user")

        # Force our pre-insert lookup to miss the freshly-committed row so the
        # insert collides -- exactly the race in #359.
        with patch.object(Query, "first", return_value=None):
            loser = provision_user(db, display_name="Loser", auth_method="saml",
                                   cwid="race3003", email=None, role="user")

        assert loser.id == winner.id
        assert db.query(User).filter(User.cwid == "race3003").count() == 1

    def test_survives_concurrent_insert_simple_auth(self, db):
        """Same race on the simple-auth path, where there is no cwid and
        unique(email) is the constraint that fires."""
        from unittest.mock import patch

        from sqlalchemy.orm import Query

        winner = provision_user(db, display_name="Winner", auth_method="simple",
                                email="simple-race@example.com", role="user")

        with patch.object(Query, "first", return_value=None):
            loser = provision_user(db, display_name="Loser", auth_method="simple",
                                   email="simple-race@example.com", role="user")

        assert loser.id == winner.id
        assert db.query(User).filter(User.email == "simple-race@example.com").count() == 1


_USER_SERVICE_LOGGER = "app.services.user_service"
_PROVISIONING_EVENTS = ("USER_CREATED", "USER_IDENTITY_LINKED", "USER_EMAIL_UPDATED", "ROLE_CHANGED")


def _provisioning_events(caplog):
    """(event name, record) for every provisioning audit line caplog captured."""
    return [(r.getMessage(), r) for r in caplog.records if r.getMessage() in _PROVISIONING_EVENTS]


class TestProvisionUserAuditEvents:
    """#366: provisioning logs a structured audit event for each identity change
    it actually makes -- never for an unchanged re-login, never a raw email."""

    def test_new_user_logs_user_created(self, db, caplog):
        with caplog.at_level(logging.INFO, logger=_USER_SERVICE_LOGGER):
            caplog.clear()  # only this call's events, not setup's (logger level varies by suite order)
            user = provision_user(db, display_name="Fresh", auth_method="saml",
                                  cwid="aud0001", email="fresh@example.org", role="admin")
        [(name, rec)] = _provisioning_events(caplog)
        assert name == "USER_CREATED"
        assert (rec.user_id, rec.cwid, rec.auth_method, rec.role) == (user.id, "aud0001", "saml", "admin")
        assert rec.source == "provisioning"
        assert rec.has_email is True

    def test_unchanged_relogin_logs_nothing(self, db, caplog):
        provision_user(db, display_name="Same", auth_method="saml",
                       cwid="aud0002", email="same@example.org", role="user")
        with caplog.at_level(logging.INFO, logger=_USER_SERVICE_LOGGER):
            caplog.clear()  # only this call's events, not setup's (logger level varies by suite order)
            provision_user(db, display_name="Same", auth_method="saml",
                           cwid="aud0002", email="same@example.org", role="user")
        assert _provisioning_events(caplog) == []

    def test_role_change_logs_old_and_new_role(self, db, caplog):
        user = provision_user(db, display_name="Promote", auth_method="simple",
                              email="promote@example.org", role="user")
        with caplog.at_level(logging.INFO, logger=_USER_SERVICE_LOGGER):
            caplog.clear()  # only this call's events, not setup's (logger level varies by suite order)
            provision_user(db, display_name="Promote", auth_method="simple",
                           email="promote@example.org", role="admin")
        [(name, rec)] = _provisioning_events(caplog)
        assert name == "ROLE_CHANGED"
        assert (rec.user_id, rec.old_role, rec.new_role) == (user.id, "user", "admin")
        assert (rec.auth_method, rec.source) == ("simple", "provisioning")

    def test_role_none_preserves_role_and_logs_nothing(self, db, caplog):
        provision_user(db, display_name="Keep", auth_method="saml", cwid="aud0003", role="admin")
        with caplog.at_level(logging.INFO, logger=_USER_SERVICE_LOGGER):
            caplog.clear()  # only this call's events, not setup's (logger level varies by suite order)
            provision_user(db, display_name="Keep", auth_method="saml", cwid="aud0003", role=None)
        assert _provisioning_events(caplog) == []

    def test_email_change_logged_without_either_address(self, db, caplog):
        user = provision_user(db, display_name="Mover", auth_method="saml",
                              cwid="aud0004", email="before@example.org")
        with caplog.at_level(logging.INFO, logger=_USER_SERVICE_LOGGER):
            caplog.clear()  # only this call's events, not setup's (logger level varies by suite order)
            provision_user(db, display_name="Mover", auth_method="saml",
                           cwid="aud0004", email="after@example.org")
        [(name, rec)] = _provisioning_events(caplog)
        assert name == "USER_EMAIL_UPDATED"
        assert (rec.user_id, rec.cwid, rec.had_email) == (user.id, "aud0004", True)
        record_text = repr(vars(rec))
        assert "before@example.org" not in record_text
        assert "after@example.org" not in record_text

    def test_first_email_on_emailless_user_logged(self, db, caplog):
        provision_user(db, display_name="NoMail", auth_method="saml", cwid="aud0005", email=None)
        with caplog.at_level(logging.INFO, logger=_USER_SERVICE_LOGGER):
            caplog.clear()  # only this call's events, not setup's (logger level varies by suite order)
            provision_user(db, display_name="NoMail", auth_method="saml",
                           cwid="aud0005", email="first@example.org")
        [(name, rec)] = _provisioning_events(caplog)
        assert name == "USER_EMAIL_UPDATED"
        assert rec.had_email is False

    def test_legacy_row_cwid_link_logged(self, db, caplog):
        legacy = provision_user(db, display_name="Legacy", auth_method="saml",
                                email="legacy-aud@example.org")
        with caplog.at_level(logging.INFO, logger=_USER_SERVICE_LOGGER):
            caplog.clear()  # only this call's events, not setup's (logger level varies by suite order)
            provision_user(db, display_name="Legacy", auth_method="saml",
                           cwid="aud0006", email="legacy-aud@example.org")
        [(name, rec)] = _provisioning_events(caplog)
        assert name == "USER_IDENTITY_LINKED"
        assert (rec.user_id, rec.cwid, rec.old_cwid) == (legacy.id, "aud0006", None)

    def test_concurrent_insert_loser_logs_no_creation(self, db, caplog):
        """The request that lost the #359 race created nothing; only the winner's
        USER_CREATED may appear."""
        from unittest.mock import patch

        from sqlalchemy.orm import Query

        provision_user(db, display_name="Winner", auth_method="saml", cwid="aud0007", role="user")
        with caplog.at_level(logging.INFO, logger=_USER_SERVICE_LOGGER), \
                patch.object(Query, "first", return_value=None):
            caplog.clear()
            provision_user(db, display_name="Loser", auth_method="saml", cwid="aud0007", role="user")
        assert _provisioning_events(caplog) == []


class TestConfigService:
    """ARCH-04: Config values centralized with correct defaults."""

    def test_session_ttl_default(self):
        # Shortened from 7d to 12h in 5ee9538 (session revocation + shorter TTL,
        # #110/#127); the assertion was not updated at the time.
        assert SESSION_TTL == 12 * 3600  # 43200

    def test_login_rate_limit_defaults(self):
        assert LOGIN_RATE_LIMIT_MAX == 10
        assert LOGIN_RATE_LIMIT_WINDOW == 60

    def test_upload_size_default(self):
        # Default lowered from 50 MB to 10 MB in PR #54.
        assert MAX_UPLOAD_SIZE == 10 * 1024 * 1024  # 10485760

    def test_cost_estimation_defaults(self):
        assert TIME_PER_1K_TOKENS == 30
        assert BASE_OVERHEAD_SECONDS == 60

    def test_cost_per_1k_tokens_derived(self):
        # Rate is derived from the model configured in llm_config.yaml.
        assert get_cost_per_1k_tokens() > 0

    # (char count as /estimate computes it, actual USD) for every run measured
    # for #538: 20 corpus CVs run 2026-09-17 at c7daa91 (sum of per-stage
    # costs recorded in the stage JSONs), web runs 976WPY and A5IZ6Q
    # (September), and AVFPHW / YME2VA from the issue's own table.
    _MEASURED_RUN_COSTS = (
        (5278, 0.55), (5653, 0.54), (6748, 0.56), (9135, 0.68),
        (15595, 0.97), (16033, 1.01), (22092, 0.94), (23027, 0.77),
        (27644, 1.11), (28728, 1.26), (34462, 1.68), (35032, 1.42),
        (36721, 1.89), (37263, 1.70), (41844, 1.82), (42858, 1.97),
        (58757, 2.57), (106058, 3.07), (123211, 4.74), (131574, 4.15),
        (140151, 4.93), (168421, 6.41), (198639, 6.80), (338634, 13.17),
    )

    # The costs above were RECORDED at list price; Bedrock bills CViche's us.
    # regional profiles at 1.1x that (Sept 2026 AWS bill), and PRICING now
    # holds the billed rate, so the quote is compared to the billed cost.
    _BILLED_OVER_RECORDED = 1.1

    @pytest.mark.parametrize("chars,actual", _MEASURED_RUN_COSTS)
    def test_run_cost_range_brackets_measured_actual(self, chars, actual):
        # #538: the quoted maximum was below the actual on all 24 of these.
        # Pins the cost-model constants so they can't drift back under them.
        cost_min, cost_max = get_estimated_run_cost(chars)
        assert cost_min <= actual * self._BILLED_OVER_RECORDED <= cost_max

    def test_run_cost_scales_with_entry_density(self):
        # Cost must rise with document size (more entries -> more stage 3b
        # calls), and a tiny CV is floored, not zero.
        small_min, small_max = get_estimated_run_cost(3000)
        big_min, big_max = get_estimated_run_cost(60000)
        assert small_min >= 0.10
        assert big_max > small_max


class TestErrorHelpers:
    """ARCH-06: All error helpers produce consistent structured format."""

    def test_all_errors_have_structured_detail(self):
        errors = [
            not_found("test"),
            bad_request("test"),
            forbidden("test"),
            validation_error("test"),
        ]
        for err in errors:
            assert isinstance(err.detail, dict), f"Expected dict, got {type(err.detail)}"
            assert "error" in err.detail, f"Missing 'error' key in {err.detail}"
            assert "message" in err.detail, f"Missing 'message' key in {err.detail}"

    def test_not_found_status(self):
        assert not_found("x").status_code == 404

    def test_bad_request_status(self):
        assert bad_request("x").status_code == 400

    def test_forbidden_status(self):
        assert forbidden("x").status_code == 403

    def test_validation_error_status(self):
        assert validation_error("x").status_code == 422

    def test_bad_request_custom_error_code(self):
        err = bad_request("test", error_code="custom_code")
        assert err.detail["error"] == "custom_code"


# ============================================================
# Admin Service Tests (ARCH-05)
# ============================================================

from datetime import datetime

from app.models import Feedback, Run
from app.services.admin_service import get_single_user_stats, get_users_with_stats


class TestAdminService:
    """ARCH-05: Admin stats use aggregation, not N+1."""

    def test_get_users_with_stats_empty(self, db):
        """No users returns empty list."""
        result = get_users_with_stats(db)
        assert result == []

    def test_get_users_with_stats_no_runs(self, db):
        """User with no runs has zero stats."""
        user = User(email="norun@example.com", display_name="No Runs", role="user", auth_method="simple")
        db.add(user)
        db.commit()

        result = get_users_with_stats(db)
        assert len(result) == 1
        assert result[0].total_runs == 0
        assert result[0].total_cost == 0.0
        assert result[0].feedback_count == 0
        assert result[0].completed_run_count == 0
        assert result[0].runs_today == 0

    def test_get_users_with_stats_with_data(self, db):
        """User with runs and feedback has correct aggregated stats."""
        user = User(email="active@example.com", display_name="Active", role="user", auth_method="simple")
        db.add(user)
        db.commit()
        db.refresh(user)

        # Add runs
        now = datetime.now(timezone.utc)
        run1 = Run(id="RUN001", filename="cv1.docx", file_type="docx", status="complete",
                    user_id=user.id, total_cost=0.15, started_at=now)
        run2 = Run(id="RUN002", filename="cv2.docx", file_type="docx", status="running",
                    user_id=user.id, total_cost=0.10, started_at=now)
        db.add_all([run1, run2])
        db.commit()

        # Add feedback
        fb = Feedback(run_id="RUN001", user_id=user.id, reviewer_role="faculty",
                      overall_usefulness=4, manual_conversion_effort="moderate",
                      correction_effort="moderate", likelihood_to_recommend=4)
        db.add(fb)
        db.commit()

        result = get_users_with_stats(db)
        assert len(result) == 1
        assert result[0].total_runs == 2
        assert result[0].total_cost == 0.25
        assert result[0].completed_run_count == 1
        assert result[0].feedback_count == 1
        assert result[0].runs_today == 2  # Both started today

    def test_get_users_with_stats_multiple_users(self, db):
        """Multiple users each get their own stats (no cross-contamination)."""
        u1 = User(email="u1@example.com", display_name="U1", role="user", auth_method="simple")
        u2 = User(email="u2@example.com", display_name="U2", role="user", auth_method="simple")
        db.add_all([u1, u2])
        db.commit()
        db.refresh(u1)
        db.refresh(u2)

        now = datetime.now(timezone.utc)
        run1 = Run(id="RUN001", filename="cv.docx", file_type="docx", status="complete",
                    user_id=u1.id, total_cost=0.20, started_at=now)
        db.add(run1)
        db.commit()

        result = get_users_with_stats(db)
        # Results ordered by created_at desc, so u2 first (created second)
        stats_map = {r.email: r for r in result}
        assert stats_map["u1@example.com"].total_runs == 1
        assert stats_map["u1@example.com"].total_cost == 0.20
        assert stats_map["u2@example.com"].total_runs == 0
        assert stats_map["u2@example.com"].total_cost == 0.0

    def test_get_single_user_stats(self, db):
        """get_single_user_stats returns correct stats for one user."""
        user = User(email="single@example.com", display_name="Single", role="user", auth_method="simple")
        db.add(user)
        db.commit()
        db.refresh(user)

        now = datetime.now(timezone.utc)
        run = Run(id="RUN001", filename="cv.docx", file_type="docx", status="complete",
                  user_id=user.id, total_cost=0.30, started_at=now)
        db.add(run)
        db.commit()

        stats = get_single_user_stats(user, db)
        assert stats["total_runs"] == 1
        assert stats["total_cost"] == 0.30
        assert stats["completed_run_count"] == 1
        assert stats["feedback_count"] == 0
        assert stats["runs_today"] == 1

    @staticmethod
    def _aged_archive(store, run_id, *, age_hours):
        """An input archive like create_run_archive's, with its manifest aged."""
        from datetime import timedelta

        from app.storage.base import INPUT_MANIFEST_KEY
        store.put_file_exclusive(run_id, INPUT_MANIFEST_KEY, b"{}")
        store.put_file_exclusive(run_id, "input/cv.docx", b"x")
        stamp = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).timestamp()
        os.utime(store._resolve(run_id, INPUT_MANIFEST_KEY), (stamp, stamp))

    def test_admin_stats_counts_rowless_archives(self, db, tmp_path):
        """#802: the Overview's count is the storage-keyed sweep's -- an old
        archive with no row counts; one with a row, or one still young enough
        to be an upload in flight, does not."""
        from unittest.mock import patch

        from app.services.admin_service import get_admin_stats
        from app.storage.local_storage import LocalRunStorage
        store = LocalRunStorage(base_dir=str(tmp_path))
        self._aged_archive(store, "SBGBHZ", age_hours=3)
        self._aged_archive(store, "HASROW", age_hours=3)
        self._aged_archive(store, "YOUNG1", age_hours=0)
        db.add(Run(id="HASROW", filename="cv.docx", file_type="docx", status="complete",
                   started_at=datetime.now(timezone.utc)))
        db.commit()
        with patch("app.services.run_service.get_storage", return_value=store):
            assert get_admin_stats(db).rowless_archives == 1

    def test_admin_stats_rowless_count_is_zero_for_a_clean_store(self, db, tmp_path):
        from unittest.mock import patch

        from app.services.admin_service import get_admin_stats
        from app.storage.local_storage import LocalRunStorage
        store = LocalRunStorage(base_dir=str(tmp_path))
        with patch("app.services.run_service.get_storage", return_value=store):
            assert get_admin_stats(db).rowless_archives == 0

    def test_admin_stats_rowless_count_is_none_when_storage_cannot_be_listed(self, db, caplog):
        """An unlistable store is None (unknown), not 0, logged with its
        traceback, and the rest of the stats still return."""
        from unittest.mock import patch

        from app.services.admin_service import get_admin_stats

        class _Unlistable:
            def list_run_ids(self):
                raise RuntimeError("AccessDenied on ListBucket")

        with caplog.at_level(logging.ERROR), patch(
            "app.services.run_service.get_storage", return_value=_Unlistable()
        ):
            stats = get_admin_stats(db)
        assert stats.rowless_archives is None
        assert stats.total_runs == 0
        failures = [r for r in caplog.records
                    if r.getMessage() == "Rowless-archive sweep failed during admin stats (#802)"]
        assert len(failures) == 1 and failures[0].exc_info is not None


class TestNormalizeEmail:
    """#348: shared email normalization keeps the identity key consistent."""

    def test_lowercases_and_trims(self):
        from app.services.user_service import normalize_email
        assert normalize_email("  John.Doe@MED.Cornell.EDU ") == "john.doe@med.cornell.edu"

    def test_idempotent(self):
        from app.services.user_service import normalize_email
        assert normalize_email("a@b.com") == "a@b.com"

    def test_none_passes_through(self):
        """#326 made email optional; a SAML user with no ED `mail` reaches this
        with None and must not raise -- it did, and every such login 500'd into
        /login?error=auth_failed."""
        from app.services.user_service import normalize_email
        assert normalize_email(None) is None

    def test_blank_collapses_to_none(self):
        """#413: "" is a real value under unique(email), so two email-less users
        would collide on it. NULL does not collide."""
        from app.services.user_service import normalize_email
        assert normalize_email("") is None
        assert normalize_email("   ") is None


class TestCsvInjectionGuard:
    """#333: admin CSV exports must neutralize formula-injection triggers."""

    def test_neutralizes_formula_triggers(self):
        from app.services.admin_export_service import _sanitize_csv_cell
        for trigger in ("=", "+", "-", "@", "\t", "\r"):
            assert _sanitize_csv_cell(f"{trigger}cmd()") == f"'{trigger}cmd()"

    def test_leaves_safe_values_untouched(self):
        from app.services.admin_export_service import _sanitize_csv_cell
        assert _sanitize_csv_cell("alice@example.com".lstrip("@")) == "alice@example.com".lstrip("@")
        assert _sanitize_csv_cell("Jane Doe") == "Jane Doe"
        assert _sanitize_csv_cell("cv.docx") == "cv.docx"
        assert _sanitize_csv_cell(42) == 42  # non-strings pass through unchanged
        assert _sanitize_csv_cell("") == ""


# ============================================================
# Consent Service Tests (#655 review: ConsentService.record_consent +
# get_current_consent_document)
# ============================================================

from unittest.mock import patch

from app.consent import get_consent_hash, get_consent_text, get_current_consent_document
from app.models import Consent
from app.services.consent_service import record_consent


def _seed_consent_user(db, email="consent-svc@example.com"):
    user = User(email=email, display_name="Consent Svc User", role="user", auth_method="simple")
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


class TestGetCurrentConsentDocument:
    """#655 review: version, text, and hash resolved together as one unit,
    instead of independent get_config_value()/get_consent_text()/get_consent_hash()
    lookups at each call site."""

    def test_returns_consistent_version_text_hash(self, db, seed_simple_mode):
        document = get_current_consent_document(db)
        assert document.version == "1.0"
        assert document.text == get_consent_text()
        assert document.hash == get_consent_hash()

    def test_falls_back_to_default_version_when_unconfigured(self, db):
        # No SystemConfig row for consent_version -- falls back to the same
        # "1.0" default the router used before this moved.
        document = get_current_consent_document(db)
        assert document.version == "1.0"


class TestRecordConsent:
    """#655 review: ConsentService.record_consent owns the domain workflow
    (resolve version, create audit row, mutate user, manage the transaction)
    that used to live inline in the POST /api/consent route handler."""

    def test_happy_path_creates_audit_row_and_updates_user(self, db, seed_simple_mode):
        user = _seed_consent_user(db)

        document = record_consent(
            db=db,
            user=user,
            default_submission_type="own_cv",
            ip_address="203.0.113.7",
            user_agent="pytest-agent",
        )

        assert document.version == "1.0"

        record = db.query(Consent).filter(Consent.user_id == user.id).one()
        assert record.consent_version == "1.0"
        assert record.consent_text_hash == document.hash
        assert record.ip_address == "203.0.113.7"
        assert record.user_agent == "pytest-agent"

        assert user.consent_version == "1.0"
        assert user.consent_date is not None
        assert user.default_submission_type == "own_cv"

    def test_commit_failure_rolls_back_and_reraises(self, db, seed_simple_mode):
        user = _seed_consent_user(db)

        with patch.object(db, "commit", side_effect=RuntimeError("boom")), \
             patch.object(db, "rollback") as mock_rollback:
            with pytest.raises(RuntimeError):
                record_consent(
                    db=db,
                    user=user,
                    default_submission_type="own_cv",
                    ip_address="203.0.113.7",
                    user_agent="pytest-agent",
                )
            mock_rollback.assert_called_once()

    def test_repeat_submission_creates_a_second_audit_row(self, db, seed_simple_mode):
        """Consent is an append-only audit table: two submissions from the same
        user each get their own row -- not deduped or updated in place."""
        user = _seed_consent_user(db)

        record_consent(db, user, "own_cv", "203.0.113.7", "agent-1")
        record_consent(db, user, "authorized_admin", "203.0.113.8", "agent-2")

        rows = db.query(Consent).filter(Consent.user_id == user.id).all()
        assert len(rows) == 2
        assert user.default_submission_type == "authorized_admin"


# ============================================================
# Admin CSV export streaming (#128)
# ============================================================

from types import SimpleNamespace


def _seed_export_fixture(db):
    """Synthetic rows covering every export type, incl. a formula-trigger cell,
    a comma/quote cell, a null user and null optional columns."""
    from datetime import datetime

    from app.models import Feedback, Run

    u1 = User(id=1, email="a@example.com", display_name="=Alpha", role="admin",
              auth_method="simple", daily_limit=5,
              created_at=datetime(2026, 1, 2, 3, 4, 5),
              last_active_at=datetime(2026, 1, 3, 3, 4, 5))
    u2 = User(id=2, email="b@example.com", display_name='Bee, "B"', role="user",
              auth_method="simple", consent_version="1.0",
              consent_date=datetime(2026, 2, 3, 4, 5, 6),
              created_at=datetime(2026, 1, 1, 0, 0, 0),
              last_active_at=datetime(2026, 1, 1, 0, 0, 0))
    db.add_all([u1, u2])
    db.commit()
    db.add_all([
        Run(id="R1", user_id=1, filename="one.docx", file_type="docx",
            status="complete", started_at=datetime(2026, 3, 1, 10, 0, 0),
            completed_at=datetime(2026, 3, 1, 10, 5, 0), total_cost=1.5,
            total_tokens=100, input_tokens=60, output_tokens=40,
            submission_type="own_cv"),
        Run(id="R2", user_id=2, filename="+two.docx", file_type="docx",
            status="failed", started_at=datetime(2026, 3, 2, 10, 0, 0),
            error_message='boom, "bad"'),
        Run(id="R3", user_id=None, filename="three.docx", file_type="docx",
            status="running", started_at=datetime(2026, 3, 3, 10, 0, 0)),
    ])
    db.add_all([
        Consent(id=1, user_id=1, consent_version="1.0", consent_text_hash="h1",
                ip_address="203.0.113.1", timestamp=datetime(2026, 4, 1, 0, 0, 0)),
        Consent(id=2, user_id=2, consent_version="1.0", consent_text_hash="h2",
                user_agent="ua", timestamp=datetime(2026, 4, 2, 0, 0, 0)),
        Consent(id=3, user_id=2, consent_version="1.1", consent_text_hash="h3",
                timestamp=datetime(2026, 4, 3, 0, 0, 0)),
    ])
    db.commit()
    db.add_all([
        Feedback(id=1, run_id="R1", user_id=1, reviewer_role="self",
                 overall_usefulness=4, manual_conversion_effort="low",
                 correction_effort="low", likelihood_to_recommend=5,
                 biggest_issue="-dash", submitted_at=datetime(2026, 5, 1, 0, 0, 0)),
        Feedback(id=2, run_id="R2", user_id=2, reviewer_role="staff",
                 overall_accuracy=7, overall_usefulness=3,
                 manual_conversion_effort="high", correction_effort="high",
                 issue_formatting="bad", likelihood_to_recommend=2,
                 submitted_at=datetime(2026, 5, 2, 0, 0, 0)),
        Feedback(id=3, run_id="R3", user_id=2, reviewer_role="staff",
                 overall_usefulness=1, manual_conversion_effort="high",
                 correction_effort="high", likelihood_to_recommend=1,
                 submitted_at=datetime(2026, 5, 3, 0, 0, 0)),
    ])
    db.commit()


# Captured from the pre-#128 single-buffer implementation on the fixture above.
_EXPECTED_EXPORTS = {
    'runs': (
        'run_id,user_email,filename,file_type,status,started_at,completed_at,total_cost,total_tokens,input_tokens,output_tokens,submission_type,error_message\r\n'
        'R3,,three.docx,docx,running,2026-03-03T10:00:00,,0.0,0,0,0,,\r\n'
        'R2,b@example.com,\'+two.docx,docx,failed,2026-03-02T10:00:00,,0.0,0,0,0,,"boom, ""bad"""\r\n'
        'R1,a@example.com,one.docx,docx,complete,2026-03-01T10:00:00,2026-03-01T10:05:00,1.5,100,60,40,own_cv,\r\n'
    ),
    'users': (
        'id,email,display_name,role,status,daily_limit,monthly_limit,consent_version,consent_date,created_at,last_active_at\r\n'
        "1,a@example.com,'=Alpha,admin,active,5,,,,2026-01-02T03:04:05,2026-01-03T03:04:05\r\n"
        '2,b@example.com,"Bee, ""B""",user,active,,,1.0,2026-02-03T04:05:06,2026-01-01T00:00:00,2026-01-01T00:00:00\r\n'
    ),
    'consent': (
        'id,user_id,user_email,consent_version,consent_text_hash,ip_address,user_agent,timestamp\r\n'
        '3,2,b@example.com,1.1,h3,,,2026-04-03T00:00:00\r\n'
        '2,2,b@example.com,1.0,h2,,ua,2026-04-02T00:00:00\r\n'
        '1,1,a@example.com,1.0,h1,203.0.113.1,,2026-04-01T00:00:00\r\n'
    ),
    'feedback': (
        'id,run_id,user_email,reviewer_role,overall_accuracy,overall_completeness,overall_usefulness,manual_conversion_effort,correction_effort,enrichment_quality,summary_generated,summary_quality,issue_missing_content,issue_split_merged,issue_wrong_section,issue_inaccurate,issue_ai_enrichment,issue_formatting,issue_locations,biggest_issue,likelihood_to_recommend,submitted_at\r\n'
        '3,R3,b@example.com,staff,,,1,high,high,,,,,,,,,,,,1,2026-05-03T00:00:00\r\n'
        '2,R2,b@example.com,staff,7,,3,high,high,,,,,,,,,bad,,,2,2026-05-02T00:00:00\r\n'
        "1,R1,a@example.com,self,,,4,low,low,,,,,,,,,,,'-dash,5,2026-05-01T00:00:00\r\n"
    ),
}


class TestAdminCsvExportStreaming:
    """#128: the export streams from a generator in bounded chunks instead of
    buffering the whole table; the bytes are unchanged."""

    def _get(self, client, export_type, role="admin"):
        from app.auth import get_current_user
        from app.main import app

        # Override the session, not the role gate, so the route's real
        # require_view_all_runs dependency and its staff export check both run.
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
            email=f"{role}@example.com", role=role)
        try:
            return client.get(f"/api/admin/export/{export_type}")
        finally:
            app.dependency_overrides.pop(get_current_user, None)

    @pytest.mark.parametrize("export_type", ["runs", "users", "consent", "feedback"])
    def test_output_identical_to_pre_streaming_behavior(self, client, db, export_type, monkeypatch):
        import app.services.admin_export_service as admin_export_service
        _seed_export_fixture(db)
        # Chunk size 2 with 3 rows forces the multi-chunk path; the body must
        # still equal what the old single-buffer implementation produced.
        monkeypatch.setattr(admin_export_service, "_CSV_CHUNK_ROWS", 2, raising=False)

        resp = self._get(client, export_type)

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert resp.content.decode("utf-8") == _EXPECTED_EXPORTS[export_type]

    @pytest.mark.parametrize("export_type", ["runs", "users", "consent", "feedback"])
    def test_response_is_produced_in_multiple_chunks(self, db, export_type, monkeypatch):
        import asyncio

        import app.services.admin_export_service as admin_export_service
        from app.api.admin_routes import exports
        _seed_export_fixture(db)
        monkeypatch.setattr(admin_export_service, "_CSV_CHUNK_ROWS", 1, raising=False)

        async def collect():
            resp = await exports.export_csv(
                export_type, db=db,
                viewer=SimpleNamespace(email="admin@example.com", role="admin"))
            return [c async for c in resp.body_iterator]

        chunks = asyncio.run(collect())

        assert len(chunks) > 1
        assert "".join(c if isinstance(c, str) else c.decode() for c in chunks) \
            == _EXPECTED_EXPORTS[export_type]

    def test_staff_can_export_feedback_for_feedback_insights(self, client, db):
        _seed_export_fixture(db)

        resp = self._get(client, "feedback", role="staff")

        assert resp.status_code == 200
        assert resp.content.decode("utf-8") == _EXPECTED_EXPORTS["feedback"]

    @pytest.mark.parametrize("export_type", ["runs", "users", "consent"])
    def test_staff_is_forbidden_every_other_export(self, client, db, export_type):
        """runs carries total_cost (admin-only, #1111); users and consent are
        user-management data. Staff is read-only insight, not either."""
        _seed_export_fixture(db)

        resp = self._get(client, export_type, role="staff")

        assert resp.status_code == 403

    def test_plain_user_is_forbidden_the_feedback_export(self, client, db):
        _seed_export_fixture(db)

        resp = self._get(client, "feedback", role="user")

        assert resp.status_code == 403

    @pytest.mark.parametrize("role", ["admin", "staff"])
    def test_unknown_type_is_a_422_before_the_role_check(self, client, db, role):
        resp = self._get(client, "bogus", role=role)

        assert resp.status_code == 422
        assert resp.json()["detail"]["message"] == \
            "Invalid export type: bogus. Must be one of: runs, users, consent, feedback."

    def test_download_filename_and_audit_line(self, client, db, caplog):
        import logging
        from datetime import datetime, timezone
        _seed_export_fixture(db)

        with caplog.at_level(logging.INFO):
            resp = self._get(client, "users")

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        assert resp.headers["content-disposition"] == f'attachment; filename="cviche_users_{stamp}.csv"'
        audit = [r.getMessage() for r in caplog.records if r.getMessage().startswith("admin_export")]
        assert audit == ["admin_export: user=admin@example.com role=admin export_type=users"]

    def test_rows_are_fetched_in_bounded_batches_not_all_at_once(self, db, monkeypatch):
        """The query must carry yield_per, otherwise .all()-style hydration of
        the whole table returns and only the output side is chunked."""
        from sqlalchemy.orm import Query

        import app.services.admin_export_service as admin_export_service
        _seed_export_fixture(db)
        monkeypatch.setattr(admin_export_service, "_CSV_CHUNK_ROWS", 1, raising=False)
        seen = []
        real = Query.yield_per

        def spy(self, count):
            seen.append(count)
            return real(self, count)

        monkeypatch.setattr(Query, "yield_per", spy)

        for export_type in ("runs", "users", "consent", "feedback"):
            del seen[:]
            b"".join(c.encode() for c in admin_export_service._iter_csv_chunks(export_type, db))
            assert seen == [1], export_type


class TestMaterializeInputIfMissing:
    """#801: the lookup handler stays broad (raw botocore outage errors), the
    local write handler catches only OSError."""

    class _Storage:
        def __init__(self, result):
            self._result = result

        def get_file(self, run_id, key):
            if isinstance(self._result, BaseException):
                raise self._result
            return self._result

    def test_storage_outage_is_logged_not_raised(self, monkeypatch, tmp_path, caplog):
        monkeypatch.setattr(run_service, "get_storage", lambda: self._Storage(RuntimeError("AccessDenied")))
        dest = tmp_path / "uploads" / "ABC123.docx"
        run_service._materialize_input_if_missing("ABC123", "docx", dest)
        assert not dest.exists()
        assert "Durable input lookup FAILED" in caplog.text

    def test_local_write_oserror_is_logged_not_raised(self, monkeypatch, tmp_path, caplog):
        monkeypatch.setattr(run_service, "get_storage", lambda: self._Storage(b"cv-bytes"))
        blocker = tmp_path / "uploads"
        blocker.write_bytes(b"")  # a file where the parent dir must go -> OSError
        run_service._materialize_input_if_missing("ABC123", "docx", blocker / "ABC123.docx")
        assert "Failed to write re-materialized input" in caplog.text

    def test_local_write_non_oserror_propagates(self, monkeypatch, tmp_path):
        monkeypatch.setattr(run_service, "get_storage", lambda: self._Storage("not-bytes"))
        with pytest.raises(TypeError):
            run_service._materialize_input_if_missing("ABC123", "docx", tmp_path / "ABC123.docx")

    def test_writes_the_durable_copy(self, monkeypatch, tmp_path):
        monkeypatch.setattr(run_service, "get_storage", lambda: self._Storage(b"cv-bytes"))
        dest = tmp_path / "uploads" / "ABC123.docx"
        run_service._materialize_input_if_missing("ABC123", "docx", dest)
        assert dest.read_bytes() == b"cv-bytes"
