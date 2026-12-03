"""Deciding which institution and location a record actually refers to (#398).

A source CV names the same employer four ways and often omits the location
entirely, so a record arrives incomplete or ambiguous and something has to
decide what it should be. `_get_institution_location` consults stage 5b
enrichment and a known-institution table; `_recover_institution_from_nearby_entries`
consults the record's neighbours.

Neither renders anything. They return the value a section writer should use --
plus, in the first case, whether it came from enrichment, because an enriched
value is rendered as a tracked change and an extracted one is not.
"""
import logging
import re
from collections.abc import Mapping

from ..normalization.institutions import (
    _GENERIC_INSTITUTION_WORDS,
    _distinctive_words,
    _fold,
    _is_acronym_of,
    enrichment_names_the_institution,
)
from ..parsing import _parse_date_components

logger = logging.getLogger(__name__)

_US_STATE_ABBREVS = {
    'Alabama': 'AL', 'Alaska': 'AK', 'Arizona': 'AZ', 'Arkansas': 'AR',
    'California': 'CA', 'Colorado': 'CO', 'Connecticut': 'CT', 'Delaware': 'DE',
    'Florida': 'FL', 'Georgia': 'GA', 'Hawaii': 'HI', 'Idaho': 'ID',
    'Illinois': 'IL', 'Indiana': 'IN', 'Iowa': 'IA', 'Kansas': 'KS',
    'Kentucky': 'KY', 'Louisiana': 'LA', 'Maine': 'ME', 'Maryland': 'MD',
    'Massachusetts': 'MA', 'Michigan': 'MI', 'Minnesota': 'MN', 'Mississippi': 'MS',
    'Missouri': 'MO', 'Montana': 'MT', 'Nebraska': 'NE', 'Nevada': 'NV',
    'New Hampshire': 'NH', 'New Jersey': 'NJ', 'New Mexico': 'NM', 'New York': 'NY',
    'North Carolina': 'NC', 'North Dakota': 'ND', 'Ohio': 'OH', 'Oklahoma': 'OK',
    'Oregon': 'OR', 'Pennsylvania': 'PA', 'Rhode Island': 'RI', 'South Carolina': 'SC',
    'South Dakota': 'SD', 'Tennessee': 'TN', 'Texas': 'TX', 'Utah': 'UT',
    'Vermont': 'VT', 'Virginia': 'VA', 'Washington': 'WA', 'West Virginia': 'WV',
    'Wisconsin': 'WI', 'Wyoming': 'WY', 'District of Columbia': 'DC'
}


def _location_stated_in_source(entry: dict, *candidates: str) -> bool:
    """True when the source CV already states one of `candidates` as its own
    segment (delimited by a comma, newline, pipe or the string ends) inside
    the raw institution field or the entry text.

    Stage 5b returns a city/state for "The College of New Jersey, Ewing, NJ"
    by parsing it OUT of the source, and `_get_institution_location` reported
    that as an enrichment, so the renderers wrote ", Ewing, NJ" back as a
    tracked insertion -- the faculty saw their own text flagged as a pipeline
    addition (#897 item 3). A location the source states is not a change.
    Segment-anchored so "Tokyo" is not found inside "University of Tokyo".
    """
    fields = entry.get('extracted_fields') or {}
    source = f"{fields.get('institution') or ''}\n{entry.get('text') or ''}"
    for candidate in candidates:
        if candidate and re.search(
                r'(?:^|[,\n|])\s*' + re.escape(candidate) + r'\s*(?:$|[,\n|])',
                source, re.IGNORECASE):
            return True
    return False
