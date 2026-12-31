"""What the automatic repair did to a finished run's document, for the staff
card on the run page.

Reads the two artifacts the repair leaves: its record in the doctor report
(`run_repair.repair_record`) and its change list (`<uid>_repair_changes.json`,
`auto_repair._outcome`). Nothing here is shown to a run's owner.
"""
from collections.abc import Mapping
from typing import Any

from app.pipeline.run_repair import (
    AUTO_REPAIR_KEY,
    REPAIR_APPLIED,
    REPAIR_FAILED,
    REPAIR_UNCHANGED,
)
from app.schemas import RepairedFinding, RunRepairReport
from unified_pipeline.doctor.lints.model_review import ABSENT
from unified_pipeline.repair.entry_ops import finding_ids
from unified_pipeline.stage4.schemas import get_taxonomy_label

#: Each kind of finding as the card titles it, fixed or not. The review's own
#: labels ("May not match your CV") are hedged for a reader who has to check.
KIND_TITLES = {
    "record_lost": "Missing entry",
    "field_lost": "Missing detail",
    "wrong_value": "Wrong value",
    "misplaced": "Wrong section",
    "duplicated": "Duplicate entry",
    "merged": "Entries run together",
    "split": "Entry cut in two",
    "protected_data": "Protected personal data",
}
#: The kind whose text the card never repeats: the repair may have just taken it out.
PROTECTED_KIND = "protected_data"
OTHER_TITLE = "Other problem"

_FIELD_NAMES = {
    "text": "entry text",
    "formatted_text": "printed text",
    "formatted_citation": "citation",
    "stage4_records": "list of records",
}


def _field_name(path: str) -> str:
    """`extracted_fields.stage4_records[0].end_date` as "end date"."""
    name = path.rsplit(".", 1)[-1].partition("[")[0]
    return _FIELD_NAMES.get(name, name.replace("_", " "))


def _set_field(op: Mapping[str, Any]) -> str:
    name, value = _field_name(str(op.get("field"))), op.get("value")
    if value in (None, "", [], {}):
        return f"Cleared the {name}"
    if isinstance(value, (list, dict)):
        return f"Rewrote the {name}"
    return f"Set the {name} to “{value}”"


def describe_change(op: Mapping[str, Any]) -> str:
    """One applied operation (`entry_ops._REQUIRED` lists them) in plain words."""
    match op.get("op"):
        case "set_field":
            return _set_field(op)
        case "set_code":
            return f"Moved the entry to {get_taxonomy_label(str(op.get('code')))}"
        case "set_hierarchy":
            return f"Filed the entry under {' › '.join(map(str, op.get('hierarchy') or []))}"
        case "add_entry":
            return f"Added an entry: “{op.get('text')}”"
        case "delete_entry":
            return "Removed an entry that other entries already cover"
        case "keep_entry":
            return "Kept an entry that had been dropped as a duplicate"
        case "clear_formatted":
            return "Reprinted the entry from its own details"
        case "cut_summary":
            return f"Cut from the research summary: “{op.get('text')}”"
        case other:
            return f"Other change ({other})"


def _quote(value: object) -> str | None:
    text = str(value or "")
    return None if text in ("", ABSENT) else text


def _finding(finding: Mapping[str, Any], operations: list[Mapping[str, Any]]) -> RepairedFinding:
    protected = finding.get("kind") == PROTECTED_KIND
    reason = finding.get("reason")
    if protected and reason:
        reason = reason.partition(":")[0]  # what follows can quote the text
    return RepairedFinding(
        title=KIND_TITLES.get(str(finding.get("kind")), OTHER_TITLE),
        why=None if protected else finding.get("why"),
        fixed=finding.get("status") == "fixed",
        reason=reason,
        source_quote=None if protected else _quote(finding.get("source_quote")),
        output_quote=None if protected else _quote(finding.get("output_quote")),
        changes=[] if protected else list(dict.fromkeys(
            describe_change(op) for op in operations if finding.get("id") in finding_ids([op]))))


def build_repair_report(doctor_raw: object, changes_raw: object) -> RunRepairReport | None:
    """The repair card's content; None when no repair ran. An admin's doctor
    re-run writes a report without the repair's record, so a change list that
    says the document changed stands in for it."""
    record = doctor_raw.get(AUTO_REPAIR_KEY) if isinstance(doctor_raw, dict) else None
    changes = changes_raw if isinstance(changes_raw, dict) else {}
    changed = bool(changes.get("document_changed"))
    status = record.get("status") if isinstance(record, dict) else REPAIR_APPLIED if changed else None
    if status not in (REPAIR_APPLIED, REPAIR_UNCHANGED, REPAIR_FAILED):
        return None
    # An unchanged document's operations never reached it.
    operations = changes.get("operations", []) if changed else []
    findings = [_finding(finding, operations) for finding in changes.get("findings", [])]
    return RunRepairReport(
        status=status,
        found=record["findings"] if isinstance(record, dict) else len(findings),
        fixed=record["fixed"] if isinstance(record, dict) else sum(f.fixed for f in findings),
        findings=findings,
        lines_lost=changes.get("lines_lost", []) if changed else [])
