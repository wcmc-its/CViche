"""Lints for the run itself rather than anything it produced (#493).

One responsibility: whether the pipeline actually completed. Every other
domain reads an artifact as a statement about the CV -- how the source was
cut, what was extracted from it, what reached the page. This one reads the
artifacts as a statement about the RUN, and it is the only lint that does not
care what the document says.

`lint_pipeline_errors` is the quality score's cap-40 HARD-FAIL gate: a fatal
pattern (NameError, traceback) recorded in an `error` field of the JSON the
deployed scorer globs means a stage died mid-run, so whatever that stage owned
is missing from the output and no finding about the output can be trusted. It
walks the artifacts with the scorer's own iterator and predicate
(`quality_score.iter_error_fields` / `is_fatal_error_field`) so the doctor and
the score cannot disagree about whether the gate fired. The predicate exempts
a stage-3b second pass's own caught error, whatever its text (#745): that is
`lint_stage3b_second_pass_errors`'s WARN, never this gate.

The finding it emits is keyed `pipeline_errors_present`, not the function
name -- the `lint_` prefix is not a rule marker, which is why `KNOWN_LINTS` is
an explicit tuple rather than derived from names.

`lint_no_output` (#745) is dispatched by hand, like `lint_owner_contact_missing`
in the `enrichment` module: a run that reached stage 4 but produced neither a
stage-6 docx nor its render-warnings sidecar has nothing to deliver, which the
render lints' individual "skipped: missing" INFOs report too quietly to see
at a glance.

`lint_stage3b_fallback_ratio` (#810) is the same shape for a failure
`lint_pipeline_errors` cannot see: stage 3b's own batch-fallback path records
its failure as NUMBERS (`meta.stats.failed_batches`/`fallback_entries`), never
an `error` string, so a partial Bedrock outage that defaulted half a run's
classifications passed this gate clean. It reads the ratio from
`quality_score.stage3b_fallback_ratio_exceeded`, the same reason
`lint_pipeline_errors` reads its pattern from the scorer.

`lint_stage4_group_failures` (#1174) is the same shape for stage 4: a taxonomy
group whose extraction call failed (an invalid reply, a timeout, a provider
error such as a content filter) leaves `extraction_error` on its entries and
`stats.failed_batches` on the artifact, never an `error` key, so
`lint_pipeline_errors` cannot see it, and the recovery pass hides it further by
refilling the entries. It is a WARN, not an ERROR: its score cap stops short
of RED (`quality_score.STAGE4_GROUP_FAILURE_CAP`).

`lint_llm_fallback_served` (#1174) reports the success the lints above cannot
see: a Sonnet-5 call that ended content_filtered and was answered by the
fallback model. Nothing failed, so nothing marks an error; stage 4 stamps the
entries of the group and stage 4.5 lists the calls. A WARN that caps
nothing: the call's reply parsed and validated before it reached the run, so
the score does not cap on it (#1174, Paul 2026-10-05); the finding is the
provenance record of which model answered.

`lint_stage4_unplaced_items` (#1243) is the stage-4 loss that sets no error
at all: a batch reply item numbered past its group's entries, which stage 4
can give to no entry (#1417) and so stamps on the group instead.

`lint_own_range_record_dropped` (KYRYIJ-05, #2248) is the same kind of
stamp for a record stage 4's grounding removed as another entry's
(`STAGE4_FOREIGN_RECORDS_KEY`). The stamp holds only a count, so this reads
the entry: a year inside a range the entry writes ("2019-21", "2003, 06-08")
that no kept record holds, while kept records hold both its ends, is the
year of the record that was dropped. The range reader here is its own,
wider than grounding's, so a range shape grounding does not read is the case
it still reports; a page range, a day range or an identifier is not read.

`lint_stage_failure_recorded` (#1174) reports what `lint_pipeline_errors`
cannot: a stage the driver recorded as failed in the stage-error record
(#745), which the quality score reads for its fatal gate but the doctor never
did. It is how a missing stage-4.5 research summary is told apart from a CV
with no research content. The web driver records a stage-4.5 failure
non-fatal and carries on (#1174), so for that stage it is a WARN.

`lint_research_summary_call_failed` (#1174) is the failure stage 4.5 survives
on its own: a call that raised on every model tried, recorded in the stage's
artifact rather than the stage-error record because the stage itself did not
raise.

The transitive-exclusivity fixpoint returned no exclusive helpers at all: this
domain's only external references are `Dict`/`List`, `_finding`, and the two
scorer names, all of which already live outside `run_doctor.py`. Nothing moved
to `doctor.shared`. Bodies are unmodified; `run_doctor` re-exports the name it
exported before.
"""

