"""What a corrected render lost or moved, against the document stage 6 first
built. Read by the repair loop (`auto_repair`), which tells the model once and
then withdraws the corrections that still do harm.

Documents are markdown (`docx_text.docx_markdown`), so "a line" is a paragraph
or a table row. Pure: text and entries in, findings out.
"""
import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from unified_pipeline.repair.entry_ops import (
    NEW_ID_KEY,
    PUBLICATION_CODES,
    WorkingCopy,
    as_list,
    public,
    unit,
    value_at,
)
from unified_pipeline.repair.facts import (
    TITLE_FIELDS,
    Entry,
    Op,
    entry_id,
    entry_text,
    leaves,
    letters_only,
    missing,
    stated,
    title_field,
    tokens,
)

#: A lost line with fewer facts than this is not looked for.
LINE_MIN_FACTS = 3
#: Share of a line's facts another line may lack and still be that line.
SAME_LINE_MAX_LOST = 0.05
#: Share of a line's facts a corrected entry must hold to explain its loss.
EXPLAINED_MIN_SHARE = 0.5
#: Share of a line's facts its record must state for the line to be the record's.
OWN_LINE_MIN_SHARE = 0.6
#: The same where one line goes to one record only.
ONE_RECORD_MIN_SHARE = 0.8
#: Values, and lines, quoted back to the model for one operation.
MAX_QUOTED_VALUES = 4
MAX_QUOTED_LINE_CHARS = 300

#: Words of a row's furniture, not facts whose loss withdraws a correction.
_FURNITURE = frozenset({"audience", "dates", "attended", "awarded", "paper", "presented", "presentation",
                        "written", "article"})
_FILED_BY_DATE_OR_STATUS = frozenset({"start_date", "end_date", "status", "stage4_records"})
#: Codes stage 6 files by date and status: a new date may move the record.
_REFILED_CODES = frozenset({"M2A", "M2B", "M2C", "N2", "N3A", "N3B"})

#: Operations that may leave the document as it was: the fields they write
#: need not be the ones that print.
_MAY_BE_IDLE = frozenset({"set_field", "clear_formatted", "set_hierarchy"})
#: Where a record's place stands. Records stacked in one entry often share it.
_PLACE_FIELDS = ("institution", "organization", "department", "location")

_STRUCK_RE = re.compile(r"~~.*?~~")
_STRUCK_TEXT_RE = re.compile(r"~~(.*?)~~")
_LINK_RE = re.compile(r"https?://\S+")
_LIST_NUMBER_RE = re.compile(r"^(~*)\d+\.\s", re.MULTILINE)


def _by_id(entries: Iterable[Entry]) -> dict[str, Entry]:
    return {entry_id(entry): entry for entry in entries}


def _all_facts(entry: Entry) -> str:
    """Everything the entry can print, its PubMed overlay included."""
    return entry_text(entry) + " " + json.dumps(entry.get("enrichment_data") or {}, ensure_ascii=False)


def not_printed(document: str, ops: Iterable[Op]) -> list[dict[str, Any]]:
    """Operations whose value the document does not show, with those values."""
    lines = [tokens(_STRUCK_RE.sub(" ", line)) for line in document.split("\n")]
    after: list[set[str]] = [*lines[1:], set()]
    windows = [line | following for line, following in zip(lines, after, strict=True)]
    out = []
    for op in ops:
        if op["op"] == "set_field" and op.get("value") not in (None, "") and op["field"] != "text":
            values = leaves(op["value"])
        elif op["op"] in ("add_entry", "set_code"):
            values = [v for k, v in (op.get("fields") or {}).items() if k in TITLE_FIELDS and v]
        else:
            continue
        unseen = [v for v in values if tokens(v) and not any(tokens(v) <= window for window in windows)]
        if unseen:
            out.append({"operation": public(op), "not_printed": unseen[:MAX_QUOTED_VALUES]})
    return out