def _location_already_in_institution(location: str, institution: str) -> bool:
    """True when the institution string already carries the location as a
    comma-led tail: "Massachusetts General Hospital, Boston, MA" or
    "Columbia University, New York" against "Boston, MA" / "New York, NY".

    Matched as a TAIL (", City" then optionally ", State" then end of string),
    not as the bare city word anywhere in the name. The word match dropped the
    location from every institution whose name contains its city -- New York
    University, New York Presbyterian, Boston Children's -- which is most WCM
    faculty CVs (#897). Every renderer that appends a location consults this
    one predicate (B2 through `_location_remainder`, the others through
    `_location_to_append`), so the rule cannot drift between them. A tail
    that is the city alone still lacks the state, which those two add back
    (`_state_the_institution_lacks`, #2004).
    """
    if not (location and institution):
        return False
    parts = [p.strip() for p in location.split(',')]
    city = parts[0]
    if not city:
        return False
    found = _location_tail(city, institution)
    if not found:
        return False
    # Keep the location only when BOTH sides name a US state and the states
    # differ: "Rochester, MN" is not already present in "Mayo Clinic,
    # Rochester, NY" (#566). Every other pairing -- a country against a
    # province, "USA" or "England" against a state, "Tex.", a ZIP -- cannot be
    # judged different from a token alone and keeps the city-only match, so a
    # place written two ways is not printed twice. Residual: "Cambridge, MA"
    # against "Cambridge, UK" is still treated as already present.
    stated, wanted = _us_state(found.group(1) or ''), _us_state(parts[1] if len(parts) > 1 else '')
    return not (stated and wanted and stated != wanted)


def _location_tail(city: str, institution: str) -> re.Match[str] | None:
    """The institution's comma-led tail naming `city`: ", City", then
    optionally ", State", then the end of the string. Group 1 is the state
    part, None when the tail is the city alone."""
    tail = r',\s*' + re.escape(city) + r'(?:\s*,\s*([A-Za-z][A-Za-z .]*))?\s*$'
    return re.search(tail, institution, re.IGNORECASE)


# The parts of a location whose state alone can still be missing: "<City>,
# <US state>" (#2004).
_CITY_AND_STATE_PARTS = 2


def _state_the_institution_lacks(location: str, institution: str) -> str:
    """The state part of a location the institution's tail names only the
    city of: "Crab Hollow, NY" against "Norvale State University, Crab
    Hollow" lacks "NY" (#2004). The tail match counts the city as the whole
    location already present, so the cell dropped the state.

    '' unless the location is exactly "<City>, <US state>", the tail
    carries no state of its own, and the city is not itself a state name:
    in "Norvale University, New York" the last part may be the state, not a
    city still lacking one. A foreign or three-part location keeps the tail
    match's answer. Read only once `_location_already_in_institution` holds.
    """
    parts = [p.strip() for p in location.split(',')]
    if len(parts) != _CITY_AND_STATE_PARTS or not _us_state(parts[1]) or _us_state(parts[0]):
        return ''
    found = _location_tail(parts[0], institution)
    return parts[1] if found and not found.group(1) else ''


def _location_to_append(location: str, institution: str) -> str:
    """The part of `location` an institution cell appends: all of it,
    nothing when the institution's comma tail already carries it
    (`_location_already_in_institution`), or the state alone when that tail
    is the city alone (`_state_the_institution_lacks`). Education,
    positions and postdoctoral training read this; B2 reads
    `_location_remainder`, which also knows an institution that is the
    place itself."""
    if not _location_already_in_institution(location, institution):
        return location
    return _state_the_institution_lacks(location, institution)


def _location_remainder(location: str, institution: str | None) -> str:
    """The part of `location` an institution cell still lacks: '' when the
    institution already carries all of it, the whole location when it
    carries none of it.

    Two ways the institution already says it. As a comma-led tail, judged by
    `_location_already_in_institution`, less the state a tail of the city
    alone lacks (`_state_the_institution_lacks`). Or by BEING the place: a
    conference row whose source names only "Riverton, OR" gets that string as its stage-4
    institution and the same string as its location, so the cell read
    "Riverton, OR, Riverton, OR" (#1257); stage 5b cleans "Riverton, OR" to
    "Riverton" and the cell read "Riverton, Riverton, OR". When the
    institution's comma parts are the location's leading parts, only the
    parts after them are still missing. A part matches case-insensitively,
    or as the same US state written two ways ("Oregon" against "OR").
    """
    if not (location and institution):
        return location
    if _location_already_in_institution(location, institution):
        return _state_the_institution_lacks(location, institution)
    held = [p.strip() for p in institution.split(',')]
    wanted = [p.strip() for p in location.split(',')]
    if len(held) > len(wanted) or not all(
            _same_place_part(h, w) for h, w in zip(held, wanted)):
        return location
    return ', '.join(wanted[len(held):])


def _same_place_part(held: str, wanted: str) -> bool:
    """True when two comma parts of a place name say the same thing."""
    if held.casefold() == wanted.casefold():
        return True
    state = _us_state(held)
    return bool(state) and state == _us_state(wanted)