import re
from collections.abc import Iterator, Mapping
from datetime import date

from unified_pipeline.llm_provenance import (
    STAGE4_5_CALL_FAILURES_KEY,
    STAGE4_5_CALL_SUMMARY,
)
from unified_pipeline.quality_score import (
    NO_OUTPUT_CAP,
    STAGE3B_FALLBACK_HARD_FAIL_CAP,
    STAGE3B_SECOND_PASS_KEYS,
    STAGE4_GROUP_FAILURE_CAP,
    FallbackServedCall,
    is_fatal_error_field,
    iter_error_fields,
    llm_fallback_served,
    no_output_produced,
    stage3b_fallback_ratio_exceeded,
    stage4_group_failures,
)
from unified_pipeline.stage4.schemas import (
    STAGE4_FOREIGN_RECORDS_KEY,
    STAGE4_RECORDS_KEY,
    STAGE4_UNPLACED_ITEMS_KEY,
)
from unified_pipeline.stage_errors import CallFailure, StageError

from ..shared import _finding

#: own_range_record_dropped's severity: INFO, since it fires on 2 entries in
#: all of ~/cviche-local (both real), too few to earn a WARN (ORD-1 in
#: doctor/PRECISION.md), and how much of the entry's text its evidence quotes.
_OWN_RANGE_RECORD_DROPPED_SEVERITY = "INFO"
_OWN_RANGE_EVIDENCE_CHARS = 120

#: The stage id the drivers record for the research-summary stage.
STAGE_4_5_ID = "4.5"

#: The template section the stage-4.5 research summary fills, as a reader finds it.
RESEARCH_ACTIVITIES_SECTION = "Research Activities"


# --------------------------------------------------------------------------
# The cap-40 HARD-FAIL gate: a stage died mid-run.


def lint_pipeline_errors(artifacts: dict[str, dict]) -> list[dict]:
    """The quality score's cap-40 hard-fail gate: an ``error`` field somewhere
    in the run's artifacts carries a fatal pattern (NameError, traceback), so a
    stage died mid-run and whatever it owned is missing from the output. The
    predicate and the walk are the scorer's own
    (quality_score.is_fatal_error_field / iter_error_fields), which never
    count a stage-3b second pass's own caught error (#745).

    ``artifacts`` is keyed by stage label and the caller narrows it to exactly
    the JSON the deployed scorer reads, so the cap this finding names is the
    cap those artifacts actually produce."""
    fatal: list[str] = []
    for label in sorted(artifacts):
        for path, value in iter_error_fields(artifacts[label], label):
            if is_fatal_error_field(label, path, value):
                fatal.append(f"{path}: {value[:120]}")
    if not fatal:
        return []
    return [_finding(
        "pipeline_errors_present", "ERROR",
        f"HARD-FAIL gate 'Pipeline/API errors present': {len(fatal)} fatal "
        f"error field(s) recorded in the run artifacts — the quality score is "
        f"capped at 40 (RED, do not deliver)",
        fatal[:5])]


# --------------------------------------------------------------------------
# The cap-40 HARD-FAIL gate: stage 3b's own batch-fallback ratio (#810).


def lint_stage3b_fallback_ratio(stage_3b: dict) -> list[dict]:
    """The quality score's stage3b_fallback_ratio hard-fail gate: a large
    share of stage 3b's classification batches failed and fell back to
    default codes, or a large share of its entries carry a default code --
    recorded as NUMBERS (`meta.stats.failed_batches`/`fallback_entries`),
    never an `error` string, so `lint_pipeline_errors` above cannot see it
    (#810 -- web30 lost 41 of 83 batches and scored 91 GREEN, doctor WARN
    only). Missing counters (an artifact from before this stat existed) is
    not a finding, not a crash -- `stage3b_fallback_ratio_exceeded` returns
    False on them."""
    exceeded, detail = stage3b_fallback_ratio_exceeded(stage_3b)
    if not exceeded:
        return []
    return [_finding(
        "stage3b_fallback_ratio", "ERROR",
        f"HARD-FAIL gate 'stage-3b fallback ratio': {detail} — the quality "
        f"score is capped at {STAGE3B_FALLBACK_HARD_FAIL_CAP} (RED, do not "
        f"deliver)",
        [detail])]


