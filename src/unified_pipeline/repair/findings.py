"""The doctor's model-review findings (`doctor/lints/model_review.py`) as the
repair prompt reads them: one list per section of the source CV.

Works from what a stored doctor report holds, the message and the evidence
lines, so a report read back from storage would do as well.
"""
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any

from unified_pipeline.doctor.lints.model_review import (
    ABSENT,
    KIND_LABELS,
    MODEL_REVIEW_LINT,
    SECTION_MAX_CHARS,
)
from unified_pipeline.repair.facts import Entry, tokens

_KIND_BY_LABEL = {label: kind for kind, label in KIND_LABELS.items()}
_ENTRY_EVIDENCE_RE = re.compile(r"entry ([\d.]+)")
#: Characters of an entry's text that stand in for a missing source quote.
QUOTE_MAX_CHARS = 120


@dataclass(frozen=True)
class RepairFinding:
    """One reviewed defect, with an id ("F3") the model answers by."""
    kind: str
    source_quote: str                  # ABSENT when no source record supports the output
    output_quote: str                  # ABSENT when the record is not in the document
    entries: tuple[str, ...]           # source element ids
    why: str
    report_index: int                  # its place in the doctor report's findings
    id: str = ""

    def as_prompt(self) -> dict[str, Any]:
        shown = asdict(self)
        del shown["report_index"]
        return shown


@dataclass(frozen=True)
class SectionFindings:
    """The findings one repair call answers. `section` is None for output rows
    the review could not find in the source."""
    section: str | None
    findings: tuple[RepairFinding, ...]


def share(quote: str, text: str) -> float:
    """The share of `quote`'s facts that `text` states."""
    facts = tokens(quote)
    return len(facts & tokens(text)) / len(facts) if facts else 0.0


def source_sections(markdown: str) -> list[str]:
    """The source CV cut at its headings into pieces of about SECTION_MAX_CHARS."""
    sections: list[list[str]] = [[]]
    size = 0
    for line in markdown.split("\n"):
        if size > SECTION_MAX_CHARS or (line.startswith("## ") and size > SECTION_MAX_CHARS / 2):
            sections.append([])
            size = 0
        sections[-1].append(line)
        size += len(line) + 1
    return ["\n".join(lines) for lines in sections if any(line.strip() for line in lines)]


def _plain_id(value: object) -> str:
    """An element's id as the review names it: "12.0" is 12."""
    return re.sub(r"\.0$", "", str(value))


def element_texts(*artifacts: Mapping[str, Any]) -> dict[str, str]:
    """Each source element's text by its id; the first artifact that has it wins."""
    texts: dict[str, str] = {}
    for artifact in artifacts:
        entries: Sequence[Entry] = artifact.get("entries") or []
        for entry in entries:
            texts.setdefault(_plain_id(entry.get("element_idx_start")), entry.get("text") or "")
    return texts


def _quotes(kind: str, quotes: Sequence[str], ids: Sequence[str], source: str, document: str) -> tuple[str, str]:
    """(source quote, output quote) out of the evidence, which holds the output
    quote first and leaves out one that is empty."""
    if len(quotes) > 1:
        return quotes[1], quotes[0]
    if not quotes:
        return "", ""
    if not ids:
        return ABSENT, quotes[0]
    if kind != "record_lost" and share(quotes[0], document) > share(quotes[0], source):
        return "", quotes[0]
    return quotes[0], ABSENT


def read_finding(finding: Mapping[str, Any], index: int, texts: Mapping[str, str], source: str,
                 document: str) -> RepairFinding | None:
    """A doctor finding as the prompt reads it; None for one that names no
    defect (another lint's, or the review's note of what it did not check)."""
    label, _, why = str(finding.get("message")).partition(": ")
    if finding.get("lint") != MODEL_REVIEW_LINT or label not in _KIND_BY_LABEL:
        return None
    evidence = [str(line) for line in finding.get("evidence") or []]
    named = [_ENTRY_EVIDENCE_RE.fullmatch(line) for line in evidence]
    ids = tuple(match[1] for match in named if match)
    kind = _KIND_BY_LABEL[label]
    source_quote, output_quote = _quotes(
        kind, [line for line, match in zip(evidence, named, strict=True) if not match], ids, source, document)
    if ids and not source_quote:
        source_quote = next((texts[i][:QUOTE_MAX_CHARS] for i in ids if texts.get(i)), "")
    return RepairFinding(kind, source_quote, output_quote, ids, why, index)


def _section_of(finding: RepairFinding, texts: Mapping[str, str], sections: Sequence[str]) -> int:
    """The section that holds most of the entries named, by their text, and of
    the quote; of two that hold as much, the shorter."""
    wanted = [texts[i] for i in finding.entries if texts.get(i)] or [finding.source_quote]

    def fit(k: int) -> tuple[float, int]:
        held = sum(share(text, sections[k]) for text in wanted) + share(finding.source_quote, sections[k])
        return held, -len(sections[k])
    return max(range(len(sections)), key=fit)


def by_section(report_findings: Sequence[Mapping[str, Any]], texts: Mapping[str, str], source: str,
               document: str) -> list[SectionFindings]:
    """The report's review findings, numbered F1, F2, ... in the order their
    sections stand in the CV, then those with no source record."""
    sections = source_sections(source)
    groups: list[list[RepairFinding]] = [[] for _ in range(len(sections) + 1)]
    for index, reported in enumerate(report_findings):
        finding = read_finding(reported, index, texts, source, document)
        if finding is None:
            continue
        absent = finding.source_quote == ABSENT or not sections
        groups[-1 if absent else _section_of(finding, texts, sections)].append(finding)
    out, number = [], 0
    for section, group in zip([*sections, None], groups, strict=True):
        named = []
        for finding in group:
            number += 1
            named.append(replace(finding, id=f"F{number}"))
        if named:
            out.append(SectionFindings(section, tuple(named)))
    return out
