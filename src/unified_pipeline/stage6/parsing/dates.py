"""Reading dates off raw text and off an extracted record (#398).

The sibling of `text.py` and `records.py`, split out because dates are the one
value in a CV that both of them touch: `_parse_date_components` reads a string,
`_get_entry_date_range` reads a record, and `_dates_overlap_or_match` compares
two of them. Keeping the three in one file is what stops the string parser and
the record reader drifting -- they already had, once: the sort path carried a
near-copy of the parser missing the `\\.?` in its month-name pattern, so
"Aug. 2021" rendered correctly and still sorted to the bottom of its section
(#266).

Read-only, like the rest of `parsing/`: a string or a record in, an answer about
it out. Deciding how a date should *look* on the page is `formatting/dates.py`;
deciding what order records go in is `sorting/`. Both import from here, so
nothing in this file may import from either.

A grant's end date is read here too (`grant_end_date`, `grant_has_ended`):
stage 6's Current/Past rebucket, stage 4.5's grant status line and the
doctor's grant and summary lints all ask whether a grant has ended, and they
used to answer at different precisions (#1713, #1554).
"""
import datetime
import re
from types import MappingProxyType
from typing import NamedTuple

from unified_pipeline.core.two_digit_year import expand_two_digit_year

# Month name -> month number, for the date parser below. Includes the common
# 3-4 letter abbreviations CVs use ("Aug", "Sept"). Distinct from _MONTH_NAMES
# further down, which is the reverse (number -> name) for range formatting.
_MONTH_NAME_TO_NUM = MappingProxyType({
    'january': 1, 'february': 2, 'march': 3, 'april': 4, 'may': 5, 'june': 6,
    'july': 7, 'august': 8, 'september': 9, 'october': 10, 'november': 11,
    'december': 12,
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'jun': 6, 'jul': 7, 'aug': 8,
    'sep': 9, 'sept': 9, 'oct': 10, 'nov': 11, 'dec': 12,
})

# Season names a CV states in place of a month ("Fall 2016"): the year is
# real, the month is not stated, distinct from an unknown token that names
# neither (#716 review round 1 -- an unknown alphabetic token used to fall
# back to the same (year, None, None) a season gets, making "Foo 2021" and
# "Fall 2016" indistinguishable).
_SEASON_TOKENS = frozenset({'spring', 'summer', 'fall', 'autumn', 'winter'})

# The keywords that mean "still ongoing" wherever a CV omits an end date.
# Single source of truth, shared by formatting/dates.py (rendering) and
# sorting/chronological.py (reverse-chron ordering) so the vocabulary can't
# drift between the three date modules again -- it already had (#553): this
# module recognized only 'present', so an end_date of "ongoing" reached
# _dates_overlap_or_match as a literal string instead of the open-ended
# range the other two modules already treat it as. "to date" and "date" are
# the end stage 4 stores for a CV's "2012 to date" / "2018-date" (#1432,
# VYNARH): without them the range rendered as the raw "2012-to date".
CURRENT_DATE_VALUES = frozenset({'present', 'current', 'ongoing', 'now',
                                 'to date', 'date'})

# The two keys of the range stage 4 sometimes returns where a single date was
# asked for: `{"start_date": "2008", "end_date": "2018"}` (#1233). B1's
# `dates_attended` has always arrived this way and education.py unwraps it; F2's
# `recertification_date` and R's `date` arrive this way too. Shared by
# formatting/dates.py (renders it as a range) and sorting/chronological.py
# (keys it by its end, else its start), for the same reason as above.
RANGE_START_KEY = 'start_date'
RANGE_END_KEY = 'end_date'