# --------------------------------------------------------------------------
# Stage 3b's two second-pass LLM stages that degrade silently (#818).
# `quality_score.STAGE3B_SECOND_PASS_KEYS` names them: both catch their own
# exception, keep the first pass's classifications and record `error` -- the
# run continues, so the failure is a WARN, not a gate (#745).


def lint_stage3b_second_pass_errors(stage_3b: dict) -> list[dict]:
    """A stage-3b second pass (`t_validation`, `fragment_reconnection`)
    recorded a non-null `error` in `meta.stats`: it failed and left every
    entry as the first pass classified it, so the T entries it should have
    reclassified or reconnected are still T. This is the only finding such an
    error gets: `lint_pipeline_errors` and the score's cap never count it,
    whatever its text (#745, option A, decided 2026-10-30). WARN: the run
    completes and the first pass's output is intact. Error text is truncated
    like `lint_pipeline_errors`'s evidence."""
    meta = stage_3b.get("meta") if isinstance(stage_3b, dict) else None
    stats = meta.get("stats") if isinstance(meta, dict) else None
    if not isinstance(stats, dict):
        return []
    errored = []
    for key in STAGE3B_SECOND_PASS_KEYS:
        section = stats.get(key)
        error = section.get("error") if isinstance(section, dict) else None
        if error:
            errored.append(f"meta.stats.{key}.error: {str(error)[:120]}")
    if not errored:
        return []
    return [_finding(
        "stage3b_second_pass_error", "WARN",
        f"{len(errored)} stage-3b second pass(es) errored and left their "
        f"entries unchanged (T entries stay T / fragments stay unreconnected)",
        errored)]


# --------------------------------------------------------------------------
# The cap-84 gate: a stage-4 extraction group failed (#1174).


def lint_stage4_group_failures(stage_4: dict) -> list[dict]:
    """The quality score's stage-4 group-failure gate: an extraction call for a
    taxonomy group failed, so its entries were written empty and the recovery
    pass had to retry them. `quality_score.stage4_group_failures` reads the
    artifact for both, so the doctor reports the gate rather than a second
    definition of it.

    WARN, not ERROR: the cap keeps the run out of GREEN (84) but does not put
    it in the RED do-not-deliver band, and a group the recovery pass rescued
    is still a delivered document. Evidence names the taxonomy codes, so the
    reader knows which section to check. An artifact with no such failure, or
    from before the stage recorded one, is not a finding."""
    failures = stage4_group_failures(stage_4)
    if failures is None:
        return []
    codes = ", ".join(f"{code}={n}" for code, n in failures.entries_by_code.items())
    errors = ", ".join(f"{error}={n}" for error, n in failures.errors.items())
    evidence = [
        f"taxonomy codes (entries): {codes or 'none'}",
        f"errors (entries): {errors or 'none'}",
        f"stats.failed_batches={failures.failed_batches}",
    ]
    return [_finding(
        "stage4_group_failures", "WARN",
        f"stage-4 extraction failed for a taxonomy group: {failures.entries_failed} "
        f"entries lost their first extraction, the recovery pass rescued "
        f"{failures.entries_rescued} and left {failures.entries_unrecovered} without "
        f"extracted fields — the quality score is capped at "
        f"{STAGE4_GROUP_FAILURE_CAP} (never GREEN)",
        evidence)]


# --------------------------------------------------------------------------
# Reply items stage 4 could place in no entry (#1243).

#: Entry starts shown per taxonomy code in the evidence.
_UNPLACED_ENTRIES_SHOWN = 8


def _unplaced_by_code(stage_4: dict) -> dict[str, tuple[int, list[object]]]:
    """`{code: (items left out, element_idx_start of each stamped entry)}`.
    Stage 4 stamps the same count on every entry of the group, so the count
    is the largest stamp the code carries, not their sum."""
    out: dict[str, tuple[int, list[object]]] = {}
    for entry in stage_4.get("entries") or []:
        count = entry.get(STAGE4_UNPLACED_ITEMS_KEY)
        if not isinstance(count, int) or count <= 0:
            continue
        code = str(entry.get("taxonomy_code"))
        items, starts = out.get(code, (0, []))
        out[code] = (max(items, count), [*starts, entry.get("element_idx_start")])
    return out


