"""What a passage of a CV states, as sets of normalised tokens, and whether the
source CV states a value, and states it for the same record.

Every value the automatic repair writes is checked here against the source CV
(`Source.states`, `Source.mispaired`): the model proposes, this decides. Pure:
text in, no I/O.
"""
import re
from collections.abc import Iterator, Mapping
from typing import Any

#: A record as stage 6 reads it, and one correction the model wrote.
Entry = dict[str, Any]
Op = dict[str, Any]

#: Source lines read together: a stacked cell or a wrapped line spreads one
#: fact over up to this many.
WINDOW_LINES = 3
#: A two-digit year up to this one is 20xx, a later one 19xx.
LAST_TWO_DIGIT_2000S = 45

_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december", "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MONTH_NUMBERS = {name: str(i % 12 + 1) for i, name in enumerate(_MONTHS)} | {"sept": "9"}
_STOP_WORDS = frozenset(["a", "an", "and", "the", "of", "in", "at", "for", "to", "on", "with", "by", "et", "al", "or"])
#: Words for a range that has not ended; they all read as "present".
_OPEN_END = frozenset({"present", "current", "ongoing", "now", "active"})

_MARKUP_RE = re.compile(r"~~|<br>|\\")
_MONTH_YEAR_RE = re.compile(r"\b(\d{1,2})[/.](\d{2})\b(?![/.\d])")
_DAY_DATE_RE = re.compile(r"\b(\d{1,2}/\d{1,2}/)(\d{2})\b(?!\d)")
_WORD_RE = re.compile(r"[^\W_]+")
_OPEN_RANGE_RE = re.compile(r"[-–—]\s*(\||<br>|$)")
_CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")
_STACK_SPLIT_RE = re.compile(r"(?:<br>\s*){2,}")

#: The field that names a record, first one filled.
TITLE_FIELDS = ("title", "committee_name", "award_name", "leadership_role", "mentee_name", "course_title",
                "grant_title", "journal_name", "panel_name", "organization")


def _four_digit_year(two_digits: str) -> str:
    return ("20" if int(two_digits) <= LAST_TWO_DIGIT_2000S else "19") + two_digits


def tokens(value: object) -> set[str]:
    """The facts `value` states: words, numbers without leading zeros, months
    as numbers, two-digit years in full, "current" and its like as "present"."""
    text = _MARKUP_RE.sub(" ", str(value).lower())
    text = _MONTH_YEAR_RE.sub(lambda m: f"{m[1]} {_four_digit_year(m[2])}", text)
    text = _DAY_DATE_RE.sub(lambda m: m[1] + _four_digit_year(m[2]), text)
    out = set()
    for word in _WORD_RE.findall(text):
        token = _MONTH_NUMBERS.get(word, word)
        if token.isdigit():
            token = token.lstrip("0") or "0"
        if token not in _STOP_WORDS:
            out.add("present" if token in _OPEN_END else token)
    return out


def _unfuse(value: object) -> str:
    """'InformaticsBoard Eligible' -> 'Informatics Board Eligible'."""
    text = str(value)
    return "".join(" " + c if c.isupper() and before.islower() else c
                   for before, c in zip(" " + text, text, strict=False))


def stated(value: object) -> set[str]:
    """The tokens a text states: as written, and with run-together words split
    (McDonald still states "mcdonald")."""
    return tokens(value) | tokens(_unfuse(value))


def missing(value: object, have: set[str]) -> set[str]:
    """The tokens of `value` that `have` lacks, reading run-together words
    either way."""
    return min(tokens(value) - have, tokens(_unfuse(value)) - have, key=len)


def word_pairs(value: object) -> set[Any]:
    """Each word with the next, or the lone words of a text too short for that."""
    words = _WORD_RE.findall(str(value).lower())
    return set(zip(words, words[1:], strict=False)) or set(words)


def leaves(value: object) -> list[str]:
    """Every filled scalar inside a JSON value, as text."""
    if isinstance(value, dict):
        return [x for v in value.values() for x in leaves(v)]
    if isinstance(value, list):
        return [x for v in value for x in leaves(v)]
    return [] if value is None or isinstance(value, bool) else [str(value)]


def entry_text(entry: Mapping[str, Any]) -> str:
    """Everything an entry can print: its source text and its fields' values."""
    fields = {k: v for k, v in (entry.get("extracted_fields") or {}).items() if k != "reasoning"}
    return " ".join([str(entry.get("text") or ""), *leaves(fields)])


def entry_id(entry: Mapping[str, Any]) -> str:
    """The entry's id as an operation names it: `element_idx_start`, written out."""
    return str(entry.get("element_idx_start"))


def letters_only(text: str) -> str:
    """`text` without punctuation, spaces or case: how template labels compare."""
    return re.sub(r"\W+", "", text).lower()


# --- the source CV -----------------------------------------------------------

#: One table cell: its stacked blocks, each as the tokens it states.
_Cell = list[set[str]]