# The regex grammar every stage-6 date recogniser is composed from: the
# committee and membership parsers in text.py, and the date patterns in
# sections/service.py and sections/memberships.py (#665). Those used to spell
# their own dashes, years and open ends, and had drifted -- service.py took no
# em dash, memberships.py took only a hyphen while the parser it gates took all
# three, and only service.py knew "current" and "ongoing". A change to a dash
# or to how a range may end now reaches every one of them.
DATE_DASH = r'[-–—]'
YEAR = r'\d{4}'
# The words a CV writes for an end that has not come yet. A regex subset of
# CURRENT_DATE_VALUES: "now", "date" and "to date" are left out because each is
# also ordinary prose ("to date" ends sentences), and a recogniser that admits
# them reads text as a date range.
OPEN_END = r'(?:present|current|ongoing)'
# A range's end year written with its century dropped ("2016-23"). Not when a
# digit or a slash follows: in "4/2013-12/2014" the "12" is a month, and
# reading it as an end year splits that range into "2013-12" and "/2014".
SHORT_END_YEAR = r'\d{2}(?![\d/])'
RANGE_END = rf'(?:{YEAR}|{SHORT_END_YEAR}|{OPEN_END})'
# "2001-2005", "2016-23", "2010-present".
YEAR_SPAN = rf'{YEAR}\s*{DATE_DASH}\s*{RANGE_END}'
# "2001", "2001-2005", "2010-present".
YEAR_OR_SPAN = rf'{YEAR}(?:\s*{DATE_DASH}\s*{RANGE_END})?'
# YEAR_OR_SPAN plus a range whose end is missing altogether ("2001-").
YEAR_OR_OPEN_SPAN = rf'{YEAR}(?:\s*{DATE_DASH}\s*{RANGE_END}?)?'
# Several of the above, comma-separated: "2014, 2017-2020".
YEAR_LIST = rf'{YEAR_OR_SPAN}(?:\s*,\s*{YEAR_OR_SPAN})*'
# "3/2010", "03/2010-present", "3/2010-6/2012".
MONTH_YEAR_DATE = r'\d{1,2}/?\d{0,4}'
MONTH_YEAR_SPAN = rf'{MONTH_YEAR_DATE}\s*{DATE_DASH}\s*(?:{OPEN_END}|{MONTH_YEAR_DATE})'
# The words a CV writes before the date a credential runs out ("Exp. 4/2027",
# "expires 6/30/2023", "valid through 2024") or was last renewed ("last
# renewal February 2021"): neither is a date the credential was held from or
# attended. Licensure's "Date of last registration" cell (#1698) and Other
# Educational Experiences' Dates cell (#1577) read the same words.
EXPIRY_LABEL = r'(?:exp(?:ires|iration|iry)?|valid\s+(?:through|until))'
RENEWAL_LABEL = r'(?:renew(?:al|ed))'