def lint_stage4_unplaced_items(stage_4: dict) -> list[dict]:
    """Reply items stage 4 placed in no entry: a batch reply for a taxonomy
    group of 2+ entries numbered an item past the group's size, so its owner
    is unknowable and stage 4 left it out, stamping
    `STAGE4_UNPLACED_ITEMS_KEY` on every entry of the group (#1243, #1417).
    Each such item is a record that reached no part of the output, and
    nothing else reports it. WARN, one finding per run; the evidence names
    each code, its count and the entries to read. An artifact from before
    the stamp existed is not a finding."""
    unplaced = _unplaced_by_code(stage_4)
    if not unplaced:
        return []
    evidence = [
        f"{code}: {items} item(s) left out; entries "
        f"{', '.join(str(s) for s in starts[:_UNPLACED_ENTRIES_SHOWN])}"
        for code, (items, starts) in sorted(unplaced.items())]
    total = sum(items for items, _ in unplaced.values())
    return [_finding(
        "stage4_unplaced_items", "WARN",
        f"stage 4 left {total} reply item(s) out of {len(unplaced)} taxonomy "
        f"group(s): the reply numbered them past the group's entries, so no "
        f"entry took them and the records they hold are not in the document",
        evidence)]


# --------------------------------------------------------------------------
# A record grounding dropped as another entry's, inside the entry's own range
# (KYRYIJ-05, #2248).

#: A range the entry writes with its start in full: "2019-2021", "2019-21",
#: "2019 to 2021". Not a run of an identifier ("#2012-2016", "12:2003-08",
#: "CA2012-15", "212-2015-2018"). A short end must be past the start's own
#: two digits ("2019-03" is a month).
_OWN_RANGE_RE = re.compile(
    r"(?<![\w#:/\u2013-])(?P<start>(?:19|20)\d\d)\s*(?:[-\u2013\u2014]|\bto\b|\bthrough\b)\s*"
    r"(?P<end>(?:19|20)\d\d|\d\d)(?![\d/])", re.IGNORECASE)
#: What a page range opens with ("pp. 2003-2008"), read just before a range.
_PAGE_LEAD_RE = re.compile(r"\b(?:pp?|pages?)\.?\s*$", re.IGNORECASE)
#: A further range of a list whose century the CV leaves out, after a comma
#: or semicolon: "2003, 06-08" (NJHLUR 95). Its century is the last full year
#: written before it, and it must start after that year ("2015, 10-12 June"
#: is days).
_LISTED_SHORT_RANGE_RE = re.compile(
    r"[,;]\s*(?P<start>\d\d)\s*[-\u2013\u2014]\s*(?P<end>\d\d)(?![\d/])")
_FULL_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")
_CENTURY_DIGITS = 2
#: How far past the current year a range may end and still be dates: a CV
#: names next year's appointments, never one later ("2010; 45-49" is pages).
_LATEST_YEAR_AHEAD = 1


def _full_ranges(text: str) -> Iterator[tuple[int, int]]:
    for match in _OWN_RANGE_RE.finditer(text):
        if _PAGE_LEAD_RE.search(text, 0, match.start()):
            continue
        start, end = match["start"], match["end"]
        yield int(start), int(start[:-len(end)] + end) if len(end) < len(start) else int(end)


def _listed_ranges(text: str) -> Iterator[tuple[int, int]]:
    for match in _LISTED_SHORT_RANGE_RE.finditer(text):
        years = _FULL_YEAR_RE.findall(text, 0, match.start())
        if not years:
            continue
        century = years[-1][:_CENTURY_DIGITS]
        first = int(century + match["start"])
        if first > int(years[-1]):
            yield first, int(century + match["end"])


def _dropped_years(text: str, kept: set[int], latest: int) -> list[int]:
    """The years strictly inside a range `text` writes that `kept` lacks, for
    a range that reads as dates: it ends no later than `latest`, and kept
    records hold both its first and its last year. A range whose ends no
    record holds is pages, days or an identifier, not the entry's records."""
    missing: set[int] = set()
    for first, last in (*_full_ranges(text), *_listed_ranges(text)):
        if last <= latest and first in kept and last in kept:
            missing.update(set(range(first + 1, last)) - kept)
    return sorted(missing)


