"""The automatic repair in a web run (`unified_pipeline.repair.auto_repair`):
what it corrects, and how its document becomes the run's.

The orchestrator calls these between the doctor's review and "complete", off
the event loop. `repair_run` writes only under its work directory, so a repair
that is abandoned or fails leaves the run's own files as stage 6 wrote them;
`install` then puts the corrected document in their place.
"""
import json
import os
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from app.services.artifact_service import UNREPAIRED_DOCX_SUFFIX
from unified_pipeline.doctor.lints.model_review import MODEL_REVIEW_LINT
from unified_pipeline.llm_client import LlmUsage, call_llm
from unified_pipeline.repair.auto_repair import (
    REPAIR_STAGE,
    RepairInputs,
    RepairOutcome,
    repair_cv,
)
from unified_pipeline.repair.prompts import REPAIR_PROMPT_SHA256
from unified_pipeline.run_doctor import REPAIR_CHANGES_SUFFIX, findings_payload

FINISHED_DOCX_SUFFIX = "_wcm.docx"

#: The doctor report's record of the repair, beside its "model_review".
AUTO_REPAIR_KEY = "auto_repair"
REPAIR_APPLIED = "applied"
REPAIR_UNCHANGED = "unchanged"         # nothing to correct, or nothing kept
REPAIR_FAILED = "failed"               # the document is the one stage 6 first built


class RenderStage6(Protocol):
    """`run_stage6` as the run first called it, but for its input, output and
    usage: same options, same source CV, same answers from the model."""

    def __call__(self, *, input_path: str, output_path: str, verbose: bool, llm_usage: LlmUsage) -> str: ...


class FirstRender(NamedTuple):
    """How stage 6 built this run's document."""
    render: RenderStage6
    entries_json: Path
    template: Path


def repair_run(first: FirstRender, paths: Mapping[str, Path], uid: str, source_docx: Path, report: Mapping[str, Any],
               usage: LlmUsage, work_dir: Path, check: Callable[[], None]) -> RepairOutcome | None:
    """Repair the document at ``paths['6']`` from the doctor's ``report``.
    ``paths`` is the orchestrator's output path per stage."""
    def render(entries_json: Path, document: Path) -> None:
        first.render(input_path=str(entries_json), output_path=str(document), verbose=False, llm_usage=usage)

    inputs = RepairInputs(uid=uid, entries_json=first.entries_json, document=paths["6"], source_docx=source_docx,
                          template=first.template, stage_2_json=paths["2"], summary_json=paths["4.5"])
    return repair_cv(inputs, report["findings"], render=render, call=call_llm, usage=usage,
                     work_dir=work_dir, check=check)


def write_changes(finished: Path, changes: Mapping[str, Any]) -> Path:
    """Write the list of changes beside the run's document, for staff and for
    the doctor's checks."""
    path = finished.with_name(finished.name.removesuffix(FINISHED_DOCX_SUFFIX) + REPAIR_CHANGES_SUFFIX)
    path.write_text(json.dumps(changes, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def no_changes(uid: str) -> dict[str, Any]:
    """The list before any repair. Written as soon as stage 6 has built a
    document, over the list that a retried run's earlier document left."""
    return {"document_uid": uid, "document_changed": False, "findings": [], "operations": [], "entries": []}


def install(repaired: Path, finished: Path, changes: Mapping[str, Any]) -> list[Path]:
    """Make ``repaired`` the run's document and ``changes`` its list: keep the first one for staff as
    ``<uid>_unrepaired.docx``, then move the repaired one and its sidecars into
    place, the document last. Returns every file written. Each file is replaced
    whole, so a reader never sees half of one."""
    unrepaired = finished.with_name(finished.name.removesuffix(FINISHED_DOCX_SUFFIX) + UNREPAIRED_DOCX_SUFFIX)
    shutil.copy2(finished, unrepaired)
    write_changes(repaired, changes)
    sidecars = [path for path in sorted(repaired.parent.iterdir()) if path != repaired]
    placed = [finished.with_name(path.name) for path in [*sidecars, repaired]]
    for source, target in zip([*sidecars, repaired], placed, strict=True):
        os.replace(source, target)
    return [unrepaired, *placed]


def repaired_report(first: Mapping[str, Any], rerun: Mapping[str, Any], fixed: frozenset[int]) -> dict[str, Any]:
    """The doctor's report on the finished CV: the free checks as ``rerun`` on
    it, and of the first report's model review what the repair did not fix.
    The review is paid for once, so its cost stays the first report's."""
    still_open = [finding for position, finding in enumerate(first["findings"])
                  if finding["lint"] == MODEL_REVIEW_LINT and position not in fixed]
    findings = [finding for finding in rerun["findings"] if finding["lint"] != MODEL_REVIEW_LINT] + still_open
    return {**rerun, **findings_payload(findings), "model_review": first.get("model_review")}


def repair_record(status: str, usage: LlmUsage, outcome: RepairOutcome | None = None) -> dict[str, Any]:
    """What the report says of the repair: which call wrote it, what it cost
    and how many of the review's findings it closed."""
    findings = outcome.changes["findings"] if outcome is not None else []
    return {"stage": REPAIR_STAGE, "prompt_sha256": REPAIR_PROMPT_SHA256, "status": status,
            "findings": len(findings), "fixed": len(outcome.fixed) if outcome is not None else 0,
            "cost": round(usage.cost, 6), **usage.token_totals()}
