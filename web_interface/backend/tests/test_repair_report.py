"""app.services.repair_report: the staff card on what the automatic repair did."""
import pytest

from app.services import quality_score_service  # noqa: F401  (puts src on the path)
from app.services.repair_report import (
    KIND_TITLES,
    build_repair_report,
    describe_change,
)
from unified_pipeline.doctor.lints.model_review import KIND_LABELS
from unified_pipeline.repair import entry_ops


def _finding(fid, kind="wrong_value", status="fixed", **more):
    return {"id": fid, "kind": kind, "why": "The year differs.", "source_quote": "2004",
            "output_quote": "2003", "entries": ["12"], "status": status, **more}


def _set_end_date(fid, value="2004"):
    return {"op": "set_field", "entry": 12, "field": "extracted_fields.end_date", "value": value, "finding": fid}


def _changes(findings, operations=(), changed=True, **more):
    return {"document_changed": changed, "findings": findings, "operations": list(operations), **more}


def _doctor(status="applied", findings=2, fixed=1):
    return {"findings": [], "auto_repair": {"status": status, "findings": findings, "fixed": fixed, "cost": 1.5}}


def test_every_kind_of_finding_has_a_title():
    assert set(KIND_TITLES) == set(KIND_LABELS)


def test_every_operation_has_plain_words():
    for name in entry_ops._REQUIRED:
        assert not describe_change({"op": name}).startswith("Other change"), name
    assert describe_change({"op": "new_one"}) == "Other change (new_one)"


@pytest.mark.parametrize("op, words", [
    (_set_end_date("F1"), "Set the end date to “2004”"),
    (_set_end_date("F1", None), "Cleared the end date"),
    ({"op": "set_field", "field": "extracted_fields.stage4_records[0].role", "value": "Chair"}, "Set the role to “Chair”"),
    ({"op": "set_field", "field": "extracted_fields.stage4_records", "value": [{}]}, "Rewrote the list of records"),
    ({"op": "set_code", "code": "S4"}, "Moved the entry to Book Chapters"),
    ({"op": "set_hierarchy", "hierarchy": ["Talks", "Regional"]}, "Filed the entry under Talks › Regional"),
])
def test_a_change_reads_as_plain_words(op, words):
    assert describe_change(op) == words


def test_each_finding_carries_its_own_changes_or_why_it_is_open():
    report = build_repair_report(_doctor(), _changes(
        [_finding("F1"), _finding("F11", status="open", reason="refused: no such field", source_quote="ABSENT")],
        [_set_end_date("F1"), _set_end_date("F1")]))
    fixed, still_open = report.findings
    assert (report.status, report.found, report.fixed) == ("applied", 2, 1)
    assert (fixed.fixed, fixed.reason, fixed.changes) == (True, None, ["Set the end date to “2004”"])
    assert (still_open.fixed, still_open.reason, still_open.changes) == (False, "refused: no such field", [])
    assert (still_open.source_quote, still_open.output_quote) == (None, "2003")
    assert "cost" not in report.model_dump()  # staff are not shown a run's cost


def test_protected_data_is_never_repeated_on_the_card():
    secret = "SECRET"
    report = build_repair_report(_doctor(), _changes(
        [_finding("F1", "protected_data", "open", why=secret, source_quote=secret, output_quote=secret,
                  reason=f"refused: value not stated: [{secret}]")],
        [_set_end_date("F1", secret)]))
    assert secret not in report.model_dump_json()
    assert report.findings[0].reason == "refused"


def test_an_unchanged_document_lists_no_changes():
    report = build_repair_report(_doctor("unchanged", 1, 0), _changes(
        [_finding("F1", status="open", reason="the document did not change")], [_set_end_date("F1")],
        changed=False, lines_lost=["a line"]))
    assert (report.status, report.findings[0].changes, report.lines_lost) == ("unchanged", [], [])


@pytest.mark.parametrize("doctor, changes", [
    (None, None), ({"findings": []}, None), ({"findings": []}, _changes([], changed=False)), ("junk", ["junk"]),
])
def test_no_card_when_no_repair_ran(doctor, changes):
    assert build_repair_report(doctor, changes) is None


def test_a_rerun_doctor_report_without_the_record_still_shows_the_repair():
    report = build_repair_report({"findings": []}, _changes([_finding("F1"), _finding("F2", status="open")]))
    assert (report.status, report.found, report.fixed) == ("applied", 2, 1)


def test_the_counts_stand_when_the_change_list_is_missing():
    report = build_repair_report(_doctor("failed", 0, 0), None)
    assert (report.status, report.found, report.findings) == ("failed", 0, [])