def _parse_date_components(date_str: str) -> tuple[int | None, int | None, int | None]:
    """Parse a date string into (year, month, day) ints; any component absent
    from the input is None. Returns (None, None, None) when nothing parses.

    Single source of truth for date parsing, shared by format_date_for_section
    (rendering) and extract_sort_date (reverse-chron sorting) so the two cannot
    drift. They previously carried near-duplicate copies that HAD drifted: the
    sort copy lacked the '\\.?' in the month-name pattern, so "Aug. 2021" /
    "Sept. 2019" failed every branch and the entry sorted to the bottom of its
    section while still rendering its date correctly (issue #266).

    Every pattern below is `re.fullmatch`, not `re.match` (#716 review round
    1): a list or a range packed into one field -- "february 2022, july 2022
    and july 2023", "2006-07-14 to 2006-07-16" -- is not a single date, and is
    left to render/sort as the literal text it is rather than being read as
    its first date.

    A shape that parses is also calendar-checked, not just digit-shaped: an
    impossible day (2024-04-31) degrades to (year, month, None) since the
    month is still trustworthy, and an impossible month (2021-13) drops the
    whole date, since nothing about it can be.

    A two-digit year (mm/dd/yy, #867) resolves through `expand_two_digit_year`
    (core/two_digit_year.py, shared with stage 4);
    a bare mm/yy stays unparsed, since it may be a day rather than a year.
    """
    s = str(date_str or '').strip()
    if not s:
        return (None, None, None)
    # YYYY-MM-DD / YYYY/MM/DD
    m = re.fullmatch(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})', s)
    if m:
        return _validate_full_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    # MM/DD/YYYY / MM-DD-YYYY
    m = re.fullmatch(r'(\d{1,2})[-/](\d{1,2})[-/](\d{4})', s)
    if m:
        return _validate_full_date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    # MM/DD/YY / MM-DD-YY (#867): two-digit year, century read off the pivot.
    m = re.fullmatch(r'(\d{1,2})[-/](\d{1,2})[-/](\d{2})', s)
    if m:
        year = expand_two_digit_year(int(m.group(3)))
        return _validate_full_date(year, int(m.group(1)), int(m.group(2)))
    # YYYY.MM.DD / YYYY.MM (RCBKFG KUUKNJ N4): a CV that dates its rows with
    # dots ("2021.07 - ...") reaches stage 4 unconverted often enough, and
    # unread it rendered as the raw "2021.07" and sorted last.
    m = re.fullmatch(r'(\d{4})\.(\d{1,2})\.(\d{1,2})', s)
    if m:
        return _validate_full_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r'(\d{4})\.(\d{1,2})', s)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        return (year, month, None) if 1 <= month <= 12 else (None, None, None)
    # YYYY-MM / YYYY/MM (disjoint from MM/YYYY below: 4-digit lead vs 4-digit tail)
    m = re.fullmatch(r'(\d{4})[-/](\d{1,2})', s)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        return (year, month, None) if 1 <= month <= 12 else (None, None, None)
    # MM/YYYY / MM-YYYY
    m = re.fullmatch(r'(\d{1,2})[-/](\d{4})', s)
    if m:
        year, month = int(m.group(2)), int(m.group(1))
        return (year, month, None) if 1 <= month <= 12 else (None, None, None)
    # Just YYYY
    m = re.fullmatch(r'(\d{4})', s)
    if m:
        return (int(m.group(1)), None, None)
    # Month YYYY -- "August 2021", "Aug 2021", "Aug. 2021", "Sept. 2019",
    # or a season ("Fall 2016": year kept, month left unstated).
    m = re.fullmatch(r'([a-zA-Z]+)\.?\s*(\d{4})', s)
    if m:
        token = m.group(1).lower()
        year = int(m.group(2))
        if token in _MONTH_NAME_TO_NUM:
            return (year, _MONTH_NAME_TO_NUM[token], None)
        if token in _SEASON_TOKENS:
            return (year, None, None)
        return (None, None, None)
    # YYYY-Season / YYYY Season -- the year first, as stage 4 sometimes stores
    # a CV's "Summer 2020" ("2020-Summer", EBYSBC YYVHNN 590-599, #1342).
    # Read like "Fall 2016" above; unread, it rendered as the raw value.
    m = re.fullmatch(r'(\d{4})[-\s]+([a-zA-Z]+)', s)
    if m and m.group(2).lower() in _SEASON_TOKENS:
        return (int(m.group(1)), None, None)
    return (None, None, None)


def _validate_full_date(year: int, month: int, day: int) -> tuple[int | None, int | None, int | None]:
    """Calendar-check a full y/m/d triple parsed off a complete-date pattern.

    An invalid day (2024-04-31, a non-leap 2023-02-29) degrades to
    (year, month, None): the month is still stated and valid even though the
    day is not. An invalid month drops the whole date -- nothing about it can
    be trusted once the month itself is impossible.
    """
    try:
        datetime.date(year, month, day)
    except ValueError:
        return (year, month, None) if 1 <= month <= 12 else (None, None, None)
    return (year, month, day)


# A purely numeric date that states a four-digit year: YYYY-M-D, M[-D]-YYYY.
# Read only after `_parse_date_components` has refused the string, to tell a
# calendar-invalid date ("13/2024") from text that was never a date ("TBD").
# A two-part YYYY-NN is deliberately NOT here: "2014-15" is an academic-year
# range, and reading its "15" as a month would collapse it to "2014". Nor is
# a hyphenated NN-YYYY: "98-2002" is a two-digit-start year range, so the
# two-part month form takes only a slash ("13/2024").
_NUMERIC_DATE_WITH_YEAR = (
    re.compile(r'(\d{4})[-/]\d{1,2}[-/]\d{1,2}'),
    re.compile(r'\d{1,2}[-/]\d{1,2}[-/](\d{4})'),
    re.compile(r'\d{1,2}/(\d{4})'),
)