def _us_state(token: str) -> str:
    """The two-letter abbreviation `token` names, or '' when it names no US
    state. Case, dots and spaces are ignored: "N. Y.", "new york" and "NY"
    all give "NY"."""
    squashed = re.sub(r'[\s.]', '', token).lower()
    for name, abbrev in _US_STATE_ABBREVS.items():
        if squashed in (abbrev.lower(), re.sub(r'\s', '', name).lower()):
            return abbrev
    return ''


_US_COUNTRY_CODE = 'US'


def _names_a_foreign_country(enrichment: Mapping) -> bool:
    """True when stage 5b names a country and its code says it is not the
    US. Both are required: a country name with no code cannot be told from
    "United States" spelt some other way, and a US location drops its
    country by design (#698)."""
    country, code = enrichment.get('country'), enrichment.get('country_code')
    return (isinstance(country, str) and bool(country.strip())
            and isinstance(code, str) and bool(code.strip())
            and code.strip().upper() != _US_COUNTRY_CODE)


# The stage-4 field `_get_institution_location` falls back to when stage 5b
# found no location. The #1205 sub-point pass reads it as a value the
# postdoctoral-training row prints (`supplementary._POSTDOC_PLAIN_FIELDS`).
FALLBACK_LOCATION_FIELD = 'location'


# Known institutions and their main campus's "City, ST" (should match
# config.yaml). A substring key in the institution or the entry text selects
# the default `_get_institution_location` prints.
_KNOWN_INSTITUTION_LOCATIONS = {
    'weill cornell': 'New York, NY',
    'new york presbyterian': 'New York, NY',
    'newyork-presbyterian': 'New York, NY',
    'nyp': 'New York, NY',
    'memorial sloan': 'New York, NY',
    'hospital for special surgery': 'New York, NY',
}
# Other ways a CV or stage 5b writes a default's own city: the default, not
# another city (#2219).
_DEFAULT_CITY_ALIASES = {'new york': ('New York City', 'NYC')}
# The words a known institution's name or default city shares with every one
# of its campuses, so none of them tells a satellite from the main campus.
_KNOWN_INSTITUTION_WORDS = frozenset(_distinctive_words(' '.join(
    [*_KNOWN_INSTITUTION_LOCATIONS, *_KNOWN_INSTITUTION_LOCATIONS.values()])))
# A place the institution field ends with: ", <City>, <State>", the city one
# to three capitalised words (#2219).
_INSTITUTION_CITY_TAIL_RE = re.compile(
    r",\s*([A-Z][a-z][A-Za-z.'-]*(?:\s+[A-Z][a-z][A-Za-z.'-]*){0,2})\s*,\s*([A-Za-z][A-Za-z .]*?)\s*$")


def _get_institution_location(entry: dict) -> tuple[str, bool]:
    """Get formatted location string from institution enrichment data.

    Uses institution_enrichment from Stage 5b if available, otherwise falls back
    to extracted_fields.location.

    IMPORTANT: For known institutions (from config.yaml), we use the default location
    instead of enrichment when:
    1. The institution name contains a known institution (substring match)
    2. The original text doesn't have an explicit location different from the default

    This handles cases like "Weill Cornell Medical College, Doha, Qatar" where
    enrichment returns "Doha, Qatar" but we want "New York, NY" for the main campus.

    Nor is the default used when the institution field states another city,
    or stage 5b places the institution in another city of the default's
    state and the source agrees (`_another_city_than_the_default`): a
    satellite campus in another borough or town keeps its city, instead of
    the main campus's city written as if the CV had said so (#2219).

    Args:
        entry: Entry dict with potential institution_enrichment

    Returns:
        Tuple of (location_string, is_from_enrichment)
        - location_string: Formatted location (e.g., "Columbus, OH") or empty string
        - is_from_enrichment: True if location came from enrichment (needs track change)
    """
    # Check if this is a known institution that should use default location
    fields = entry.get('extracted_fields') or {}
    institution_name = (fields.get('institution', '') or '').lower()
    original_text = (entry.get('text', '') or '').lower()

    # Check for known institution match (substring)
    default_location = None
    for known_inst, default_loc in _KNOWN_INSTITUTION_LOCATIONS.items():
        if known_inst in institution_name or known_inst in original_text:
            default_location = default_loc
            break

    # If it's a known institution, check if original text has a different explicit location
    # (like "Doha, Qatar" or "Valhalla, NY") - if so, we should NOT override
    if default_location:
        # Check if original text contains a non-default location
        non_default_locations = ['doha', 'qatar', 'valhalla', 'ithaca', 'london', 'houston']
        has_explicit_non_default = any(loc in original_text for loc in non_default_locations)

        if not has_explicit_non_default:
            # Use default location for known institution, unless the CV or
            # stage 5b places this one elsewhere. False = not from
            # enrichment (no track change needed).
            return _another_city_than_the_default(entry, default_location) or (default_location, False)

    return _enriched_or_extracted_location(entry)