def lost_lines(before: str, after: str, original: WorkingCopy, ops: Sequence[Op],
               template: Collection[str]) -> list[str]:
    """Lines of `before` gone from `after` that no corrected entry accounts for.
    A list item's number is not part of it: it changes with any item above."""
    before, after = (_LIST_NUMBER_RE.sub(r"\1", document) for document in (before, after))
    touched = {str(idx) for op in ops for idx in
               [*as_list(op.get("entry")), *as_list(op.get("duplicate_of") if op["op"] == "delete_entry" else None)]}
    cut = set().union(*(tokens(op["text"]) for op in ops if op["op"] == "cut_summary"))
    corrected = [tokens(_all_facts(e)) for e in original.entries if entry_id(e) in touched]
    kept, had = set(after.split("\n")), set(before.split("\n"))
    new = [stated(line) for line in after.split("\n") if line not in had]

    def accounted_for(line: str, facts: set[str]) -> bool:
        if any(len(missing(line, there)) <= SAME_LINE_MAX_LOST * len(facts) for there in new):
            return True
        if all(letters_only(cell) in template for cell in line.split("|") if cell.strip()):
            return True
        rest = facts - cut  # what a shortened research summary still has to say
        if len(rest) < SAME_LINE_MAX_LOST * len(facts):
            return True
        if cut and cut <= facts and any(len(rest & there) >= (1 - SAME_LINE_MAX_LOST) * len(rest) for there in new):
            return True
        return any(len(facts & held) >= EXPLAINED_MIN_SHARE * len(facts) for held in corrected)

    return [line for line in before.split("\n")
            if line not in kept and len(tokens(line)) >= LINE_MIN_FACTS and not accounted_for(line, tokens(line))]


# --- facts an edited record no longer prints ----------------------------------------

class _Line(NamedTuple):
    text: str
    live: set[str]
    struck: set[str]

    @property
    def facts(self) -> set[str]:
        return self.live | self.struck


@dataclass
class LostFacts:
    """What one edited record printed before and does not now."""
    was: str                           # a line it printed them on
    facts: set[str] = field(default_factory=set)
    #: A year, two words or an author's name went that no operation replaced;
    #: days, months and links alone are not worth undoing a correction for.
    serious: bool = False


def _line(text: str, template: Collection[str]) -> _Line:
    """A printed line's facts, without its number, web links and the
    template's own labels."""
    body = _LINK_RE.sub(" ", _LIST_NUMBER_RE.sub(r"\1", text))

    def facts(part: str) -> set[str]:
        return set().union(*(stated(cell) for cell in part.split("|") if letters_only(cell) not in template))
    return _Line(text, facts(_STRUCK_RE.sub(" ", body)), facts(" ".join(_STRUCK_TEXT_RE.findall(body))))


def _share_out(lines: Iterable[_Line], records: Mapping[str, set[str]]) -> dict[str, list[_Line]]:
    """Each line to the record, or records level with it, that state most of it."""
    out: dict[str, list[_Line]] = {}
    for line in lines:
        shares = {idx: len(line.facts & held) for idx, held in records.items()}
        best = max(shares.values(), default=0)
        if line.facts and best >= OWN_LINE_MIN_SHARE * len(line.facts):
            for idx in (i for i, share in shares.items() if share == best):
                out.setdefault(idx, []).append(line)
    return out


def _replaced(entry: Entry, ops: Iterable[Op]) -> set[str]:
    """The facts operations on this entry replaced on purpose."""
    fields = entry.get("extracted_fields") or {}
    # A stack taken apart: what goes may be the fault itself.
    out = stated(" ".join(leaves(fields))) if len(fields.get("stage4_records") or []) > 1 else set()
    for op in ops:
        if op["op"] == "set_field" and op.get("value") not in (None, ""):
            was = stated(" ".join(leaves(value_at(entry, op["field"]))))
            # Source text written again: what it still says is not replaced.
            out |= was - stated(op["value"]) if op["field"] == "text" else was
    return out


def _authors(entry: Entry) -> set[str]:
    """The words of the author list a publication's finished citation opens
    with. One lost surname makes it another person."""
    if not str(entry.get("taxonomy_code")).startswith(PUBLICATION_CODES):
        return set()
    citation = str((entry.get("extracted_fields") or {}).get("formatted_citation") or "")
    return stated(citation.split(". ")[0])