def _cell_blocks(cell: str) -> _Cell:
    """A cell's blocks: what a blank line inside it sets apart."""
    return [stated(block) for block in _STACK_SPLIT_RE.split(cell.strip()) if tokens(block)]


class Source:
    """The source CV as markdown (`docx_text.docx_markdown`), read for facts."""

    def __init__(self, markdown: str) -> None:
        lines = [line for line in markdown.split("\n") if line.strip()]
        # Stage 2's entries drop a tab, so a text copied from one reads "NYJul. 2023".
        facts = [stated(line) | stated(line.replace("\t", ""))
                 | ({"present"} if _OPEN_RANGE_RE.search(line) else set()) for line in lines]
        self._windows = [set().union(*facts[i:i + WINDOW_LINES]) for i in range(len(facts))]
        self._prose = [stated(line) for line in lines if not line.startswith("|")]
        #: (table number, cells) per table row.
        self._rows: list[tuple[int, list[_Cell]]] = []
        table = 0
        for line in markdown.split("\n"):
            if line.startswith("|"):
                self._rows.append((table, [_cell_blocks(c) for c in _CELL_SPLIT_RE.split(line.strip())[1:-1]]))
            else:
                table += 1

    def states(self, value: object) -> bool:
        """Whether each line of `value` stands within WINDOW_LINES source lines."""
        return all(not want or any(want <= window for window in self._windows)
                   for want in map(tokens, str(value).split("\n")))

    def mispaired(self, title: object, value: object) -> str | None:
        """Why `value` belongs to another record of the title's table, or None.
        Rejects on positive evidence only: a merged or empty cell in the
        title's row, a label/value table, or prose never does."""
        name, want = tokens(title), tokens(value)
        if len(name) < 2 or not want or want <= name or any(name | want <= line for line in self._prose):
            return None
        why = None
        for table, cells in self._rows:
            for column, blocks in enumerate(cells):
                if not any(name <= block for block in blocks):
                    continue
                if want <= set().union(*(block for cell in cells for block in cell)):
                    if _beside_the_title(cells, column, name, want):
                        return None
                    why = "it stands beside another line of the title's stacked cell"
                else:
                    if not self._in_a_sibling_row(table, cells, column, want):
                        return None
                    why = "it stands in another record's row of the same table"
        return why

    def _in_a_sibling_row(self, table: int, cells: list[_Cell], column: int, want: set[str]) -> bool:
        """Whether another row of the table holds `want` in a column this row
        fills with exactly one block of its own."""
        columns = [d for number, row in self._rows if number == table and row is not cells
                   for d, cell in enumerate(row)
                   if d != column and any(want <= block for block in cell)
                   and len(row) == len(cells) and row[column]]
        return bool(columns) and all(len(cells[d]) == 1 for d in columns)


def _beside_the_title(cells: list[_Cell], column: int, name: set[str], want: set[str]) -> bool:
    """Whether `want`, somewhere in the title's row, can be the title's own: no
    stack to pair, stacks of different heights, or level with one of the
    title's lines (a talk given often repeats its title: any of them will do)."""
    title_cell = cells[column]
    levels = [i for i, block in enumerate(title_cell) if name <= block]
    holding = [cell for d, cell in enumerate(cells) if d != column and any(want <= block for block in cell)]
    return (len(title_cell) < 2 or not holding
            or any(len(cell) != len(title_cell) or any(want <= cell[i] for i in levels) for cell in holding))


# --- the values an operation gives a record ------------------------------------

_RECORD_FIELD_RE = re.compile(r"extracted_fields\.stage4_records\[(\d+)\]\.(\w+)$")


def title_field(record: Mapping[str, Any]) -> str | None:
    """The filled field that names the record."""
    return next((k for k in TITLE_FIELDS if record.get(k)), None)


def record_pairs(record: object) -> Iterator[tuple[object, str]]:
    """(the record's title, value) for every other value the record holds."""
    if not isinstance(record, dict):
        return
    title = title_field(record)
    if title is None:
        return
    for name, held in record.items():
        if name not in (title, "stage4_records"):
            for value in leaves(held):
                yield record[title], value


def written_pairs(op: Op, entry: Entry) -> list[tuple[object, str]]:
    """(title, value) for each value `op` gives a record of `entry`."""
    path = op.get("field", "")
    if op["op"] == "set_field" and path.startswith("extracted_fields."):
        fields, value = entry.get("extracted_fields") or {}, op.get("value")
        if isinstance(value, list) and path.endswith(".stage4_records"):
            return [pair for record in value for pair in record_pairs(record)]
        match = _RECORD_FIELD_RE.match(path)
        name = match[2] if match else path.split(".", 1)[1]
        records = fields.get("stage4_records") or []
        record = records[int(match[1])] if match and int(match[1]) < len(records) else fields
        title = title_field(record)
        return [(record[title], v) for v in leaves(value)] if title and title != name else []
    fields = op.get("fields") or {}
    return [*record_pairs(fields),
            *(pair for record in fields.get("stage4_records") or [] for pair in record_pairs(record))]