def _another_city_than_the_default(entry: dict, default_location: str) -> tuple[str, bool] | None:
    """The location of a known institution's satellite campus, or None when
    the default stands (#2219): the city the raw institution field states as
    its tail (`_city_the_institution_states`), with or without stage 5b,
    else the campus stage 5b places in another city
    (`_a_campus_stage_5b_places`). The tail goes first: it is this entry's
    own institution, where a 5b city the text states can belong to another
    appointment merged into it."""
    return _city_the_institution_states(entry) or _a_campus_stage_5b_places(entry, default_location)


def _a_campus_stage_5b_places(entry: dict, default_location: str) -> tuple[str, bool] | None:
    """Stage 5b's location for a known institution's satellite campus, or
    None (#2219).

    Read only when stage 5b's lookup names the institution
    (`enrichment_names_the_institution`) and gives a US city and a US state,
    and the city is not the default's (nor an alias of it,
    `_DEFAULT_CITY_ALIASES`). Then, in order:

    1. The source states 5b's city as its own segment
       (`_location_stated_in_source`), in any US state: stage 5b's location,
       untracked.
    2. The state is the default's, the source states no place
       (`_states_no_place`), and the institution names the campus 5b
       resolved (`_names_a_campus_of_its_own`): stage 5b's location,
       tracked, so the faculty sees it as an addition.

    Anything else is None: a lookup can resolve a known institution
    to the wrong campus, and a CV that states the default's own city, or a
    lookup whose name shares nothing with the institution but the known
    name, is that case. The stage-4 `location` field is not read: it can
    hold the institution itself ("<Institution>, New York"), which is no city.
    """
    enrichment = entry.get('institution_enrichment')
    if not isinstance(enrichment, Mapping) or not enrichment_names_the_institution(entry):
        return None
    city, state = enrichment.get('city'), enrichment.get('state')
    if not (isinstance(city, str) and isinstance(state, str)
            and enrichment.get('country_code') == _US_COUNTRY_CODE):
        return None
    default_city, _, default_state = (p.strip() for p in default_location.partition(','))
    city, state = city.strip(), _us_state(state)
    if not state or _is_the_default_city(city, default_city):
        return None
    if _location_stated_in_source(entry, city):
        return _enriched_or_extracted_location(entry)
    if (state == default_state and _states_no_place(entry, default_city)
            and _names_a_campus_of_its_own(entry, enrichment.get('official_name'))):
        return _enriched_or_extracted_location(entry)
    return None


def _default_city_names(default_city: str) -> tuple[str, ...]:
    """The default's city and its aliases ("New York City" for "New York")."""
    return (default_city, *_DEFAULT_CITY_ALIASES.get(default_city.casefold(), ()))


def _is_the_default_city(city: str, default_city: str) -> bool:
    """True when `city` is one of `_default_city_names`, in any case."""
    return city.casefold() in {name.casefold() for name in _default_city_names(default_city)}


def _states_no_place(entry: dict, default_city: str) -> bool:
    """True when the source CV writes neither the default's city (or an
    alias) nor a US state as its own segment: "<Campus>, New York, NY",
    "<Campus>, NYC" and "<Campus>\n<Town>, NY" all state a place, so a
    city stage 5b alone resolved does not replace it (#2219)."""
    fields = entry.get('extracted_fields') or {}
    source = f"{fields.get('institution') or ''}\n{entry.get('text') or ''}"
    return not (_location_stated_in_source(entry, *_default_city_names(default_city))
                or any(_us_state(part) for part in re.split(r'[,\n|]', source)))