def lost_facts(before: str, after: str, original: WorkingCopy, corrected: WorkingCopy, ops: Sequence[Op],
               template: Collection[str]) -> dict[str, LostFacts]:
    """Per edited record, the facts its own source text states that `before`
    printed and `after` does not. `lost_lines` takes every line of an edited
    record as explained, so it cannot see these."""
    now = [_line(text, template) for text in set(after.split("\n")) if text.strip()]
    kept = {line.text for line in now}
    gone = [_line(text, template) for text in dict.fromkeys(before.split("\n")) if text.strip() and text not in kept]
    old, new = _by_id(original.entries), _by_id(corrected.entries)
    had = _share_out([line for line in gone if len(line.facts) > 1],
                     {idx: stated(_all_facts(e)) for idx, e in old.items()})
    has = _share_out(now, {idx: stated(_all_facts(e)) | (stated(_all_facts(old[idx])) if idx in old else set())
                           for idx, e in new.items()})
    # Words that went to another edited record. A date must stay with its own.
    moved = {word for op in ops for line in has.get(unit(op), []) for word in line.live if not word.isdigit()}

    out: dict[str, LostFacts] = {}
    for idx in dict.fromkeys(str(op["entry"]) for op in ops if op.get("entry") is not None):
        if idx not in old or idx not in new or idx not in had:
            continue  # added, or deleted: `entry_ops` judged that
        text = _LINK_RE.sub(" ", str(old[idx].get("text")))
        says = set().union(*(stated(c) for c in re.split(r"[|\n\t]", text) if letters_only(c) not in template))
        own = [*has.get(idx, []), *(line for line in now if len(line.facts & says) >= ONE_RECORD_MIN_SHARE * len(says))]
        live = set().union(*(line.live for line in own))
        shown = live.union(*(line.struck for line in own))
        excused = _replaced(old[idx], [op for op in ops if str(op.get("entry")) == idx]) | _FURNITURE | moved
        for line in had[idx]:
            lost = {word for word in ((line.live & says) - live) | ((line.struck & says) - shown)
                    if len(word) > 1 or word.isdigit()}
            if not lost:
                continue
            record = out.setdefault(idx, LostFacts(line.text[:MAX_QUOTED_LINE_CHARS]))
            record.facts |= lost
            weighty = {word for word in lost - excused if not word.isdigit() or len(word) == 4}
            record.serious = (record.serious or len(weighty) > 1 or any(word.isdigit() for word in weighty)
                              or bool(weighty & _authors(old[idx])))
    return out


def split_losses(original: WorkingCopy, corrected: WorkingCopy, ops: Sequence[Op],
                 quotes: Mapping[str, str]) -> dict[str, set[str]]:
    """Per entry that held several records, the words of a place they share
    that a correction took from a record its finding does not quote. Moving
    one of two stacked jobs must leave the other its employer. A name the same
    finding wrote in another entry's blank place was in the wrong record, and
    is not lost."""
    old, new = _by_id(original.entries), _by_id(corrected.entries)
    out: dict[str, set[str]] = {}
    for idx in dict.fromkeys(str(op["entry"]) for op in ops if op["op"] == "set_field"):
        records = _records(old[idx]) if idx in old and idx in new else []
        quoted = tokens(" ".join(quotes.get(str(op.get("finding")), "") for op in ops if str(op.get("entry")) == idx))
        findings = {op.get("finding") for op in ops if str(op.get("entry")) == idx}
        moved = [tokens(op.get("value") or "") for op in ops
                 if op["op"] == "set_field" and str(op["entry"]) != idx and op.get("finding") in findings
                 and str(op["entry"]) in old and op["field"].split(".")[-1] in _PLACE_FIELDS
                 and not leaves(value_at(old[str(op["entry"])], op["field"]))]
        for record in records if len(records) > 1 else []:
            title = title_field(record)
            if title is None or tokens(record[title]) <= quoted:
                continue
            now = next((r for r in _records(new[idx]) if tokens(r.get(title)) == tokens(record[title])), None)
            for name in _PLACE_FIELDS if now is not None else ():
                was, left = tokens(record.get(name) or ""), tokens(now.get(name) or "")
                lost = (was - tokens(" ".join(leaves(now)))) & stated(old[idx].get("text"))
                if left < was and len(lost) > 1 and not any(lost <= words for words in moved):
                    out.setdefault(idx, set()).update(lost)
    return out


def _records(entry: Entry) -> list[dict[str, Any]]:
    """The records an entry prints: its stage-4 list, or its own fields."""
    fields = entry.get("extracted_fields") or {}
    return [r for r in fields.get("stage4_records") or [fields] if isinstance(r, dict)]


# --- edited records that print somewhere else ------------------------------------------

class _Placed(NamedTuple):
    """A line and the template heading it stands under."""
    text: str
    heading: str | None


def _placed_lines(document: str, template: Collection[str]) -> list[_Placed]:
    out: list[_Placed] = []
    heading = None
    for line in document.split("\n"):
        letters = letters_only(line)
        if letters and "|" not in line and letters in template:
            heading = letters
        elif letters:
            out.append(_Placed(line, heading))
    return out


def _one_each(lines: Iterable[_Placed], records: Mapping[str, Entry]) -> dict[str, list[_Placed]]:
    """Each line to the one record that states most of it; of two that do, to
    the shorter."""
    held = {idx: stated(entry_text(entry)) for idx, entry in records.items()}
    out: dict[str, list[_Placed]] = {}
    for line in lines:
        facts = stated(line.text)
        if len(facts) < 2 or not held:
            continue
        idx = max(held, key=lambda i: (len(facts & held[i]), -len(held[i]), i))
        if len(facts & held[idx]) >= ONE_RECORD_MIN_SHARE * len(facts):
            out.setdefault(idx, []).append(line)
    return out


