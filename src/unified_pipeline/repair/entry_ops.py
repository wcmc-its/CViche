"""The corrections the automatic repair may make to the entries stage 6 renders
from, and the checks each one has to pass first.

The model writes operations (`prompts.REPAIR_PROMPT` lists them); nothing it
writes is taken on trust. `apply_guarded` applies the ones `refusal` finds no
fault with and returns the rest with the reason, which goes back to the model
once. An operation that names no entry, a field no renderer reads, or a value
the source CV does not state for that record is refused, never half applied.

Data in, data out: no I/O, no model call. The entries passed in are never
changed in place (`WorkingCopy.apply`).
"""
import copy
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

from unified_pipeline.repair.employer_place import cities_of, seat_employers
from unified_pipeline.repair.facts import (
    TITLE_FIELDS,
    Entry,
    Op,
    Source,
    entry_id,
    entry_text,
    leaves,
    letters_only,
    missing,
    record_pairs,
    stated,
    title_field,
    tokens,
    word_pairs,
    written_pairs,
)
from unified_pipeline.stage4.schemas import STAGE4_RECORDS_KEY
from unified_pipeline.stage6.dedup import REPAIR_KEEP_KEY
from unified_pipeline.stage6.fan_out import _RENDERED_FIELDS

#: The codes stage 6 has a place for, the Appendix (T) and the passthrough
#: sections (E, G, J) included.
KNOWN_CODES = frozenset(["A", "S0", "B1", "B2", "C", "C1", "C2", "C3", "D1", "D2", "D3", "E", "F1", "F2", "G", "H", "I", "J", "K1", "K2", "K3", "K4", "K5", "L1", "L2", "L3", "M1", "M2A", "M2B", "M2C", "M2D", "N1", "N2", "N3", "N3A", "N3B", "N4", "O", "P", "Q1", "Q2", "Q3", "Q4", "Q4A", "Q4B", "Q4C", "Q4D", "R", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9", "T"])
APPENDIX_CODE = "T"
#: Codes whose rows print the entry's text, not its fields (the prompt says so too).
TEXT_CODES = frozenset({"E", "G", "J", "K2", "K3", "K4", "K5", "L1", "L2", "M1", "N1", "N4", "T"})
#: The headings the prompt lets a committee or a talk file under.
SCOPE_HEADINGS = frozenset({"Regional", "National", "International"})

#: Share of an entry's words that the one entry named as its duplicate may lack.
DUPLICATE_MAX_LOST_SHARE = 0.1
#: Share of an entry's words that new fields may drop when it changes section.
RECODE_MAX_LOST_SHARE = 0.34

#: What prints in place of an entry's fields: a stage 5c or 5d rendering, and
#: the PubMed overlay. `clear_formatted` drops them.
FORMATTED_FIELDS = ("formatted_text", "formatted_citation", "formatting_source")
#: Bibliography sections S1 to S9, which all print a `formatted_citation`.
PUBLICATION_CODES = "S"
LONGEST_INITIALS = 3
_OVERLAY_KEYS = ("enrichment_data", "enriched_fields", "enrichment_source", "reformatted_fields",
                 "in_press_note", "crossref_match")
#: Entry keys that describe one source record's history. A record cloned from
#: its sibling must not print the sibling's PubMed record or citation.
_CLONE_DROPS = (*_OVERLAY_KEYS, "enrichment_rejected", "institution_enrichment", "recovered_row", "gap_filled",
                "llm_recovery_applied", "llm_recovery_attempted", "llm_recovery_matched", "t_validation_applied",
                "stage4_records_returned", "extraction_error", "extraction_skipped", "skip_reason",
                "pre_pin_code", "pre_pin_reasoning", "taxonomy_code_original", "table_index", "row_index")
#: How B1 and C hold their dates, whether or not this CV has such an entry.
_DATES_SHAPE = {"dates_attended": {"start_date": "", "end_date": ""}}
_MISMATCH_KEYS = ("hierarchy_mismatch_flag", "hierarchy_mismatch_detail")
#: Marks an entry this package added, on the entry itself.
_ADDED_KEY = "added_by_repair"

#: On an operation: the id its new entry got. Not the model's; `public` drops it.
NEW_ID_KEY = "_idx"

#: The keys each operation must carry, and those it may. `_ANY_OP_KEYS` may
#: stand on any; where one means nothing it is ignored.
_REQUIRED = {
    "set_field": {"entry", "field", "value"},
    "set_code": {"entry", "code"},
    "set_hierarchy": {"entry", "hierarchy"},
    "add_entry": {"after", "clone_from", "text", "fields"},
    "delete_entry": {"entry", "duplicate_of"},
    "keep_entry": {"entry"},
    "clear_formatted": {"entry"},
    "cut_summary": {"text"},
}
_OPTIONAL = {"set_field": {"create"}, "set_code": {"fields"}, "add_entry": {"code", "hierarchy"}}
_ANY_OP_KEYS = {"op", "finding", "why", "as", "duplicate_of", NEW_ID_KEY}
_ENTRY_REFERENCES = ("entry", "after", "clone_from", "duplicate_of")

_PATH_PART_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]")
#: What a malformed operation can raise while it is read; anything else is a bug.
_MALFORMED = (AttributeError, IndexError, KeyError, TypeError, ValueError)


class RefusedError(Exception):
    """An operation that cannot run as written; the message is the reason."""


class Dropped(NamedTuple):
    """An entry stage 6 left out as a copy of another."""
    idx: str
    code: str
    text: str
    kept_idx: str
    kept_text: str


class Refused(NamedTuple):
    """An operation that was not applied, and why."""
    op: object
    reason: str


@dataclass
class WorkingCopy:
    """What stage 6 renders one CV from, as corrected so far."""
    artifact: dict[str, Any]           # stage 6's input JSON; only "entries" is ever replaced
    summary: str = ""                  # the generated research summary
    dropped: list[Dropped] = field(default_factory=list)

    @property
    def entries(self) -> list[Entry]:
        return self.artifact["entries"]

    def find(self, idx: object, what: str = "entry") -> int:
        """The position of the one entry `idx` names. Ids are compared as
        written: 423 and "423" name 423; "423.0", a table row, is another."""
        if isinstance(idx, bool) or not isinstance(idx, (int, float, str)):
            raise RefusedError(f"{what} {idx!r}: must be an entry's idx (number or string)")
        hits = [i for i, entry in enumerate(self.entries)
                if entry.get("element_idx_start") is not None and entry_id(entry) == str(idx)]
        if len(hits) != 1:
            raise RefusedError(f"{what} {idx!r}: {len(hits) or 'no'} entries have that idx")
        return hits[0]

    def entry(self, idx: object, what: str = "entry") -> Entry:
        return self.entries[self.find(idx, what)]

    def draft(self, idx: object = None) -> WorkingCopy:
        """A copy whose list, and the one entry `idx` names, may be changed."""
        entries = list(self.entries)
        if idx is not None:
            at = self.find(idx)
            entries[at] = copy.deepcopy(entries[at])
        return replace(self, artifact={**self.artifact, "entries": entries})


@dataclass(frozen=True)
class CvFacts:
    """What the checks hold a correction against."""
    source: Source
    headings: frozenset[str]           # every heading the entries file under
    template: frozenset[str]           # `docx_text.template_labels`


def as_list(value: object) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


# --- paths into an entry ---------------------------------------------------------

def parse_path(path: object) -> list[str | int]:
    """'extracted_fields.stage4_records[0].role' as its keys and indexes."""
    if not isinstance(path, str) or not path:
        raise RefusedError(f"field must be a non-empty string, got {path!r}")
    parts: list[str | int] = []
    for chunk in path.split("."):
        found = list(_PATH_PART_RE.finditer(chunk))
        if not chunk or "".join(match[0] for match in found) != chunk:
            raise RefusedError(f"bad field path {path!r}")
        parts += [match[1] if match[1] is not None else int(match[2]) for match in found]
    return parts


def value_at(entry: Entry, path: object) -> object:
    """What stands at `path`, or None when nothing does."""
    node: Any = entry
    try:
        for part in parse_path(path):
            node = node[part]
    except (RefusedError, KeyError, IndexError, TypeError):
        return None
    return node


def _holds(node: object, parts: Sequence[str | int]) -> bool:
    """Whether the path exists, whatever the record index."""
    for part in parts:
        if isinstance(part, str) and isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(part, int) and isinstance(node, list) and node:
            node = node[0]
        else:
            return False
    return True


def _a_peer_has(entries: Sequence[Entry], code: object, parts: Sequence[str | int]) -> bool:
    """Whether some entry with this code carries this field."""
    return any(entry.get("taxonomy_code") == code and _holds(entry, parts) for entry in entries)


# --- applying one operation -------------------------------------------------------

def _set_path(entries: Sequence[Entry], entry: Entry, path: object, value: object, create: bool) -> None:
    parts = parse_path(path)
    node: Any = entry
    for i, part in enumerate(parts[:-1]):
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            raise RefusedError(f"field path {path!r} breaks at {parts[:i + 1]!r} (no such container)") from None
    leaf = parts[-1]
    if isinstance(leaf, int):
        if not isinstance(node, list) or leaf >= len(node):
            raise RefusedError(f"index {leaf} out of range in {path!r}")
    elif not isinstance(node, dict):
        raise RefusedError(f"{path!r}: its parent is not an object")
    elif leaf not in node and not create and not _a_peer_has(entries, entry.get("taxonomy_code"), parts):
        raise RefusedError(f"field {path!r} does not exist on this entry or on any other "
                           f"{entry.get('taxonomy_code')} entry: no renderer would print it")
    node[leaf] = copy.deepcopy(value)


def _sync_last_record(fields: dict[str, Any], path: str) -> None:
    """An entry's scalar fields are its last stage-4 record. Keep the two
    equal, or the old scalar prints."""
    records = fields.get(STAGE4_RECORDS_KEY)
    if not isinstance(records, list) or not records or not isinstance(records[-1], dict):
        return
    if STAGE4_RECORDS_KEY in path:
        fields.update({k: v for k, v in records[-1].items() if k != STAGE4_RECORDS_KEY})
    else:
        name = path.split(".")[-1]
        if path == f"extracted_fields.{name}" and name in records[-1]:
            records[-1][name] = fields[name]
    if len(records) == 1:
        fields.pop(STAGE4_RECORDS_KEY)


#: The fields that say where an institution is; stage 5b looks them up.
_LOOKED_UP_PLACE = ("city", "state", "country", "country_code", "location")


def _set_field(work: WorkingCopy, op: Op) -> None:
    entry, path = work.entry(op["entry"]), op["field"]
    in_fields = isinstance(path, str) and path.startswith("extracted_fields.")
    name = str(path).split(".")[-1]
    printed = name == STAGE4_RECORDS_KEY or name in _RENDERED_FIELDS.get(entry.get("taxonomy_code"), ())
    known_cities = cities_of(entry)
    _set_path(work.entries, entry, path, op["value"], bool(op.get("create")) or in_fields and printed)
    if path == "extracted_fields.institution":
        entry.pop("institution_enrichment", None)
    elif name in _LOOKED_UP_PLACE and not op["value"] and entry.get("institution_enrichment"):
        # Stage 5b's lookup prints where the record's own field is blank.
        gone = _LOOKED_UP_PLACE if name == "location" else (name,)
        entry["institution_enrichment"] = {k: v for k, v in entry["institution_enrichment"].items() if k not in gone}
    if in_fields:
        _sync_last_record(entry["extracted_fields"], path)
    if name.endswith(("institution", "organization", "location", STAGE4_RECORDS_KEY)):
        seat_employers(entry, known_cities)


def _still_cites(citation: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """Whether a finished citation states every value `new` changes. Initials
    don't count: a citation writes "J. B." as "JB"."""
    changed = [value for key, value in new.items() if value != old.get(key)]
    return all(changed) and not {token for token in missing(" ".join(leaves(changed)), stated(citation))
                                 if token.isdigit() or len(token) > LONGEST_INITIALS}


def _set_code(work: WorkingCopy, op: Op) -> None:
    entry = work.entry(op["entry"])
    was, old = str(entry.get("taxonomy_code")), entry.get("extracted_fields") or {}
    if op["code"] not in KNOWN_CODES:
        raise RefusedError(f"unknown taxonomy code {op['code']!r}")
    known_cities = cities_of(entry)
    entry["taxonomy_code"] = op["code"]
    # The correction is the last word: stage 6 must not reroute it again.
    for key in (*_MISMATCH_KEYS, "taxonomy_code_original"):
        entry.pop(key, None)
    if "fields" in op:
        if not isinstance(op["fields"], dict):
            raise RefusedError("fields must be an object")
        entry["extracted_fields"] = copy.deepcopy(op["fields"])
        # A publication that only changes section keeps its citation: printed
        # from the fields it would lose its link and the authors' style.
        if was[0] == op["code"][0] == PUBLICATION_CODES and _still_cites(
                str(old.get("formatted_citation") or ""), old, op["fields"]):
            entry["extracted_fields"].update({k: old[k] for k in FORMATTED_FIELDS if k in old})
    entry["extracted_fields"] = entry.get("extracted_fields") or {}
    _sync_last_record(entry["extracted_fields"], STAGE4_RECORDS_KEY)
    if "fields" in op:
        seat_employers(entry, known_cities)


def _heading_path(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(heading, str) for heading in value):
        raise RefusedError("hierarchy must be a list of strings")
    return list(value)


def _set_hierarchy(work: WorkingCopy, op: Op) -> None:
    work.entry(op["entry"])["hierarchy"] = _heading_path(op["hierarchy"])


def _free_id(work: WorkingCopy) -> int:
    whole = [int(float(i)) for i in map(entry_id, work.entries) if re.fullmatch(r"\d+(\.\d+)?", i)]
    return max(whole, default=0) + 1


def _new_fields(work: WorkingCopy, op: Op, like: Entry, code: str) -> dict[str, Any]:
    """The fields of an added record: its own values, and blanks for the rest
    of the sibling's when it stays in the sibling's section."""
    given = op["fields"]
    if not isinstance(given, dict):
        raise RefusedError("fields must be an object")
    if "code" in op:
        return copy.deepcopy(given)
    blank = {k: None for k in like.get("extracted_fields") or {}
             if k not in (STAGE4_RECORDS_KEY, *FORMATTED_FIELDS)}
    unread = sorted(k for k in set(given) - set(blank)
                    if not _a_peer_has(work.entries, code, ["extracted_fields", k]))
    if unread:
        raise RefusedError(f"fields {unread} are not fields of the clone_from entry or of any {code} entry: "
                           "no renderer would print them")
    return {**blank, **copy.deepcopy(given)}


def _add_entry(work: WorkingCopy, op: Op) -> None:
    after, like = work.find(op["after"], "after"), work.entry(op["clone_from"], "clone_from")
    if not isinstance(op["text"], str) or not op["text"].strip():
        raise RefusedError("add_entry needs the record's own source text")
    code = op.get("code", like.get("taxonomy_code"))
    if code not in KNOWN_CODES:
        raise RefusedError(f"unknown taxonomy code {code!r}")
    drops = (*_CLONE_DROPS, *(_MISMATCH_KEYS if "code" in op else ()))
    new = copy.deepcopy({k: v for k, v in like.items() if k not in drops})
    if "enrichment_status" in new:
        new["enrichment_status"] = "no_identifier"
    # Applied again, an operation keeps the id later ones know its entry by.
    idx = int(op.get(NEW_ID_KEY) or _free_id(work))
    if str(idx) in map(entry_id, work.entries):
        raise RefusedError(f"idx {idx} is taken")
    new.update(extracted_fields=_new_fields(work, op, like, code), taxonomy_code=code, text=op["text"],
               element_idx_start=idx, element_idx_end=idx)
    new[_ADDED_KEY] = True
    if "hierarchy" in op:
        new["hierarchy"] = _heading_path(op["hierarchy"])
    work.entries.insert(after + 1, new)
    op[NEW_ID_KEY] = str(idx)
    seat_employers(new, ())


def _delete_entry(work: WorkingCopy, op: Op) -> None:
    del work.entries[work.find(op["entry"])]


def _keep_entry(work: WorkingCopy, op: Op) -> None:
    work.entry(op["entry"])[REPAIR_KEEP_KEY] = True


def _clear_formatted(work: WorkingCopy, op: Op) -> None:
    """The entry prints from its own fields again."""
    entry = work.entry(op["entry"])
    fields = entry.get("extracted_fields") or {}
    for key in FORMATTED_FIELDS:
        fields.pop(key, None)
    for key in _OVERLAY_KEYS:
        entry.pop(key, None)
    if entry.get("enrichment_status") == "enriched":
        entry["enrichment_status"] = "no_identifier"


def _passage_re(op: Op) -> re.Pattern[str]:
    """The passage to cut, which may not begin or end inside a word."""
    passage = op["text"].strip()
    return re.compile((r"\b" if re.match(r"\w", passage) else "") + re.escape(passage)
                      + (r"\b" if re.search(r"\w$", passage) else ""))


def _cut_summary(work: WorkingCopy, op: Op) -> None:
    passage = _passage_re(op).pattern
    joined = re.sub(rf"\s*{passage}\s*(?=[.,;:])", "", work.summary)
    work.summary = " ".join(re.sub(passage, " ", joined).split())


_APPLY: dict[str, Callable[[WorkingCopy, Op], None]] = {
    "set_field": _set_field, "set_code": _set_code, "set_hierarchy": _set_hierarchy, "add_entry": _add_entry,
    "delete_entry": _delete_entry, "keep_entry": _keep_entry, "clear_formatted": _clear_formatted,
    "cut_summary": _cut_summary,
}


# --- the checks -------------------------------------------------------------------

def _check_shape(op: Op) -> None:
    name = op["op"]
    if name not in _APPLY:
        raise RefusedError(f"unknown op {name!r}; known: {sorted(_APPLY)}")
    lacking = _REQUIRED[name] - set(op)
    if lacking:
        raise RefusedError(f"missing key(s) {sorted(lacking)}")
    extra = set(op) - _REQUIRED[name] - _OPTIONAL.get(name, set()) - _ANY_OP_KEYS
    if extra:
        raise RefusedError(f"unknown key(s) {sorted(extra)}")


def _check_target(op: Op) -> None:
    """set_field writes the source text or one of the fields; codes, headings
    and flags have operations, and checks, of their own."""
    parts = parse_path(op["field"])
    if parts == ["text"]:
        if not isinstance(op["value"], str) or not op["value"].strip():
            raise RefusedError("text must be the record's own source text")
    elif parts[0] != "extracted_fields" or len(parts) < 2 or not isinstance(parts[1], str):
        raise RefusedError(f"set_field may write text or extracted_fields.<name>, not {op['field']!r}")


def _fits(value: object, like: Sequence[Any]) -> bool:
    """Whether stage 6 can read `value` where it reads the values `like`: a
    text or null anywhere, a list, an object or a true/false only where the
    CV's own entries hold one."""
    if value is None or isinstance(value, str):
        return True
    alike = [x for x in like if type(x) is type(value)]
    if isinstance(value, dict):
        return bool(alike) and all(_fits(v, [x[k] for x in alike if k in x]) for k, v in value.items())
    if isinstance(value, list):
        return bool(alike) and all(_fits(v, [y for x in alike for y in x]) for v in value)
    return bool(alike)


def _check_kinds(work: WorkingCopy, op: Op) -> None:
    """Each value written is of a kind its field holds: another prints as
    Python source, or stops its whole section."""
    written = op.get("fields")
    if op["op"] == "set_field":
        written = op["value"]
        for part in reversed(parse_path(op["field"])[1:]):
            written = {part: written} if isinstance(part, str) else [written]
    if written is None:
        return
    held = [_DATES_SHAPE, *(e["extracted_fields"] for e in work.entries if isinstance(e.get("extracted_fields"), dict))]
    records = [record for fields in held for record in fields.get(STAGE4_RECORDS_KEY) or [] if isinstance(record, dict)]
    if (isinstance(written, dict) and isinstance(written.get(STAGE4_RECORDS_KEY), str)
            or not _fits(written, [*held, {STAGE4_RECORDS_KEY: [*held, *records]}])):
        raise RefusedError("a value must be a text or null; stage4_records is a list of objects of such values")


def _check_keep(work: WorkingCopy, op: Op) -> None:
    """Only an entry the renderer drops, and only when it says something the
    kept one does not."""
    entry = work.entry(op["entry"])
    drops = [d for d in work.dropped if d.idx == str(op["entry"])]
    if not drops:
        raise RefusedError("the renderer does not drop this entry")

    def splits_a_fused_record(drop: Dropped) -> bool:
        kept = stated(" ".join(value for e in work.entries if entry_id(e) == drop.kept_idx
                               for value in leaves(e.get("extracted_fields"))))
        return bool(entry.get(_ADDED_KEY) and entry.get("taxonomy_code") not in TEXT_CODES
                    and missing(" ".join(leaves(entry.get("extracted_fields"))), kept))

    if not any(word_pairs(d.text) - word_pairs(d.kept_text) or splits_a_fused_record(d) for d in drops):
        raise RefusedError("the kept entry says exactly what this one does")


def _check_covered(entry: Entry, others: Sequence[Entry], source: Source) -> None:
    """The named entries together state all of `entry`. Beyond the facts
    themselves, each printed piece must stand whole in one of them, and so must
    each title with its value unless the source shows that pair is wrong:
    otherwise a true record could go because its words are scattered over
    others."""
    holds = [stated(entry_text(other)) for other in others]
    if len(others) == 1:
        lost = missing(entry_text(entry), holds[0])
        if len(lost) > DUPLICATE_MAX_LOST_SHARE * max(1, len(tokens(entry_text(entry)))):
            raise RefusedError(f"the other entry does not state: {sorted(lost)[:8]}")
        return
    fields = entry.get("extracted_fields") or {}
    records = [r for r in fields.get(STAGE4_RECORDS_KEY) or [fields] if isinstance(r, dict)]
    if not any(title_field(r) for r in records):
        raise RefusedError("a row with no title of its own needs one entry that states all of it")
    values = [str(entry.get("text")), *leaves({k: v for k, v in fields.items() if k != "reasoning"})]
    pieces = [piece.strip() for value in values for piece in re.split(r"[|\n\t]", value)]
    lost_pieces = [p for p in pieces if not any(not missing(p, held) for held in holds)]
    if lost_pieces:
        raise RefusedError(f"no named entry states: {lost_pieces[:4]}")
    for title, value in (pair for record in records for pair in record_pairs(record)):
        if "\n" in str(title).strip():
            continue  # several titles in one field: a fused entry, whose lines were checked above
        if (not any(not missing(f"{title} {value}", held) for held in holds)
                and not source.mispaired(title, value)):
            raise RefusedError(f"no named entry states {value[:80]!r} with {str(title)[:80]!r}")


def _check_delete(work: WorkingCopy, op: Op, facts: CvFacts) -> None:
    entry = work.entry(op["entry"])
    named = as_list(op["duplicate_of"])
    if not named:
        raise RefusedError("delete_entry must name duplicate_of")
    others = [work.entry(idx, "duplicate_of") for idx in named]
    if any(other is entry for other in others):
        raise RefusedError("duplicate_of names the entry itself")
    cells = [cell for cell in re.split(r"[|\n]", str(entry.get("text"))) if cell.strip()]
    if not cells or not all(letters_only(cell) in facts.template for cell in cells):  # else leftover template labels
        _check_covered(entry, others, facts.source)


def _check_recode(entry: Entry, op: Op) -> None:
    if op["code"] == APPENDIX_CODE:
        raise RefusedError("moving an entry to the Appendix is not a repair")
    if "fields" not in op:
        return
    text = tokens(entry.get("text"))
    gone = tokens(" ".join(leaves(entry.get("extracted_fields")))) & text - tokens(" ".join(leaves(op["fields"])))
    if len(gone) > RECODE_MAX_LOST_SHARE * max(1, len(text)):
        raise RefusedError(f"the new fields drop facts the entry states: {sorted(gone)[:10]}")


def _check_clearing(entry: Entry, op: Op) -> None:
    """A value may be cleared only when the record's source text does not state
    it, or another field still holds it."""
    held = tokens(" ".join(leaves(value_at(entry, op["field"]))))
    cleared = copy.deepcopy(entry)
    _set_path([cleared], cleared, op["field"], None, create=True)
    if (held and held <= tokens(entry.get("text"))
            and not held <= tokens(" ".join(leaves(cleared.get("extracted_fields"))))):
        raise RefusedError("this record's source text states the value being cleared; "
                           "set the field that should hold it first")


def _check_headings(op: Op, facts: CvFacts) -> None:
    unknown = [h for h in op.get("hierarchy") or [] if h not in facts.headings | SCOPE_HEADINGS]
    if unknown:
        raise RefusedError(f"heading not in the CV: {unknown}")


def _check_values(entry: Entry, op: Op, source: Source) -> None:
    """Every value written is stated in the source, for this record."""
    values = (leaves(op["value"]) if op["op"] == "set_field"
              else leaves(op.get("fields")) + ([op["text"]] if op.get("text") else []))
    blank = [value for value in values if value and not tokens(value)]
    if blank:
        raise RefusedError(f"value without a word or number: {blank[:3]}; write null to clear a field")
    unstated = [value for value in values if not source.states(value)]
    if unstated:
        raise RefusedError(f"value not stated in the source: {unstated[:3]}"
                           + ("; write each source line on a line of its own" if op["op"] == "add_entry" else ""))
    for title, value in written_pairs(op, entry):
        why = source.mispaired(title, value)
        if why:
            raise RefusedError(f"{value[:120]!r} does not belong to {str(title)[:120]!r}: in the source {why}")


def check(work: WorkingCopy, op: Op, facts: CvFacts) -> None:
    """Raise RefusedError when `op` may not run on `work`."""
    _check_shape(op)
    name = op["op"]
    if name == "cut_summary":
        if not str(op["text"] or "").strip() or not _passage_re(op).search(work.summary):
            raise RefusedError("text is not a passage of the generated summary")
        return
    for reference in ("after", "clone_from"):
        if op.get(reference) is not None:
            work.find(op[reference], reference)
    entry = work.entry(op["entry"]) if "entry" in op else {}
    if name == "keep_entry":
        _check_keep(work, op)
        return
    if name == "delete_entry":
        _check_delete(work, op, facts)
        return
    if name == "set_code":
        _check_recode(entry, op)
    if name == "set_field":
        _check_target(op)
    _check_headings(op, facts)
    _check_kinds(work, op)
    if name == "set_field" and not any(leaves(op["value"])):
        _check_clearing(entry, op)
    _check_values(entry, op, facts.source)


# --- applying an answer -------------------------------------------------------------

#: Words of a label that names a unit ("Dept. of X:"), not a column ("Dates:").
_UNIT_WORDS = frozenset(["dept", "department", "division", "program", "school", "college", "center", "institute", "university", "hospital", "office", "major", "laboratory", "section"])
_LABEL_RE = re.compile(r"\s*([^:;]{3,60}):\s")


def label_over(text: object, piece: object) -> str | None:
    """The unit a fused record's text names in front of the part that holds
    `piece`: 'Dept. of X: A; B; C' -> 'Dept. of X' for B. None when that part
    opens with no unit."""
    want = tokens(piece)
    for part in re.split(r"[\t\n]", str(text)):
        match = _LABEL_RE.match(part)
        if match and want and want <= stated(part) and set(re.findall(r"[a-z]+", match[1].lower())) & _UNIT_WORDS:
            return match[1].strip()
    return None


def _keep_label(work: WorkingCopy, op: Op) -> None:
    """A record split off a fused one keeps the unit that stood over its part."""
    fields = op.get("fields")
    if op.get("clone_from") is None or not isinstance(fields, dict):
        return
    title = title_field(fields)
    if title is None:
        return
    label = label_over(work.entry(op["clone_from"], "clone_from").get("text"), op.get("text") or fields[title])
    if label and tokens(label) - tokens(" ".join(leaves(fields))):
        fields[title] = f"{label}: {fields[title]}"


def _use_own_names(op: Op, names: dict[str, str]) -> None:
    """Resolve the names an answer gave its own new entries ("new1")."""
    for reference in _ENTRY_REFERENCES:
        if isinstance(op.get(reference), list):
            op[reference] = [names.get(str(idx), idx) for idx in op[reference]]
        elif reference in op:
            op[reference] = names.get(str(op[reference]), op[reference])


def _sets_no_title(op: object) -> bool:
    return not (isinstance(op, dict) and op.get("op") == "set_field"
                and str(op.get("field", "")).split(".")[-1] in TITLE_FIELDS)


def is_flag(op: object) -> bool:
    return isinstance(op, dict) and op.get("op") == "flag"


def apply_guarded(work: WorkingCopy, ops: Sequence[object], facts: CvFacts,
                  again: bool = False) -> tuple[WorkingCopy, list[Op], list[Refused]]:
    """`ops` applied to a copy of `work`, each on what the ones before it left:
    the result, the operations that ran and the ones refused. A new title goes
    first, since the values beside it are checked against it. One that changes
    nothing is left out of both. `again`: these operations ran before, so their
    order stands and their names are resolved."""
    done: list[Op] = []
    refused: list[Refused] = []
    names: dict[str, str] = {}
    for op in ops if again else sorted(ops, key=_sets_no_title):
        if not isinstance(op, dict) or is_flag(op):
            continue
        try:
            if not again:
                _use_own_names(op, names)
                if op["op"] == "add_entry":
                    _keep_label(work, op)
            check(work, op, facts)
            draft = work.draft(op.get("entry"))
            _APPLY[op["op"]](draft, op)
        except RefusedError as e:
            refused.append(Refused(op, str(e)))
        except _MALFORMED as e:
            refused.append(Refused(op, f"malformed: {type(e).__name__} {e}"))
        else:
            if draft.entries == work.entries and draft.summary == work.summary:
                continue
            work = draft
            done.append(op)
            if op.get("as") and NEW_ID_KEY in op:
                names[str(op["as"])] = op[NEW_ID_KEY]
    return work, done, refused


def public(op: Op) -> Op:
    """`op` as the model wrote it."""
    return {k: v for k, v in op.items() if k != NEW_ID_KEY}


def unit(op: Op) -> str:
    """The record an operation edits. Its operations are withdrawn together, so
    no record is left half corrected."""
    return str(op.get(NEW_ID_KEY, op.get("entry", "summary")))


def finding_ids(ops: Collection[object]) -> set[str]:
    """The findings these operations and flags name."""
    return {match for op in ops if isinstance(op, dict)
            for match in re.findall(r"F\d+", str(op.get("finding")))}