def _city_the_institution_states(entry: dict) -> tuple[str, bool] | None:
    """("<City>, <ST>", False) when the raw institution field ends ",
    <City>, <US state>": the CV's own words, untracked (#2219). The key that
    chose the default can come from another appointment merged into the
    entry text, and stage 5b can be absent or place the campus in the
    borough around its town, so the tail is read with or without 5b and in
    any US state. None unless the city is one to three capitalised words
    that are not a state ("New York", the default's own city) and carry no
    generic institution word ("Department", "Hospital", "City") or known
    institution's name."""
    fields = entry.get('extracted_fields') or {}
    institution = fields.get('institution')
    found = _INSTITUTION_CITY_TAIL_RE.search(institution) if isinstance(institution, str) else None
    state = _us_state(found.group(2)) if found else ''
    if not state:
        return None
    city = found.group(1)
    words = set(re.findall(r'[a-z]+', city.casefold()))
    if (_us_state(city) or words & _GENERIC_INSTITUTION_WORDS
            or any(key in city.casefold() for key in _KNOWN_INSTITUTION_LOCATIONS)):
        return None
    return (f"{city}, {state}", False)


def _names_a_campus_of_its_own(entry: dict, official_name: object) -> bool:
    """True when the raw institution field carries a word of stage 5b's
    `official_name` that no known institution or default city has ("Quexley"
    of "Weill Cornell Quexley Campus"), or an all-capitals initialism of the
    official name starting at such a word ("QC") (#2219). A lookup that
    shares only the known name with the institution says nothing about which
    campus it is."""
    fields = entry.get('extracted_fields') or {}
    raw = fields.get('institution')
    if not (isinstance(official_name, str) and isinstance(raw, str)):
        return False
    campus = _distinctive_words(official_name) - _KNOWN_INSTITUTION_WORDS
    if campus & _distinctive_words(raw):
        return True
    words = re.findall(r'[a-z]+', _fold(official_name).lower())
    tails = [' '.join(words[i:]) for i, word in enumerate(words) if word in campus]
    return any(_is_acronym_of(token, tail)
               for token in re.findall(r"[A-Z][A-Z.]+", raw)
               if token.casefold() not in _KNOWN_INSTITUTION_LOCATIONS
               for tail in tails)


def _enriched_or_extracted_location(entry: dict) -> tuple[str, bool]:
    """`_get_institution_location`'s answer when no known-institution default
    applies: stage 5b's location, else the stage-4 `location` field."""
    # Check for institution enrichment data (from Stage 5b)
    enrichment = entry.get('institution_enrichment') or {}
    if not isinstance(enrichment, Mapping):
        # A non-Mapping (list, str, ...) shouldn't reach here, but stage 5b
        # is an LLM output and one malformed run is enough (#743). Treat it
        # like no enrichment rather than failing the section.
        logger.warning(
            "institution_enrichment is %s, not a mapping; treating as absent",
            type(enrichment).__name__)
        enrichment = {}
    names_it = enrichment_names_the_institution(entry)
    if not names_it:
        enrichment = {}  # a lookup of some other place: its city is not this one's
    if enrichment:
        city = enrichment.get('city', '')
        if isinstance(city, str):
            city = city.strip()  # " <City> " printed its spaces (#2219)
        state = enrichment.get('state', '')
        country_code = enrichment.get('country_code', '')

        if city and state:
            # For US, use state abbreviation
            if country_code == 'US':
                state_abbrev = _US_STATE_ABBREVS.get(state, state)
                location = f"{city}, {state_abbrev}"
                # "Ewing, New Jersey" in the source is the same statement as
                # the rendered "Ewing, NJ"; a non-US "Crewe, Cheshire" is not
                # the same as the rendered "Crewe, United Kingdom", so only
                # the US branch gets the spelt-out form as a second candidate.
                as_stated = (location, f"{city}, {state}")
            else:
                # For non-US, include country
                country = enrichment.get('country', '')
                location = f"{city}, {country}" if country else f"{city}, {state}"
                as_stated = (location,)
        elif city and _names_a_foreign_country(enrichment):
            # No state, but a non-US country: "Cambridge, United Kingdom",
            # not "Cambridge" alone, which the reader takes for a US town
            # (#698; EBYSBC GJXIWD-05 lost the country on three rows).
            location = f"{city}, {enrichment['country'].strip()}"
            as_stated = (location,)
        elif city:
            location, as_stated = city, (city,)
        else:
            location, as_stated = '', ()
        if location:
            # An enrichment only if the source did not already say it --
            # stage 5b parses an embedded location out rather than adding one.
            return (location, not _location_stated_in_source(entry, *as_stated))

    # Fall back to extracted_fields.location (not from enrichment) -- unless
    # stage 5b wrote it there from the lookup just rejected (`enriched_fields`).
    fields = entry.get('extracted_fields') or {}
    if not names_it and FALLBACK_LOCATION_FIELD in (entry.get('enriched_fields') or ()):
        return ('', False)
    return (fields.get(FALLBACK_LOCATION_FIELD, ''), False)  # False = not from enrichment


