"""Put the place of an employer or school in the form stage 6 recognises.

Stage 6 appends a location to an institution unless it already ends in
", City, ST". A correction copies the CV's own words ("Example Hospital, White
Plains, NY, USA", "Example Clinic Boston MA"), so without this the row prints
the city twice, or the city of another employer in the same fused text.
"""
import re
from collections.abc import Collection
from typing import NamedTuple

from unified_pipeline.repair.facts import Entry
from unified_pipeline.stage6.resolution.institution import _US_STATE_ABBREVS

#: The sections whose rows append a location to the institution.
PLACED_CODES = frozenset({"B1", "B2", "C", "D1", "D2", "D3"})

_COUNTRY_RE = re.compile(r",?\s+(?:USA|U\.S\.A\.|U\.S\.|United States(?: of America)?)\s*$")
#: An abbreviation after a comma or a space; a full name only after a comma
#: ("University of Washington" names no place).
_STATE_RE = re.compile(rf"(?:,\s*|\s+)({'|'.join(_US_STATE_ABBREVS.values())})\s*$"
                       rf"|,\s*({'|'.join(sorted(_US_STATE_ABBREVS, key=len, reverse=True))})\s*$")
_CITY_RE = re.compile(r",\s*([A-Z][a-z][A-Za-z.'’-]*(?: [A-Z][a-z][A-Za-z.'’-]*){0,2})\s*$")
#: Words of an institution's name; a part holding one is no city.
_INSTITUTION_WORDS = frozenset(
    ["university", "college", "school", "hospital", "hospitals", "center", "centre", "institute", "medical", "medicine", "health", "department", "division", "clinic", "foundation", "society", "program", "association", "city", "county", "system", "campus"])


class PlacedName(NamedTuple):
    """An employer's name with the place split off its end."""
    name: str
    city: str
    abbreviation: str
    state_as_written: str


def split_place(value: str, known_cities: Collection[str] = ()) -> PlacedName | None:
    """`value` split when it ends in a US place, else None. Only a city in
    `known_cities`, which the entry already holds, is read without a comma."""
    text = _COUNTRY_RE.sub("", value.strip())
    state = _STATE_RE.search(text)
    if state is None:
        return None
    written, abbreviation = state[1] or state[2], state[1] or _US_STATE_ABBREVS[state[2]]
    head = text[:state.start()].rstrip(" ,")
    city = _CITY_RE.search(head)
    if city and not {word.lower() for word in city[1].split()} & _INSTITUTION_WORDS:
        return PlacedName(head[:city.start()].rstrip(" ,"), city[1], abbreviation, written)
    for known in filter(None, known_cities):
        match = re.search(rf"[\s,]+({re.escape(known)})$", head, re.IGNORECASE)
        if match and match.start():
            return PlacedName(head[:match.start()].rstrip(" ,"), match[1], abbreviation, written)
    return None


def cities_of(entry: Entry) -> list[str]:
    """The cities the entry names. Read before a correction: one that writes an
    institution drops the enrichment that may hold the only one."""
    fields = entry.get("extracted_fields") or {}
    held = (fields.get("city"), fields.get("location"), (entry.get("institution_enrichment") or {}).get("city"))
    return [str(value).split(",")[0].strip() for value in held if value]


def seat_employers(entry: Entry, known_cities: Collection[str]) -> None:
    """Rewrite each employer the entry names as "Name, City, ST" and set its
    record's location to that place. No effect outside PLACED_CODES."""
    if entry.get("taxonomy_code") not in PLACED_CODES:
        return
    fields = entry.get("extracted_fields") or {}
    for record in [*(r for r in fields.get("stage4_records") or [] if isinstance(r, dict)), fields]:
        for name in ("institution", "organization"):
            value = record.get(name)
            placed = split_place(value, known_cities) if isinstance(value, str) and "\n" not in value else None
            if placed is None:
                continue
            record[name] = f"{placed.name}, {placed.city}, {placed.state_as_written}"
            record["location"] = f"{placed.city}, {placed.abbreviation}"
            if "city" in record:
                record["city"] = placed.city
            if name == "organization" and not record.get("institution"):
                record["institution"] = record[name]  # stage 6 reads a stated city from `institution` only
            break