def _spilled_value(was: str, now: str, ops: Sequence[Op], entry: Entry) -> str | None:
    """A cell that was blank and now holds part of a value an operation wrote,
    in rows of one shape: stage 6 cuts an award's name at its last comma."""
    old_cells, new_cells = was.split("|"), now.split("|")
    if len(old_cells) != len(new_cells) or len(new_cells) < 3:
        return None
    wrote = [tokens(value) for op in ops for value in leaves(op.get("value"))]
    own = [tokens(value) for value in leaves(entry.get("extracted_fields"))]
    spilled = None
    for old_cell, new_cell in zip(old_cells, new_cells, strict=True):
        facts = tokens(new_cell)
        if tokens(old_cell) - {"n"} or not facts or all(word.isdigit() for word in facts) or facts in own:
            continue
        if any(facts < value for value in wrote):
            spilled = new_cell.strip()
    return spilled


def misplaced(before: str, after: str, original: WorkingCopy, corrected: WorkingCopy, ops: Sequence[Op],
              template: Collection[str]) -> dict[str, str]:
    """Why, per record whose fields were corrected and that now prints in
    another section, or fills a column no operation named."""
    had, has = _placed_lines(before, template), _placed_lines(after, template)
    had_text, has_text = {line.text for line in had}, {line.text for line in has}
    old, new = _by_id(original.entries), _by_id(corrected.entries)
    was_at = _one_each([line for line in had if line.text not in has_text], old)
    is_at = _one_each([line for line in has if line.text not in had_text], new)
    by_entry: dict[str, list[Op]] = {}
    for op in ops:
        if op.get("entry") is not None:
            by_entry.setdefault(str(op["entry"]), []).append(op)

    out = {}
    for idx, own_ops in by_entry.items():
        if idx not in was_at or idx not in is_at or any(op["op"] != "set_field" for op in own_ops):
            continue
        may_move = (old[idx].get("taxonomy_code") in _REFILED_CODES
                    and any(op["field"].split(".")[-1] in _FILED_BY_DATE_OR_STATUS for op in own_ops))
        same_section = {line.heading for line in was_at[idx]} & {line.heading for line in is_at[idx]}
        if not same_section and not may_move:
            out[idx] = "it moved to another section, which only set_code or set_hierarchy may do"
            continue
        spilled = _spilled_value(was_at[idx][0].text, is_at[idx][0].text, own_ops, new[idx])
        if spilled is not None:
            out[idx] = f"part of a value you wrote, {spilled[:60]!r}, printed in another column that was blank"
    return out


# --- corrections that change nothing --------------------------------------------------

def perhaps_idle(before: str, after: str, original: WorkingCopy, corrected: WorkingCopy, ops: Sequence[Op],
                 template: Collection[str]) -> list[tuple[str, str]]:
    """(finding, record) whose corrections may not show: no line of the record
    changed or moved, or a value they cleared still stands on one. Only a
    render without them tells for certain."""
    had, has = (set(_placed_lines(document, template)) for document in (before, after))
    old, new = _by_id(original.entries), _by_id(corrected.entries)
    facts = {idx: stated(_all_facts(e)) | (stated(_all_facts(old[idx])) if idx in old else set())
             for idx, e in new.items()}
    changed = _share_out([_line(text, template) for text in {x.text for x in had} ^ {x.text for x in has}], facts)
    moved = _share_out([_line(line.text, template) for line in had ^ has], facts)
    printed = _share_out([_line(line.text, template) for line in has], facts)
    out: dict[tuple[str, str], None] = {}
    for op in ops:
        idx = str(op.get("entry"))
        if op["op"] not in _MAY_BE_IDLE or idx not in old or idx not in new:
            continue
        gone = tokens(" ".join(leaves(value_at(old[idx], op["field"])))) if (
            op["op"] == "set_field" and not leaves(op.get("value"))) else set()
        shows = moved if op["op"] == "set_hierarchy" else changed
        if idx not in shows or gone and any(gone <= line.live for line in printed.get(idx, [])):
            out[str(op.get("finding")), idx] = None
    return list(out)


def edited_ids(ops: Iterable[Op]) -> set[str]:
    """The entries these operations edited or added."""
    return {str(op.get(NEW_ID_KEY, op.get("entry"))) for op in ops
            if op.get(NEW_ID_KEY) or op.get("entry") is not None}