# The Postdoctoral Training codes (postdoc_training.POSTDOC_TRAINING_CODES,
# which cannot be imported here: sections import this package). A test pins
# the two together.
_TRAINING_CODES = ('C', 'C1', 'C2', 'C3')


def _record_year(record: Mapping, field: str) -> int | None:
    """The year of `record`'s `field` date, None when it has none that parses
    ("present" and an empty field both read as None)."""
    fields = record.get('extracted_fields') or {}
    return _parse_date_components(str(fields.get(field) or ''))[0]


def _dates_rule_out_donor(donor: Mapping, recipient: Mapping) -> bool:
    """True when the dates say `donor` cannot be the row `recipient` sits under (#1692).

    A record that named no institution may borrow one from an earlier record
    only when that record could be its parent, and a parent was still running
    when its sub-positions began. So the donor is ruled out when its span
    ended before the recipient started: RSVENL's 1975-1976 assistant
    professorship is no parent of the 1981 appointments below it, nor EJPAIA's
    1969-1970 fellowship of the 1971-1973 one.

    Only that one direction. A donor that starts AFTER the recipient is the
    reverse-chronological ladder -- "Professor 2011-present, <employer>" over
    "Associate Professor 2007-2011" -- whose rows share an employer the CV
    names once; ruling it out emptied two correct cells on one corpus CV.
    Missing dates are no evidence either way: a recipient with no start year,
    or a donor with no end year ("1981-present", or none at all), is not
    ruled out.
    """
    recipient_start = _record_year(recipient, 'start_date')
    donor_end = _record_year(donor, 'end_date')
    return (recipient_start is not None and donor_end is not None
            and donor_end < recipient_start)


def _recover_institution_from_nearby_entries(entry: dict, all_entries: list[dict]) -> str:
    """The institution a training block names once above its lines (#1038).

    A training entry whose own institution is empty takes the extracted
    `institution` FIELD of the nearest PRECEDING training entry (C/C1/C2/C3)
    in the same block (same `hierarchy`). Never raw entry text, never an
    entry of another code -- the old forward scan returned the whole text of
    an education, teaching or personal-data entry, degree and years included.
    Returns '' when nothing qualifies: an empty cell is correct, a stranger's
    institution is not.

    #1445 (EOAHMI DUTAVD 30): nor when a record split out of the same source
    line (another training entry at the same `element_idx_start`) names an
    institution of its own. That line names its institutions record by
    record, so one it names for no record was not named above it either: the
    residency the line leaves without one took the internship hospital two
    lines up.

    #1692 (NECRGC EJPAIA 35): nor from a preceding entry whose dates rule it
    out as the block's parent (`_dates_rule_out_donor`). A fellowship that
    ended in 1970 names no institution for one that began in 1971; the
    nearest entry that could hold it is taken instead, or nothing.
    """
    try:
        entry_start = int(entry.get('element_idx_start', -1))
    except (ValueError, TypeError):
        return ''
    if entry_start < 0:
        return ''

    best_start, best = -1, ''
    for other in all_entries:
        if other.get('taxonomy_code') not in _TRAINING_CODES:
            continue
        if other.get('hierarchy') != entry.get('hierarchy'):
            continue
        try:
            other_start = int(other.get('element_idx_start', -1))
        except (ValueError, TypeError):
            continue
        institution = ((other.get('extracted_fields') or {}).get('institution') or '')
        if not isinstance(institution, str) or not institution.strip():
            continue
        if other_start == entry_start:
            return ''  # a sibling record names its own: see #1445 above
        if _dates_rule_out_donor(other, entry):
            continue
        if best_start < other_start < entry_start:
            best_start, best = other_start, institution.strip()
    return best