def _year_of_calendar_invalid_date(date_str: str) -> int | None:
    """The stated year of a numeric date `_parse_date_components` refused
    for an impossible month ("13/2024", "2024-99-99", "2024-13-01"), else None.

    The year is still what the CV said; only the month is not. Text that is
    not numeric-date-shaped ("TBD", "2024-invalid", "13/05/17") returns None.
    """
    s = str(date_str or '').strip()
    for pattern in _NUMERIC_DATE_WITH_YEAR:
        m = pattern.fullmatch(s)
        if m:
            return int(m.group(1))
    return None


def _get_entry_date_range(entry: dict) -> tuple:
    """Extract (start_date, end_date) strings from an entry for dedup comparison.

    A record that states no start or end but one `date` (a talk, an award, a
    teaching session) spans that date; the range dict stage 4 sometimes puts
    there (#1233) spans its two keys. Without it those records read as undated
    and "can't be proven different" (#666, EBYSBC KDAZOM-03, VNUAHA-02).
    """
    fields = entry.get('extracted_fields', {}) or {}
    start, end = fields.get('start_date', '') or '', fields.get('end_date', '') or ''
    date = fields.get('date')
    if start or end or not date:
        return (start, end)
    if isinstance(date, dict):
        return (date.get(RANGE_START_KEY) or '', date.get(RANGE_END_KEY) or '')
    return (date, date)


# Sentinel for a range whose end is absent or a current-date keyword: it has no
# upper bound, so nothing can be proven to start after it ends.
_OPEN_ENDED = object()


def _overlap_boundary(date_str: str, *, is_end: bool) -> tuple[int, int | None] | object | None:
    """One range boundary for `_dates_overlap_or_match`, at the granularity the
    CV actually states: `(year, month-or-None)`, `_OPEN_ENDED`, or None.

    An end that is blank or a current-date keyword is `_OPEN_ENDED`. Anything
    else that does not parse to at least a year is None -- unknown, NOT
    open-ended: a boundary we cannot read is a boundary we cannot reason from.
    A stated year with no stated month keeps `month=None` rather than being
    filled in; see `_dates_overlap_or_match` for why nothing is imputed.
    """
    # str()-coerced the same way _parse_date_components coerces its own input
    # (#716 review round 1): the two entry paths must treat a malformed,
    # non-string extracted value identically rather than one stringifying and
    # the other calling .strip() on it directly.
    s = str(date_str or '').strip()
    if is_end and (not s or s.lower() in CURRENT_DATE_VALUES):
        return _OPEN_ENDED
    year, month, _day = _parse_date_components(s)
    if year is None:
        return None
    return (year, month)


def _ends_strictly_before(end: tuple[int, int | None] | object, start: tuple[int, int | None] | object) -> bool:
    """True only when the stated data PROVES `end` precedes `start`.

    Decidable when the years differ, or when the years are equal and both
    months are stated. Equal years with a month missing on either side is not
    decidable at the granularity available, so it is not a proof.
    """
    if end is _OPEN_ENDED:
        return False
    end_year, end_month = end
    start_year, start_month = start
    if end_year != start_year:
        return end_year < start_year
    return (end_month is not None and start_month is not None
            and end_month < start_month)


def _meet_at_boundary_year(earlier: tuple[tuple[int, int | None], tuple[int, int | None] | object],
                           later: tuple[tuple[int, int | None], tuple[int, int | None] | object]) -> bool:
    """True when two parsed (start, end) ranges are consecutive spans that
    share only their boundary year: `earlier` ends in year Y and `later`
    starts in Y, both stated without a month, `earlier` starts before Y and
    `later` runs past it (#666: one rank held to the year the next one
    began). Read at year precision, one year shared that way is where one
    span hands over to the next, not an overlap. Any other shape -- a month
    on either boundary, or a span that is that year alone -- is not this.
    `later`'s end must be a stated one: the caller passes no range whose
    end is blank.
    """
    (earlier_start, earlier_end), (later_start, later_end) = earlier, later
    if (earlier_end is _OPEN_ENDED or earlier_end[1] is not None
            or later_start[1] is not None):
        return False
    year = earlier_end[0]
    return (later_start[0] == year and earlier_start[0] < year
            and (later_end is _OPEN_ENDED or later_end[0] > year))