def _strings_of(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings_of(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings_of(item)


def _kept_years(fields: Mapping[str, object]) -> set[int]:
    """The years the entry's kept records stand for: each record's years
    and every year between its first and its last (a start and an end date).
    Nothing for an entry with no record list: one record spans every year
    between its own ends, so it holds every year inside a range it ends."""
    records = fields.get(STAGE4_RECORDS_KEY)
    if not isinstance(records, list):
        return set()
    held: set[int] = set()
    for record in records:
        years = [int(year) for text in _strings_of(record) for year in _FULL_YEAR_RE.findall(text)]
        if years:
            held.update(range(min(years), max(years) + 1))
    return held


def lint_own_range_record_dropped(stage_4: dict, current_year: int | None = None) -> list[dict]:
    """A record stage 4's grounding dropped as another entry's
    (`STAGE4_FOREIGN_RECORDS_KEY`) when a year inside a range the entry
    itself writes is held by none of its kept records (KYRYIJ-05, #2248:
    "March 2019-21" over three meetings kept 2019 and 2021, and lost 2020
    because an abstract entry also states 2020). The stamp counts the
    dropped records but does not keep them, so the missing interior year is
    the evidence that one was the entry's own. A range ending after next
    year is not dates; `current_year` defaults to this year (§7.4: tests
    pass it). One INFO finding per entry."""
    year = current_year if current_year is not None else date.today().year
    latest = year + _LATEST_YEAR_AHEAD
    findings = []
    for entry in stage_4.get("entries") or []:
        dropped = entry.get(STAGE4_FOREIGN_RECORDS_KEY)
        if isinstance(dropped, bool) or not isinstance(dropped, int) or dropped <= 0:
            continue
        fields = entry.get("extracted_fields") or {}
        missing = _dropped_years(str(entry.get("text") or ""), _kept_years(fields), latest)
        if not missing:
            continue
        findings.append(_finding(
            "own_range_record_dropped", _OWN_RANGE_RECORD_DROPPED_SEVERITY,
            f"entry {entry.get('element_idx_start')} ({entry.get('taxonomy_code')}): stage 4 "
            f"dropped {dropped} record(s) as another entry's, and no kept record holds "
            f"{', '.join(map(str, missing))}, inside a range this entry writes -- the "
            f"record for that year is not in the document",
            [str(entry.get("text") or "")[:_OWN_RANGE_EVIDENCE_CHARS]]))
    return findings


# --------------------------------------------------------------------------
# The cap-20 HARD-FAIL gate: no stage-6 output at all (#745).


def lint_no_output(has_stage4: bool, has_docx: bool, has_report: bool) -> list[dict]:
    """The quality score's no_output hard-fail gate: a run that reached
    stage 4 (so classification/extraction actually happened) but produced
    NEITHER a stage-6 docx nor its render-warnings sidecar has nothing to
    deliver -- the single most severe outcome a run can have (#745 comment,
    2026-09-12: web204 lost stage 6 to #812, scored 88 GREEN, and the doctor
    only logged the absence at INFO).

    This is dispatched by hand from `run_doctor()`, not through
    `LINT_REGISTRY`, because its three booleans are artifact PATHS, not
    loaded artifact CONTENT -- the registry's `_ready()` convention is for
    the latter. It runs alongside, not instead of, the ordinary 'skipped:
    missing stage_6_docx'/'missing stage_6_report' INFO the render lints
    already emit for each artifact individually. The absence condition itself
    is `quality_score.no_output_produced` (round-2 N4), the same predicate
    `score_no_output` calls, so the two hard-fail gates cannot drift apart on
    what counts as 'nothing to deliver'."""
    if has_stage4 and no_output_produced(has_docx=has_docx, has_report=has_report):
        return [_finding(
            "no_output", "ERROR",
            f"HARD-FAIL gate 'No output produced': neither a stage-6 docx "
            f"nor its render-warnings report exists for this run — the "
            f"quality score is capped at {NO_OUTPUT_CAP} (RED, do not "
            f"deliver)")]
    return []


# --------------------------------------------------------------------------
# A call the content-filter fallback served (#1174).


def lint_llm_fallback_served(stage_4: dict, stage_4_5: dict | None = None,
                             prompt_log_calls: list[FallbackServedCall] | None = None) -> list[dict]:
    """A Sonnet-5 call ended content_filtered and the fallback model answered
    it, so the output of that section came from a model the stage was not
    tuned on. One finding per section, so the evidence names which section to
    check.

    WARN, and the quality score does not cap on it (#1174): the call succeeded
    and its reply parsed, so this records provenance, not a defect.
    ``stage_4_5`` is optional because a run may have no research-summary
    artifact; an artifact from before the stage recorded provenance is not a
    finding. ``prompt_log_calls`` (`prompt_log_fallback_served`) adds one
    finding per stage for the calls no artifact records."""
    return [
        _finding(
            "llm_fallback_served", "WARN",
            f"stage {call.stage} {call.section}: the content filter blocked the "
            f"primary model and {call.model} answered ({call.count} {call.unit}); "
            f"the call succeeded, so the quality score is not capped",
            [call.describe()])
        for call in llm_fallback_served(stage_4, stage_4_5) + list(prompt_log_calls or [])]


# --------------------------------------------------------------------------
# A stage the driver recorded as failed (#1174, #745).


def _stage_failure_message(record: StageError) -> str:
    """What the failed stage owned, in the reader's terms."""
    cause = f"{record.exception_type}: {record.message[:120]}"
    if record.stage == STAGE_4_5_ID:
        return (f"stage 4.5 failed ({cause}): the {RESEARCH_ACTIVITIES_SECTION} section has no "
                f"research summary because the stage raised, not because the CV has no research content")
    return f"stage {record.stage} failed ({cause}): whatever it owned is missing from the output"


def lint_stage_failure_recorded(records: list[StageError]) -> list[dict]:
    """A stage the driver recorded as failed in ``<uid>_stage_errors.json``
    (#745). `quality_score.score_pipeline_errors` reads the same record and
    treats a fatal one as the cap-40 hard fail, which `lint_pipeline_errors`
    (an `error`-field scan) never saw, so a run could score RED with a clean
    doctor. A fatal record is an ERROR, like that gate; a non-fatal one is a
    WARN. An empty list (a clean run, or one from before the record) is not a
    finding."""
    return [
        _finding(
            "stage_failure_recorded", "ERROR" if record.fatal else "WARN",
            _stage_failure_message(record) + (
                " — the quality score treats a fatal stage failure as a hard "
                "fail (RED, do not deliver)" if record.fatal else ""),
            [f"stage={record.stage}", f"exception={record.exception_type}",
             f"fatal={record.fatal}"])
        for record in records]


# --------------------------------------------------------------------------
# A stage-4.5 call that failed on every model tried (#1174).


def _call_failure_message(failure: CallFailure) -> str:
    """What the failed stage-4.5 call cost the Research Activities section."""
    if failure.call == STAGE4_5_CALL_SUMMARY:
        consequence = f"the {RESEARCH_ACTIVITIES_SECTION} section has no research summary"
    else:
        consequence = (f"the CV's own {RESEARCH_ACTIVITIES_SECTION} text was not scored, "
                       f"so a summary was generated in its place")
    return (f"stage 4.5 {failure.call} call failed on every model tried ({failure.exception_type}, "
            f"stop_reason={failure.stop_reason!r}): {consequence}")


def lint_research_summary_call_failed(stage_4_5: dict) -> list[dict]:
    """A stage-4.5 LLM call that raised on every model tried, which the stage
    recorded under ``llm_call_failures`` and carried on past (#1174): a
    failed M1 relevance call leaves the CV's own Research Activities text
    unscored (a summary is generated instead), a failed generation call
    leaves the summary empty. One WARN per call, naming the section. It does
    not cap the score: the summary is one optional section. An artifact
    without the record, from before it, or malformed is not a finding."""
    raw = stage_4_5.get(STAGE4_5_CALL_FAILURES_KEY) if isinstance(stage_4_5, dict) else None
    failures = [CallFailure.from_record(r) for r in raw] if isinstance(raw, list) else []
    return [
        _finding("research_summary_call_failed", "WARN", _call_failure_message(failure),
                 [f"call={failure.call}", f"exception={failure.exception_type}",
                  f"stop_reason={failure.stop_reason}"])
        for failure in failures if failure is not None]