def range_is_reversed(start_date: str, end_date: str) -> bool:
    """True only when the stated data PROVES `end_date` precedes `start_date`.

    Stage 4 stores a list of separate dates ("2020, 2019, 2018, 2014",
    "October 14, 2011; September 1, 2010") as its first and last item, so
    the "range" runs backwards (#1432, UYQRUN). Read at the granularity the
    CV states, the same way `_dates_overlap_or_match` reads its boundaries:
    an unreadable boundary, an open end, or the same year with a month
    missing on either side proves nothing and returns False.
    """
    start = _overlap_boundary(start_date, is_end=False)
    end = _overlap_boundary(end_date, is_end=True)
    if start is None or end is None:
        return False
    return _ends_strictly_before(end, start)


def _dates_overlap_or_match(entry_a: dict, entry_b: dict) -> bool:
    """Return True if two entries have the same, overlapping, or unprovably
    distinct date ranges -- the dedup path's "these could be the same thing".

    Used to distinguish true duplicates (same thing listed twice) from career
    progressions (different roles at the same institution in different periods).
    If either entry lacks dates, we conservatively return True (assume possible dup).

    The comparison is granularity-honest (#553): each boundary is read at the
    precision the CV states -- (year, month) when a month is given, (year, None)
    when it is not -- and two ranges are called disjoint only when the stated
    data proves it, never by imputing a month nobody wrote. Where no proof is
    available (an unreadable boundary, or the same year with a month missing on
    either side) this returns True, the same "can't prove they differ" answer
    the missing-date guard above already gives; the decision to actually drop an
    entry stays with the content gates behind this one (`_drop_is_safe`). An
    entry whose OWN end is stated before its own start (#716) is malformed
    extraction, not a real range, and is treated the same conservative way.
    Two spans that only share their boundary year, both stated to the year
    (`_meet_at_boundary_year`: "<y1>-<y2>" then "<y2>-present"), are
    consecutive, not overlapping (#666).
    """
    start_a, end_a = _get_entry_date_range(entry_a)
    start_b, end_b = _get_entry_date_range(entry_b)
    # If either lacks dates, can't prove they're different -- allow dedup
    if not start_a or not start_b:
        return True
    # Exact match (most common for true duplicates)
    if start_a == start_b and end_a == end_b:
        return True
    boundaries = (_overlap_boundary(start_a, is_end=False),
                  _overlap_boundary(start_b, is_end=False),
                  _overlap_boundary(end_a, is_end=True),
                  _overlap_boundary(end_b, is_end=True))
    if any(b is None for b in boundaries):
        return True  # a boundary we can't read -- can't prove they differ
    start_a_b, start_b_b, end_a_b, end_b_b = boundaries
    # An inverted range (an entry's own end stated before its own start)
    # proves nothing about either entry -- it is malformed extraction, not
    # data (#716 review round 1). Conservative True, same as an unreadable
    # boundary above, rather than letting the malformed range "prove" a
    # disjointness the CV never stated.
    if (_ends_strictly_before(end_a_b, start_a_b)
            or _ends_strictly_before(end_b_b, start_b_b)):
        return True
    # A blank end reads as open-ended above, but a record dated by one year
    # alone ("<y2>  <row>" beside "<y1>-<y2>  <row>") is the same record
    # restated, not a span running on from that year: both ends must be stated.
    ends_stated = all(str(end or '').strip() for end in (end_a, end_b))
    range_a, range_b = (start_a_b, end_a_b), (start_b_b, end_b_b)
    if ends_stated and (_meet_at_boundary_year(range_a, range_b)
                        or _meet_at_boundary_year(range_b, range_a)):
        return False
    return not (_ends_strictly_before(end_a_b, start_b_b)
                or _ends_strictly_before(end_b_b, start_a_b))


# The first four-digit run in an end date: the year both date rebuckets have
# always read ("2016-10-21", "June 2015", "2015-16").
END_DATE_FOUR_DIGIT_YEAR_RE = re.compile(r'(\d{4})')
# A grant's end date lies at most this many years after the current year: the
# horizon that picks the century of a two-digit end year ("6/30/31" is 2031,
# "6/30/95" is 1995). Grant end dates run into the future, so the shared
# past-leaning pivot (core/two_digit_year.py) misreads them (EBYSBC E7).
GRANT_END_YEAR_HORIZON = 10
# mm/dd/yy or mm-dd-yy: an end date whose year is two digits -- or one, a
# truncated year ("8/30/1", RCBKFG CAOACN 589, #1343) that only the grant's
# start date can place.
TWO_DIGIT_YEAR_DATE_RE = re.compile(r'\d{1,2}[-/]\d{1,2}[-/](\d{1,2})')


def year_at_or_after(digits: str, start_year: int) -> int:
    """The first year at or after `start_year` whose last `len(digits)`
    digits are `digits`: a truncated end year read against the start year
    ("9/1/07" to "8/30/1" is 2011). Shared with the doctor's grant_bucket lint,
    so the stage-6 rebucket and the check that judges it read it alike."""
    modulus = 10 ** len(digits)
    year = start_year - start_year % modulus + int(digits)
    return year if year >= start_year else year + modulus


def grant_end_year(end_date: str | None, current_year: int,
                   start_date: str | None = None) -> int | None:
    """The year a grant's stage-4 end date names, or None when none reads.

    The first four-digit run, as before; failing that, a valid mm/dd/yy date
    (EBYSBC E7: three ended grants stayed under Current because the rebucket
    found no four-digit year in their end dates). Its century is read against
    `current_year`, not the shared past-leaning pivot: a grant's end date can
    lie in the future, so yy is 20yy up to `GRANT_END_YEAR_HORIZON` years past
    `current_year`, else 19yy. A one-digit year ("8/30/1") reads only against
    the year of `start_date` (`year_at_or_after`, #1343); with no readable
    start it reads as nothing."""
    text = str(end_date or '').strip()
    year_match = END_DATE_FOUR_DIGIT_YEAR_RE.search(text)
    if year_match:
        return int(year_match.group(1))
    short = TWO_DIGIT_YEAR_DATE_RE.fullmatch(text)
    if not short:
        return None
    digits = short.group(1)
    if len(digits) == 1:
        # `_parse_date_components` reads no one-digit year, so the month and
        # day are checked on the start year's own calendar instead.
        start = grant_end_year(start_date, current_year) if start_date else None
        if start is None:
            return None
        year = year_at_or_after(digits, start)
        return year if _parse_date_components(f'{text[:-1]}{year}')[0] else None
    if _parse_date_components(text)[0] is None:
        return None
    year = 2000 + int(digits)
    return year if year <= current_year + GRANT_END_YEAR_HORIZON else year - 100


class GrantEndDate(NamedTuple):
    """A grant's end date at the precision its stage-4 text states (#1713):
    `month` and `day` are None where the source gave none."""
    year: int
    month: int | None
    day: int | None


def grant_end_date(end_date: str | None, as_of: datetime.date,
                   start_date: str | None = None) -> GrantEndDate | None:
    """The year, month and day a grant's stage-4 end date names, or None when
    no year reads.

    The year is `grant_end_year`'s, read against `as_of.year`; the month and
    day are `_parse_date_components`'s. A two-digit or one-digit year is first
    written out as the year `grant_end_year` read, so "6/30/31" carries its
    month and day into 2031, not the shared pivot's 1931. A shape that parses
    to no month ("2026", "Fall 2026", "2015-16") is year-only."""
    year = grant_end_year(end_date, as_of.year, start_date)
    if year is None:
        return None
    text = str(end_date or '').strip()
    short = TWO_DIGIT_YEAR_DATE_RE.fullmatch(text)
    if short:
        text = f'{text[:short.start(1)]}{year}'
    _, month, day = _parse_date_components(text)
    return GrantEndDate(year, month, day)


def grant_has_ended(end: GrantEndDate, as_of: datetime.date) -> bool:
    """True when `end` is before `as_of` at the precision `end` states (#1713).

    A full date compares as a date, a year and month as a year and month, and
    a bare year as a year. A bare year equal to `as_of.year` has not ended: it
    may name any month of it, so a grant whose source gives only "2026" stays
    Current all of 2026, as it always has. A grant that ends on `as_of` itself
    has not ended either."""
    if end.month is None:
        return end.year < as_of.year
    if end.day is None:
        return (end.year, end.month) < (as_of.year, as_of.month)
    return (end.year, end.month, end.day) < (as_of.year, as_of.month, as_of.day)
