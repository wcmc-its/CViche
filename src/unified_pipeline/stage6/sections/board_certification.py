"""Section F2: board certification (#398).

Three columns -- specialty, certificate number, date -- and the section is small
enough that all of its difficulty is in one place: several certifications
routinely arrive merged into a single entry.

The writer detects that by splitting `certificate_number` on commas and
semicolons. More than one number means the entry describes more than one
certification, and its `extracted_fields` are a flattened mixture that cannot be
rendered as a single row, so it is handed to
`_parse_and_add_multiple_certifications`, which goes back to the raw text. The
same helper is the fallback when there are no structured fields at all.

That parser cannot rely on order or on separators, because the source is a table
that lost its columns, so it classifies each token by shape and rebuilds the
columns by position: a bare 4-digit token is a year, an all-digits-and-hyphens
token is a certificate number, "MOC" marks a maintenance-of-certification date,
and anything not starting with a digit is a specialty. Header rows ("Name of
Specialty", "Board Certificate #", "Date of Certification") are dropped first,
since extraction keeps them.

The section header is located by scanning for a paragraph that IS "Board
Certification" rather than by `_find_paragraph_with_text`. The template's parent
header reads "LICENSURE, BOARD CERTIFICATION", so a substring search matches it
first and would attach the certifications to the licensure table.

PR #625 review (2026-08-25) added five more pieces, all still local to this
file: entries are sorted `sort_entries_reverse_chronological` before
rendering, like the 15 sibling section writers already do; the multi-cert
dispatch decision is an explicit `_is_fused_certification()` predicate instead
of `len(cert_numbers) > 1`; the positional specialty/cert-number/year pairing
inside `_parse_and_add_multiple_certifications` is factored into
`_reconstruct_certification_rows()`, which now logs when the token counts
disagree instead of silently presenting a guess as fact (the actual pairing
math, including the row count, is unchanged -- see the HARD SAFETY GATE note
on that function); the certificate-number grammar and the MOC-token check are
each anchored instead of matching anywhere in the string; and header-line
filtering matches whole flattened-table cells exactly instead of testing
whether a header phrase merely occurs somewhere in the line.

An adversarial re-gate (2026-08-25) found `_is_fused_certification` still
over-triggers on real single certifications that say "board" twice ("Sub-
board of the American Board of Psychiatry and Neurology"; "American Board
of X, Board Eligible", which the template's own certificate column invites
by reading "Certificate # (indicate if board eligible)"). Rather than chase
the predicate further, `_backfill_missing_fields_from_structured` makes a
wrong dispatch harmless: a single reparsed row missing a certificate number
or date is filled from the entry's structured fields when they are
unambiguous, independent of why the row came up short.
"""
import logging
import re
from datetime import datetime
from typing import Literal

from unified_pipeline.core.render_check import entry_lines
from unified_pipeline.core.text_norm import MONTH_PATTERN, norm

from ..fan_out import is_split_record
from ..formatting import _set_font, format_date_for_section
from ..parsing.text import is_label_only_record
from ..sorting import sort_entries_reverse_chronological

logger = logging.getLogger(__name__)

# Token shapes for `_classify_cert_token`. Named module constants because each
# used to be written out twice, once per branch of
# `_parse_and_add_multiple_certifications` (#572).
YEAR_PATTERN = re.compile(r'^\d{4}$')
# Anchored digit groups joined by single hyphens: "123", "123-456". Was
# `^[\d\-]+$`, which also matched "-", "--", "123-" and "-123" -- bare or
# trailing/leading hyphens with no actual number either side (#625 thread
# 3850174961). Those are dropped by `_classify_cert_token` now instead of
# rendering as a certificate number.
CERTIFICATE_NUMBER_PATTERN = re.compile(r'^\d+(?:-\d+)*$')
# `\d`, not str.isdigit(): isdigit() also accepts superscripts and circled
# digits, which the original inline `re.match(r'^\d', ...)` did not.
_LEADING_DIGIT = re.compile(r'^\d')
# A specialty name has letters in it. Tightening CERTIFICATE_NUMBER_PATTERN
# (#625 thread 3850174961) means a punctuation-only token like a bare "-" or
# "--" no longer matches it, and such a token doesn't start with a digit
# either -- without this check it would fall through to the specialty
# fallback below and pollute the specialty bucket instead of being dropped.
_HAS_LETTER = re.compile(r'[A-Za-z]')
# "MOC" alone, or paired with a year ("MOC 2015", "MOC: 2015", "moc-2015"),
# case-insensitive and anchored on the whole token. Was `'MOC' in token`,
# unanchored and case-sensitive, so "NONMOC" or "Board MOC Status" -- MOC
# occurring as a substring rather than as the token's own value -- were
# misclassified as a certification year (#625 thread 3850184512).
_MOC_TOKEN_PATTERN = re.compile(r'^MOC(?:[\s:.\-]*\d{4})?$', re.IGNORECASE)

# Sidecar check name for a reconstructed row dropped for lack of a specialty and
# certificate number (#1234).
SKIPPED_ROW_CHECK = 'board_certification_row_skipped'

# A renderer-private F2 field, never a stage-4 one: the further
# recertification years a CV writes on lines of their own under an entry that
# already names a recertification (#1270, FOKNKW: "Pediatrics, October 1998
# Recertification 2005" with "2015" on the next line). A tuple of 4-digit
# years in source order, set only by `_with_further_recertification`.
LATER_RECERTIFICATIONS_FIELD = 'later_recertification_years'
# The word the Dates cell names a recertification with: "2005 (recertified
# 2015)". `_with_recertification` writes it and `_RECERTIFIED_CELL_RE` reads it
# back, so the two cannot drift apart.
_RECERTIFIED_LABEL = 'recertified'
# A Dates cell that ends by naming its recertification year(s) as events:
# "1998 (recertified 2005)" or "1998 (recertified 2005, 2015)". Only such a
# cell has a list a further recertification year can join.
_RECERTIFIED_CELL_RE = re.compile(rf'\({_RECERTIFIED_LABEL} [^()]*\)$')

CertTokenType = Literal['year', 'cert_number', 'specialty'] | None


def _classify_cert_token(token: str) -> CertTokenType:
    """Classify one token of a flattened board-certification table.

    A bare 4-digit token is a year, an all-digits-and-hyphens token is a
    certificate number, "MOC" marks a maintenance-of-certification date (kept
    with the years), and anything not starting with a digit is a specialty.
    Empty tokens and digit-led tokens matching none of the shapes classify as
    None and are dropped. A non-empty rejection (e.g. "123-", a bare "-") is
    logged at debug level so the drop is visible somewhere other than
    nowhere (§5.3/§5.10) -- empty tokens are the routine case from splitting
    on "|" and are not logged.
    """
    if YEAR_PATTERN.match(token):
        return 'year'
    if CERTIFICATE_NUMBER_PATTERN.match(token):
        return 'cert_number'
    if _MOC_TOKEN_PATTERN.match(token):
        return 'year'
    if token and _HAS_LETTER.search(token) and not _LEADING_DIGIT.match(token):
        return 'specialty'
    if token:
        logger.debug(
            "board certification: rejected token %r -- matches no known "
            "shape (year, certificate number, MOC, or specialty)", token,
        )
    return None


def _split_multi(value) -> list[str]:
    """Split a comma/semicolon-delimited field into its non-empty parts.

    Accepts a list (already split, e.g. `certificate_number` sometimes
    arrives as one from LLM extraction) or a string; always returns
    stripped, non-empty parts.
    """
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value or '').replace(';', ',').split(',') if p.strip()]


# Real ABMS board names name exactly one board and routinely contain a
# comma of their own: "American Board of Psychiatry and Neurology, Inc.",
# "American Board of Internal Medicine, Cardiovascular Disease". Splitting
# `certifying_board` on commas to detect fusion (an earlier version of
# `_is_fused_certification` did this) can't tell those apart from a genuine
# two-board fusion like "Board A, Board B" -- both split into exactly two
# comma-delimited parts. The word "board" itself is the more reliable
# signal: a real single board name contains it once ("American Board of
# ..."), so a SECOND occurrence is evidence a second board name was packed
# into the same field, independent of how many commas are in the string.
# A "Sub-board" (or "Sub board") is a division of the board already named
# ("American Board of Pediatrics, Sub-board of Neonatal-Perinatal
# Medicine"), not a second board: counting it sent QNERVB's entry to the
# text reparse, which wrote the whole line, years and all, into the board
# cell (#2157 item 28). The hyphen and space are each a word boundary, so
# the lookbehind has to exclude them explicitly.
_BOARD_WORD_RE = re.compile(r'(?<!sub-)(?<!sub )\bboard\b', re.IGNORECASE)


def _is_fused_certification(fields: dict, cert_numbers: list[str]) -> bool:
    """True when an entry's extracted fields describe more than one certification.

    The dispatch that decides between the single-row path and
    `_parse_and_add_multiple_certifications` used to be `len(cert_numbers) >
    1` alone. An entry with several specialties or dates but only one
    extracted certificate number took the single-cert path and could render a
    flattened, mixed entry as one row (#625 thread 3850459808). This also
    treats more than one `year_certified` as fusion evidence, and treats a
    second occurrence of the word "board" inside `certifying_board` as
    evidence a second board name was flattened in (see `_BOARD_WORD_RE`).

    What this predicate does NOT do, on purpose, is treat a comma inside
    `certifying_board` as fusion evidence by itself. An earlier version
    split `certifying_board` on commas/semicolons the same way as a fused
    `certificate_number`; real board names routinely contain a comma of
    their own ("American Board of Psychiatry and Neurology, Inc."), so that
    treated every genuine single-board entry with a comma in its name as
    fused and discarded its structured `certificate_number` and
    `year_certified` for a destructive text reparse -- a data-loss defect
    found reproducing HEAD~1 vs HEAD on exactly that board name (2026-08-25).
    Punctuation in a single free-text name is not reliable evidence of how
    many things are named in it; a count (of certificate numbers, of years,
    or of board-name occurrences) is.

    This still cannot see a fusion signalled only by the raw `text` (a third
    specialty with neither its own certificate number nor board name) --
    that would need extraction/normalization changes outside this file.
    """
    if len(cert_numbers) > 1:
        return True
    if len(_split_multi(fields.get('year_certified', ''))) > 1:
        return True
    board = str(fields.get('certifying_board') or '')
    return len(_BOARD_WORD_RE.findall(board)) > 1


# Off-schema key stage 4 puts what a board row says beside the board under
# ("Part 1 - Pass, 1998-07"). No column read it, so the pilot WIANVH CV's
# entries 103 and 106 rendered the board without the exam part and with a
# blank Dates cell (#1245).
_BOARD_NOTES_KEY = 'notes'


# Where a board's own name ends inside `certifying_board` and what stage 4 kept
# after it begins: "American Board of Internal Medicine (Cardiovascular
# Disease)", "<board>, Sub-board of <specialty>", "<board> - <specialty>".
_BOARD_NAME_END_RE = re.compile(r'[,;:()/\u2013\u2014]|\s-\s')


def _line_names_specialty_beside_board(board: str, specialty: str, source_text: str) -> bool:
    """Whether the CV writes `specialty` apart from a board whose own name
    holds the same word: "American Board of Pediatrics - Pediatrics", against
    "American Board of Pediatrics, 2001", whose specialty stage 4 read off
    the board's name (#2194 item 46).

    Only a line that holds `board` whole is read, with the board taken out of
    it, so another certification's line never counts. False when `board`
    already carries the specialty after its name (`_BOARD_NAME_END_RE`):
    the cell then prints it in full.
    """
    board, specialty = norm(board), norm(specialty)
    names_specialty = re.compile(rf'(?<!\w){re.escape(specialty)}(?!\w)')
    after_name = _BOARD_NAME_END_RE.split(board, maxsplit=1)[1:]
    if any(names_specialty.search(part) for part in after_name):
        return False
    return any(names_specialty.search(line.replace(board, '\n'))
               for line in map(norm, entry_lines(source_text)) if board in line)


def _board_cell_text(fields: dict, source_text: str) -> str:
    """The "Full Name of Board" cell for one entry's structured fields:
    the board, then the certification named beside it.

    A faculty CV writes "American Board of Pediatrics, Certification in
    General Pediatrics" and "American Board of Pediatrics, Certification in
    Pediatric Emergency Medicine" as two rows; stage 4 splits that into
    `certifying_board` + `specialty`, and rendering the board alone made the
    two rows read identically (faculty feedback 2026-09-15, #897). The
    specialty is appended unless the board string already contains it and
    `source_text`, this one certification's text, does not write it again
    beside the board (`_line_names_specialty_beside_board`).
    Stage 4's off-schema `notes` (`_BOARD_NOTES_KEY`) follows in
    parentheses, unless the cell already holds it.
    """
    board = str(fields.get('certifying_board') or '').strip()
    specialty = str(fields.get('specialty') or '').strip()
    cell = board
    if specialty and (specialty.casefold() not in board.casefold()
                      or _line_names_specialty_beside_board(board, specialty, source_text)):
        cell = f"{board}, {specialty}" if board else specialty
    notes = fields.get(_BOARD_NOTES_KEY)
    notes = notes.strip() if isinstance(notes, str) else ''
    if notes and notes.casefold() not in cell.casefold():
        cell = f"{cell} ({notes})" if cell else notes
    return cell


def _format_certification_date_str(
    fields: dict, source_text: str = '', current_year: int | None = None,
    own_line: bool = False,
) -> str:
    """Build the F2 "yyyy-yyyy" (or "yyyy-Present") date string for one
    entry's structured fields.

    Prefers `start_date`/`end_date`; falls back to `year_certified` for the
    start. Either may be a `{start_date, end_date}` range, which renders as
    that range (#1233), the same as the equivalent "2008-2018" string always
    did. Factored out so the single-certification path and
    `_parse_and_add_multiple_certifications`'s structured-fallback (HARD
    SAFETY NET, see that function) build the same string the same way instead
    of two copies drifting apart.

    `recertification_date` is never the end of the range (EBYSBC E33, #1245)
    unless the entry's `source_text` writes the two years as one range: see
    `_with_recertification`. Further recertification years attached from
    bare-year entries below (`LATER_RECERTIFICATIONS_FIELD`, #1270) join it as
    one list: "1998 (recertified 2005, 2015)". `current_year` is passed on to
    `_with_recertification`, so a caller that pins the year pins both clocks.

    `own_line` says `source_text` is this one certification's line, so the
    further recertification years it names are this record's
    (`_every_recertification_year`); a fused line the fields detect, or a
    fanned record's parent line, names other records' years, so the callers
    for those leave it False. A fused entry the fields do not detect still
    passes True; `_every_recertification_year` reads only the one text line
    that names stage 4's year, which keeps the other lines' years out.
    """
    start_date = fields.get('start_date') or fields.get('year_certified') or ''
    end_date = fields.get('end_date') or ''
    recertification_date = fields.get('recertification_date') or ''

    start_fmt = format_date_for_section(start_date, 'F2') if start_date else ''
    end_fmt = format_date_for_section(end_date, 'F2') if end_date else ''

    if start_fmt and end_fmt:
        if end_fmt.lower() == 'present':
            return f"{start_fmt}-{_stated_expiry_year(recertification_date, current_year) or 'Present'}"
        if end_fmt != start_fmt:
            return f"{start_fmt}-{end_fmt}"
        return start_fmt
    if start_fmt and recertification_date:
        recert_fmt = format_date_for_section(recertification_date, 'F2')
        later_years = _later_recertification_years(fields)
        if later_years:
            recert_fmt = ', '.join((recert_fmt, *later_years))
        return _with_recertification(start_fmt, recert_fmt, source_text, current_year,
                                     own_line=own_line)
    if start_fmt:
        return start_fmt
    if end_fmt:
        return end_fmt
    if recertification_date:
        return format_date_for_section(recertification_date, 'F2')
    return ''


# A recertification value that is a single bare year, e.g. "2017".
_SINGLE_YEAR_RE = re.compile(r'\d{4}')
# What may join the two years of a range the CV writes itself: "2013-2023",
# "2014 - 2024", "2000/2003".
_STATED_RANGE_JOINER = r'\s*[-\u2013\u2014/]\s*'
# The month, or month and day, a stated range may write before its end year:
# "12/2014 - 12/2024", "12/01/2014 - 12/01/2024", "Dec 2014 - Dec 2024" (#2207).
# The start year needs none: `\b` already lets a month sit in front of it.
_STATED_END_MONTH = rf'(?:(?:\d{{1,2}}/){{1,2}}|(?i:{MONTH_PATTERN})\s*(?:\d{{1,2}},?\s+)?)?'


def _stated_expiry_year(recertification_date: object, current_year: int | None = None) -> str:
    """The recertification value when it is one year after the current
    one, else ''.

    Such a year can only be an expiry or a renewal-due date (see
    `_with_recertification`), so it is a better range end than the
    "Present" stage 4 wrote in `end_date`: TXTATQ 364/365 rendered
    "2008-Present" for a line that says the certificate expires 2028
    (#1245).
    """
    if not recertification_date:
        return ''
    if current_year is None:
        current_year = datetime.now().year
    recert_fmt = format_date_for_section(recertification_date, 'F2')
    if _SINGLE_YEAR_RE.fullmatch(recert_fmt) and int(recert_fmt) > current_year:
        return recert_fmt
    return ''


def _cv_states_the_range(start_fmt: str, recert_fmt: str, source_text: str) -> bool:
    """True when the source line itself writes "<start>-<recert>" as one
    range, so the range is the CV's own wording, not a derived one. Either
    year may carry a month ("12/2014 - 12/2024", #2207), and each date may
    sit in its own parentheses ("(12/01/2014) - (12/01/2024)")."""
    if not source_text or not _SINGLE_YEAR_RE.fullmatch(recert_fmt):
        return False
    pattern = rf'\b{re.escape(start_fmt)}\)?{_STATED_RANGE_JOINER}\(?{_STATED_END_MONTH}{recert_fmt}\b'
    return re.search(pattern, str(source_text)) is not None


# The years the source line names straight after a recertification word:
# "Recertification 2015", "recertified 1999, 2006 and 2016",
# "Recertification: 2017 (Expires 2027)" (2017 only).
_YEAR = r'(?:19|20)\d{2}'
_RECERTIFICATION_YEARS_RE = re.compile(
    rf'\brecertif\w*[\s:]*(?:in\s+)?({_YEAR}(?:\s*(?:,|;|&|\band\b)\s*{_YEAR})*)\b',
    re.IGNORECASE)
_LISTED_YEAR_RE = re.compile(_YEAR)
# How the Dates cell joins several recertification years.
_RECERTIFICATION_YEAR_JOIN = ', '
# A line that is only a further recertification of the certification above
# it: a recertification word and years, nothing else ("Recertified 2015",
# "Recertification: 2015, 2018", "re-certified 2015 and 2025."). An
# allow-list, not a deny-list (PR #1847 review round 4): any other word on the
# line (a specialty, a board, "in", an acronym, "expires") makes it a line of
# its own, which ends the run.
_BARE_RECERTIFICATION_LINE_RE = re.compile(
    rf'(?:re-?certified|recertification)[\s:,]*(?:{_YEAR}(?:[\s,;&]+|\s*and\s*)?)+\.?',
    re.IGNORECASE)


def _every_recertification_year(recert_fmt: str, source_text: str, current_year: int) -> str:
    """Every recertification year the record's own lines name, oldest
    first, when stage 4 kept only one of them.

    `recertification_date` holds one value, so a line "Board certified 2012
    / Recertification 2015 / Recertification 2018" kept 2018 and lost 2015
    (X6 UXBHHF 123, #1245). The other years are read only when stage 4's
    year is one of them, so a year from another clause is never added;
    anything else returns `recert_fmt` unchanged.

    Only the one text line that names stage 4's year is read, with the
    certification it continues (`_own_certification_lines`). A record that
    is not fanned can still carry two certifications' lines when stage 4
    returned one record for them ("ABIM, 2005, recertified 2015\nABIM
    Cardiovascular Disease, 2008, recertified 2018"), and the first line's
    2015 is the other certification's (PR #1847 review). When no line or
    more than one line names it, `recert_fmt` is returned unchanged.
    """
    lines = str(source_text).splitlines()
    naming_it = [index for index, line in enumerate(lines)
                 if recert_fmt in _recertification_years(line)]
    if len(naming_it) != 1:
        return recert_fmt
    # A later year past `current_year` is an expiry, not a recertification,
    # as on the single-value path (PR #1847 review round 4).
    years = {year for line in _own_certification_lines(lines, naming_it[0])
             for year in _recertification_years(line)
             if int(year) <= current_year}
    return _RECERTIFICATION_YEAR_JOIN.join(sorted(years))


def _own_certification_lines(lines: list[str], index: int) -> list[str]:
    """Line `index` with the lines of the same certification: when it is a
    bare recertification line ("Recertified 2025"), the run of them it
    sits in and the certification line they follow ("ABIM, 2005\n
    Recertified 2015\nRecertified 2025", PR #1847 review); otherwise the
    bare recertification lines that follow it. Any line that is not bare
    ends the run, so another certification's years stay out, including a
    recertification line that names its own specialty ("Recertified Sleep
    Medicine 2005, recertified 2015", PR #1847 review round 4)."""
    start = index
    while start > 0 and _is_bare_recertification_line(lines[start]):
        start -= 1
    end = index + 1
    while end < len(lines) and _is_bare_recertification_line(lines[end]):
        end += 1
    return lines[start:end]


def _is_bare_recertification_line(line: str) -> bool:
    """Whether `line` is only a recertification word and its years
    (`_BARE_RECERTIFICATION_LINE_RE`), naming nothing else."""
    return _BARE_RECERTIFICATION_LINE_RE.fullmatch(line.strip()) is not None


def _recertification_years(line: str) -> list[str]:
    """The distinct years `line` names straight after a recertification word."""
    return list(dict.fromkeys(
        year
        for match in _RECERTIFICATION_YEARS_RE.finditer(line)
        for year in _LISTED_YEAR_RE.findall(match.group(1))))


def _with_recertification(
    start_fmt: str, recert_fmt: str, source_text: str = '', current_year: int | None = None,
    own_line: bool = False,
) -> str:
    """The Dates cell for a certification with a recertification value and
    no stated end.

    A CV line "certified 2005, recertified 2015" used to render "2005-2015",
    which reads as a certification that lapsed in 2015 (EBYSBC E33: BZZNRL-07,
    RVROVQ-06). The recertification year is an event, not an end, so it is
    named as one: "2005 (recertified 2015)". Three cases keep a range, because
    there the value IS an end: "Present"/"ongoing" ("2005-Present"); a
    single year after the current one, which can only be an expiry or a
    renewal-due date ("2008-2030": valid through 2030); and a range the source
    line writes itself ("2013-2023"), where stage 4 put the range's end in
    `recertification_date`. Free text that is not a date ("not required") is
    labelled rather than glued on as a range end.

    `current_year` defaults to the run's clock (§7.4): the expiry reading
    is the one output here that the date can move, and a test pins it by
    passing the year.
    """
    if current_year is None:
        current_year = datetime.now().year
    if not recert_fmt or recert_fmt == start_fmt:
        return start_fmt
    if recert_fmt.lower() == 'present':
        return f"{start_fmt}-Present"
    if _SINGLE_YEAR_RE.fullmatch(recert_fmt) and int(recert_fmt) > current_year:
        return f"{start_fmt}-{recert_fmt}"
    if _cv_states_the_range(start_fmt, recert_fmt, source_text):
        return f"{start_fmt}-{recert_fmt}"
    if own_line:
        recert_fmt = _every_recertification_year(recert_fmt, source_text, current_year)
    if recert_fmt[0].isdigit():
        return f"{start_fmt} ({_RECERTIFIED_LABEL} {recert_fmt})"
    return f"{start_fmt} (recertification: {recert_fmt})"


def _is_reconstruction_confident(
    specialties: list[str], cert_numbers: list[str], years: list[str],
) -> bool:
    """True when the recovered token counts support a positional pairing.

    `_classify_cert_token` shape-classifies tokens with no idea which table
    row each came from, so lining them up by index is a guess (#625 thread
    3850165177). The guess is at its most defensible when there is exactly
    one certificate number per specialty, and -- if any years were found at
    all -- exactly one year per specialty too; that is the shape a normal,
    unfused certification table produces. Anything else (a dropped token, a
    reordered pair, an orphaned date) means the counts disagree and the
    pairing is not to be trusted as fact.
    """
    if not specialties or not cert_numbers:
        return False
    if len(specialties) != len(cert_numbers):
        return False
    if years and len(years) != len(specialties):
        return False
    return True


def _backfill_missing_fields_from_structured(
    rows: list[tuple], fields: dict, structured_cert: str, source_text: str = '',
) -> list[tuple]:
    """Fill a blank certificate number or date in a reparsed row from the
    entry's own structured fields, when it is unambiguous to do so.

    DATA-LOSS GATE, per-FIELD/per-ROW (2026-08-25, adversarial re-gate of
    #625): `_is_fused_certification` still over-triggers on real single
    certifications -- "American Board of X, Board Eligible" (the template's
    own certificate column reads "Certificate # (indicate if board
    eligible)") contains "board" twice. ("Sub-board of the American Board
    of ..." did too until #2157 item 28; see `_BOARD_WORD_RE`.) Routed to the text reparse, when it recovers a year but no
    certificate number for that one row, the whole-entry safety net in
    `_parse_and_add_multiple_certifications` does not fire -- it only
    rescues the case where NOTHING was recovered -- so the row rendered
    with its certificate number blanked. This makes that class of mistake
    harmless instead of trying to make the predicate perfect: it does not
    matter WHY the reparse under- or over-produced rows, a row that is
    missing a field the entry's structured data already answered gets it
    filled in here.

    Safe only when there is exactly ONE reparsed row: with more than one
    row, a single structured `certificate_number`/`year_certified` cannot
    be attributed to a particular row without guessing which one it
    belongs to -- copying it into one row (or worse, all of them) would
    invent an association the entry never stated. That case is left
    exactly as the reparse produced it and logged instead, so the miss is
    visible (§5.3/§5.10) rather than silently declined. A structured field
    that is ITSELF a comma-separated list of more than one value (a
    genuine multi-certification entry) is ambiguous on its own terms and is
    never treated as a candidate, regardless of row count.
    """
    cert_candidates = _split_multi(structured_cert)
    cert_candidate = cert_candidates[0] if len(cert_candidates) == 1 else ''
    year_candidates = _split_multi(fields.get('year_certified', ''))
    date_candidate = (
        _format_certification_date_str(fields, source_text) if len(year_candidates) <= 1 else ''
    )

    if len(rows) != 1:
        missing = [
            row for row in rows
            if (not row[1] and cert_candidate) or (not row[2] and date_candidate)
        ]
        if missing:
            logger.warning(
                "board certification: %d of %d reparsed row(s) are missing "
                "a certificate number or date that the entry's structured "
                "fields cannot be attributed to a single row -- leaving "
                "blank rather than guessing which row it belongs to "
                "(certificate_number=%r, year_certified=%r)",
                len(missing), len(rows), structured_cert,
                fields.get('year_certified', ''),
            )
        return rows

    specialty, cert_num, year = rows[0]
    if not cert_num:
        if cert_candidate:
            cert_num = cert_candidate
            _log_single_row_backfill('certificate_number')
        elif len(cert_candidates) > 1:
            _log_single_row_backfill_skip('certificate_number', len(cert_candidates))
    if not year:
        if date_candidate:
            year = date_candidate
            _log_single_row_backfill('year_certified')
        elif len(year_candidates) > 1:
            _log_single_row_backfill_skip('year_certified', len(year_candidates))
    return [(specialty, cert_num, year)]


def _log_single_row_backfill(field_name: str) -> None:
    """Record that a single reparsed row took `field_name` from the entry's
    structured fields, so a rendered value's provenance (backfilled, not
    reparsed) is auditable (#696). Logs the field name and row count only --
    never the CV's value (PII)."""
    logger.info(
        "board certification: single reparsed row (1 of 1) was missing %s; "
        "backfilled from the entry's structured field (exactly one candidate)",
        field_name,
    )


def _log_single_row_backfill_skip(field_name: str, candidate_count: int) -> None:
    """Record that a single reparsed row's missing `field_name` was NOT
    backfilled because the structured field lists several values (#696).
    Count only, never the values (PII)."""
    logger.warning(
        "board certification: single reparsed row (1 of 1) is missing %s; "
        "structured field lists %d values, so none is attributable -- "
        "leaving blank rather than guessing",
        field_name, candidate_count,
    )


def _reconstruct_certification_rows(
    specialties: list[str], cert_numbers: list[str], years: list[str],
) -> list[tuple]:
    """Pair specialty/cert-number/year tokens recovered from a flattened table.

    HARD SAFETY GATE: this always pairs positionally, padding whichever list
    runs out with '' -- byte-identical to the reconstruction this replaces,
    row count included. That is deliberate: refusing to render a row here
    would drop real certification data, which is a worse outcome than an
    admitted, logged low-confidence row (see docs/DEV_WORKFLOW.md's
    no-content-loss rule). What changed is that
    `_is_reconstruction_confident` now names the disagreement and it gets
    logged, instead of a mismatched pairing being presented with the same
    silent certainty as a clean 1:1 match.
    """
    if not _is_reconstruction_confident(specialties, cert_numbers, years):
        logger.warning(
            "board certification reconstruction: %d specialty token(s), %d "
            "certificate number token(s), %d year token(s) -- counts "
            "disagree, pairing positionally with low confidence rather than "
            "dropping data",
            len(specialties), len(cert_numbers), len(years),
        )

    num_certs = max(len(specialties), len(cert_numbers), 1)
    rows = []
    for i in range(num_certs):
        specialty = specialties[i] if i < len(specialties) else ''
        cert_num = cert_numbers[i] if i < len(cert_numbers) else ''
        year = years[i] if i < len(years) else (years[-1] if years else '')
        rows.append((specialty, cert_num, year))
    return rows


# The known WCM board-certification header-row cell text (case-folded), from
# the three columns named in this module's docstring. Matched per-cell,
# exactly, rather than as a substring of the whole line -- a substring test
# ('date of certification' in line) also matched real content that happened
# to mention one of these phrases, dropping it (#625 thread 3850468238).
#
# The three entries below (name of specialty / board certificate[ #] / date
# of certification) do not match the WCM template's OWN F2 header row --
# verified 2026-08-25 via python-docx against
# key_files/wcm_cv_template_faculty_october_2022_final.docx, table 10, row
# 0: ['Full Name of Board', 'Certificate # \n(indicate if board eligible)',
# 'Dates of Certification \n(yyyy–yyyy)']. That's not a regression --
# the old substring check didn't match the real cells either -- but it does
# mean a source CV that reused the template's own header row verbatim was
# never being filtered. The three 'full name of board' / 'certificate # ...'
# / 'dates of certification ...' entries below are that real header, added
# alongside the old ones rather than in place of them: purely additive, so
# it cannot turn a previously-kept data line into a dropped one, and is
# covered by test_data_line_merely_mentioning_a_header_phrase_is_kept plus
# the new TestRealTemplateHeaderCellsAreFilteredWithoutRejectingData below.
#
# Known gap, out of this defect's scope: `entry_lines` (this module's only
# caller of this filter goes through it) splits strictly on "\n", so a
# header cell that keeps its OWN embedded line break -- as the two
# multi-line cells above do in the template -- is already broken into more
# than one physical line before this function ever sees a whole row to
# match against. Widening the set does not, and cannot, fix that; it only
# helps when the header row reaches here already flattened to one line per
# cell (see TestRealTemplateHeaderCellsAreFilteredWithoutRejectingData's
# comment for why).
_CERTIFICATION_HEADER_CELLS = {
    'name of specialty',
    'board certificate',
    'board certificate #',
    'date of certification',
    'full name of board',
    'certificate # (indicate if board eligible)',
    'dates of certification (yyyy–yyyy)',
    # The same two columns without their parentheticals, as a faculty copy of
    # an older revision carries them (A5IZ6Q, #829).
    'certificate #',
    'dates of certification',
}

_HEADER_CELL_WHITESPACE_RE = re.compile(r'\s+')


def _normalize_header_cell(cell: str) -> str:
    """Case- and whitespace-fold one flattened table cell for header matching.

    Folds any run of whitespace -- including the embedded newline the real
    WCM template header cells carry (e.g. "Certificate # \\n(indicate if
    board eligible)") -- to a single space, so a header cell that survives
    text-flattening with its line break intact still matches the
    single-line phrase in `_CERTIFICATION_HEADER_CELLS`.
    """
    return _HEADER_CELL_WHITESPACE_RE.sub(' ', cell).strip().lower()


def _is_certification_header_line(line: str) -> bool:
    """True when every cell of a flattened line is a known header phrase.

    A pipe-separated line is a header only when ALL of its cells match a
    known header phrase exactly (case-, whitespace-folded); one real data
    cell keeps the whole line. A bare (non-pipe) line is a header only when
    the whole line, normalized, matches one exactly.
    """
    cells = [_normalize_header_cell(c) for c in line.split('|')] if '|' in line else [_normalize_header_cell(line)]
    cells = [c for c in cells if c]
    if not cells:
        return False
    return all(cell in _CERTIFICATION_HEADER_CELLS for cell in cells)


def _is_header_record(fields: dict, text: str) -> bool:
    """True when an entry is the source table's own header row, extracted as
    if it were a certification.

    Stage 4 reads "Full Name of Board | Certificate # | ..." like any other
    row and returns certifying_board="Full Name of Board", which the
    single-certification path rendered as a certification (A5IZ6Q, #829).
    Every non-empty extracted value AND every text line must be a known
    header cell; one real value or line keeps the entry. (An entry with no
    values and only header lines is skipped too: the text path would render
    nothing for it anyway.)
    """
    values = [str(v) for key in ('certifying_board', 'certificate_number',
                                 'year_certified', 'recertification_date')
              for v in (fields.get(key) if isinstance(fields.get(key), list)
                        else [fields.get(key)])
              if v and str(v).strip()]
    lines = entry_lines(text or '')
    return (all(_is_certification_header_line(v) for v in values)
            and all(_is_certification_header_line(line) for line in lines))


# The words of the board-certification table's column labels, for a header
# row whose cells are not spelled exactly as `_CERTIFICATION_HEADER_CELLS`
# has them: ZXVGAC's source writes the date column as "Date" (#1254), and
# ZHEUZD's and JWVTMA's as "Dates of Certification (mm/dd/yyyy) - Start and
# End Dates" (#1365). The tokenizer keeps "mm/dd/yyyy" as one word.
_CERTIFICATION_LABEL_WORDS = frozenset({
    'full', 'board', 'specialty', 'certificate', 'certification', 'number',
    'date', 'indicate', 'if', 'eligible',
    'mm/dd/yyyy', 'start', 'end',
})


def _is_source_header_row(entry: dict) -> bool:
    """True when an F2 entry is the source table's header row: an exact
    header (`_is_header_record`), or a record stage 4 extracted nothing from
    whose cells are all column labels (`is_label_only_record`, #1254). Such
    a row is not a certification, so it writes no row."""
    fields = entry.get('extracted_fields') or {}
    text = entry.get('text', '')
    return (_is_header_record(fields, text)
            or is_label_only_record(fields, text, _CERTIFICATION_LABEL_WORDS))


# The F2 fields that identify one certification, for matching a whole-table
# entry's records against its row entries (`_parents_rendered_by_rows`).
_CERTIFICATION_IDENTITY_FIELDS = ('certifying_board', 'certificate_number', 'year_certified')


def _certification_identity(fields: object) -> tuple[str, ...] | None:
    """The case- and whitespace-folded board, certificate number and year of
    one certification record, or None when it names no board."""
    if not isinstance(fields, dict):
        return None
    identity = tuple(' '.join(str(fields.get(key) or '').split()).casefold()
                     for key in _CERTIFICATION_IDENTITY_FIELDS)
    return identity if identity[0] else None


def _certification_records(fields: dict) -> list[object]:
    """Every certification record an entry's stage-4 fields hold: the records
    of each list of records, or the fields themselves when they hold none."""
    records = [record for value in fields.values()
               if isinstance(value, list) and value and all(isinstance(r, dict) for r in value)
               for record in value]
    return records or [fields]


def _parents_rendered_by_rows(entries: list[dict]) -> list[dict]:
    """The F2 entries that are a whole source table whose rows are F2 entries
    of their own (#1254, held-out MKEQKW entry 73).

    Stage 2 can emit a table twice: once as one entry holding every line,
    header lines included, and once as one entry per data row, each naming
    the first by `parent_idx`. When stage 4 declines to split the whole-table
    entry, the text reparse writes its header lines and each data row again.
    Such an entry is redundant only when every certification record it holds
    (`_certification_records`) is one a row entry holds too, by board,
    certificate number and year; one record no row carries keeps it."""
    rows_by_parent: dict[int, set[tuple[str, ...]]] = {}
    for entry in entries:
        parent = entry.get('parent_idx')
        identity = _certification_identity(entry.get('extracted_fields'))
        if isinstance(parent, int) and identity is not None:
            rows_by_parent.setdefault(parent, set()).add(identity)
    redundant = []
    for entry in entries:
        rows = rows_by_parent.get(entry.get('element_idx_start'))
        records = _certification_records(entry.get('extracted_fields') or {})
        if rows and all(_certification_identity(record) in rows for record in records):
            redundant.append(entry)
    return redundant


def _reparse_renders_less_than_structured(rows: list[tuple]) -> bool:
    """True when the reconstructed rows would render less than the entry's
    own structured fields: no row recovered a certificate number or a date,
    or no row recovered a specialty or certificate number, so every row
    would be skipped (#1270). The second arm is what the date backfill used
    to hide: a single-line text starting with a year ("2010-2021: American
    Board of ...") classifies as no token at all, the backfill then supplies
    a date, and the row was skipped although stage 4 had its board name."""
    no_number_or_date = not any(cert_num or year for _, cert_num, year in rows)
    no_renderable_row = not any(specialty or cert_num for specialty, cert_num, _ in rows)
    return no_number_or_date or no_renderable_row


# Every F2 field that dates a certification. An entry with none of these, and
# no year in its text, has no date for a following bare-year entry to clash with.
_F2_DATE_FIELDS = ('start_date', 'end_date', 'year_certified', 'recertification_date')
# Any 4-digit token in an entry's text, certificate numbers included. Used
# only for the entry ABOVE a bare year: a hit there means the entry is
# treated as dated, so the bare year is not taken as its year_certified and
# goes on to the further-recertification check, which warns when it cannot
# attach it.
_ANY_YEAR_IN_TEXT = re.compile(r'\b\d{4}\b')
# A token shaped like a year a certification could carry. Used for the entry
# BELOW a bare year, where a certificate number misread as a date would make
# an undated certification look dated and let the bare year attach above it.
_YEAR_SHAPED_TOKEN = re.compile(r'\b(?:19|20)\d{2}\b')


def _bare_year(entry: dict) -> str:
    """The year of an F2 entry whose text is only a year and whose stage-4
    fields are all empty, or '' for any other entry (#1271)."""
    fields = entry.get('extracted_fields') or {}
    if any(str(value).strip() for value in fields.values() if value):
        return ''
    lines = [line.strip() for line in entry_lines(entry.get('text') or '')
             if not _is_certification_header_line(line)]
    if len(lines) == 1 and YEAR_PATTERN.match(lines[0]):
        return lines[0]
    return ''


def _has_any_date(entry: dict) -> bool:
    """True when an entry already carries a date, in a field or its text."""
    fields = entry.get('extracted_fields') or {}
    if any(fields.get(name) for name in _F2_DATE_FIELDS):
        return True
    return _ANY_YEAR_IN_TEXT.search(entry.get('text') or '') is not None


def _later_recertification_years(fields: dict) -> tuple[str, ...]:
    """The further recertification years attached to an entry (#1270)."""
    return tuple(fields.get(LATER_RECERTIFICATIONS_FIELD) or ())


def _latest_recertification_year(fields: dict) -> str:
    """The latest recertification year an entry names, or '' when its
    recertification is not a single year (none, a range, "Present", free
    text): only a single year has a "later" for a bare year to be."""
    later_years = _later_recertification_years(fields)
    if later_years:
        return later_years[-1]
    recert_fmt = format_date_for_section(fields.get('recertification_date') or '', 'F2')
    return recert_fmt if _SINGLE_YEAR_RE.fullmatch(recert_fmt) else ''


def _with_further_recertification(entry: dict, year: str, current_year: int) -> dict | None:
    """`entry` with a bare `year` appended as one more recertification, or
    None when the year cannot be read as one (#1270).

    FOKNKW lists "Pediatrics, October 1998  Recertification 2005" and writes
    "2015" on the next line, under the recertification column; stage 4 makes
    the 2015 an entry of its own with every field empty. It is read as a
    further recertification only when all three hold: the entry's Dates cell
    already names its recertification as an event ("1998 (recertified
    2005)", see `_with_recertification`), so there is a list to join; the
    year is later than every recertification already named, so it continues
    the list rather than contradicting it; and the year is not after
    `current_year`, since a future year is an expiry, not a recertification.
    The entry must also render as one row from its structured fields
    (`_renders_as_structured_row`): a text reparse that recovers its own year
    never reads the attached one, so the year would vanish without the
    warning. Anything else returns None, and the caller keeps the skipped-row
    warning.
    """
    fields = entry.get('extracted_fields') or {}
    latest = _latest_recertification_year(fields)
    if not latest or not int(latest) < int(year) <= current_year:
        return None
    text = entry.get('text') or ''
    if not _renders_as_structured_row(fields, text):
        return None
    date_cell = _format_certification_date_str(fields, text, current_year)
    if not _RECERTIFIED_CELL_RE.search(date_cell):
        return None
    later_years = (*_later_recertification_years(fields), year)
    return {**entry, 'extracted_fields': {**fields, LATER_RECERTIFICATIONS_FIELD: later_years}}


def _is_undated_certification(entry: dict | None) -> bool:
    """True when `entry` is a certification with no date of its own (#1270).

    In a year-first layout ("1998 Internal Medicine, recertified 2005" /
    "2015" / "Cardiology") a bare year above such an entry is more likely
    its date than a further recertification of the dated entry above, so
    the year is not attached to the dated one.

    "Undated" is read from the structured date fields and from year-shaped
    tokens in the text that are not the entry's certificate number:
    `_has_any_date` counts any 4-digit token, so "Cardiology 4521" with
    certificate number 4521 would pass as dated and the year above would
    attach to the wrong entry."""
    if entry is None:
        return False
    fields = entry.get('extracted_fields') or {}
    if any(fields.get(name) for name in _F2_DATE_FIELDS):
        return False
    certificate_numbers = set(_split_multi(fields.get('certificate_number')))
    return not any(token not in certificate_numbers
                   for token in _YEAR_SHAPED_TOKEN.findall(entry.get('text') or ''))


def _merge_bare_year(
    previous: dict, year: str, current_year: int, following: dict | None = None,
) -> dict | None:
    """The entry above a bare-year entry with that year folded in, or None
    when it cannot take the year.

    An undated entry takes it as its `year_certified` (#1271). A dated one
    takes it only as a further recertification (`_with_further_recertification`,
    #1270), and never when the entry below (`following`) is a certification
    with no date of its own, which the year may belong to instead; which of
    two dates is right is otherwise not this function's guess to make.
    """
    if not _has_any_date(previous):
        fields = {**(previous.get('extracted_fields') or {}), 'year_certified': year}
        logger.info("board certification: attached a bare-year entry to the "
                    "undated entry above it as its year_certified")
        return {**previous, 'extracted_fields': fields}
    if _is_undated_certification(following):
        return None
    merged = _with_further_recertification(previous, year, current_year)
    if merged is not None:
        logger.info("board certification: attached a bare-year entry to the "
                    "entry above it as a further recertification")
    return merged


def _attach_bare_years(
    entries: list[dict], current_year: int | None = None,
) -> tuple[list[dict], list[str]]:
    """Fold each bare-year F2 entry into the entry above it in source order.

    A CV that lists a certification and puts a year on the next line comes
    out of stage 4 as two records: the certification, and a year with every
    field empty, which used to be skipped (#1271, #1270). `_merge_bare_year`
    decides whether the entry above can take the year. When it cannot (no
    previous entry, or a dated one the year does not continue) the year is
    returned in the second list, for the caller to record as a skipped row.
    The first entry below the run of bare years is passed along too: a dated
    entry above never takes a year when that entry is a certification with
    no date of its own, however many bare years sit between them.

    Runs on source order, before the reverse-chronological sort, since only
    there is "the entry above" the line the CV wrote it under. Returns new
    entry dicts for the ones it changes; the input is not mutated.
    `current_year` defaults to the run's clock (§7.4); a test pins it.
    """
    if current_year is None:
        current_year = datetime.now().year
    kept: list[dict] = []
    unattached: list[str] = []
    for index, entry in enumerate(entries):
        year = _bare_year(entry)
        if not year:
            kept.append(entry)
            continue
        # The first entry after this run of bare years: with 2+ bare years
        # above an undated certification, none of them attaches upward.
        following = next((later for later in entries[index + 1:] if not _bare_year(later)), None)
        merged = _merge_bare_year(kept[-1], year, current_year, following) if kept else None
        if merged is None:
            unattached.append(year)
        else:
            kept[-1] = merged
    return kept, unattached


def _is_clean_specialty_only(fields: dict, text: str) -> bool:
    """True when the structured path can render this record without losing
    content: `specialty` is a non-blank string and the entry text holds at
    most one data line once header lines are filtered (#1234). A list or blank
    specialty, or a multi-line text, keeps the raw-text reparse, which still
    sees every line."""
    specialty = fields.get('specialty')
    if not isinstance(specialty, str) or not specialty.strip():
        return False
    data_lines = [line for line in entry_lines(text)
                  if not _is_certification_header_line(line)]
    return len(data_lines) <= 1


def _certificate_number_text(value: object) -> str:
    """An entry's `certificate_number` as one string; LLM extraction
    sometimes returns it as a list."""
    if isinstance(value, list):
        return ', '.join(str(n).strip() for n in value if n)
    return str(value) if value else ''


def _renders_as_structured_row(fields: dict, text: str) -> bool:
    """True when `_fill_board_certification` renders this entry as one row
    built from its structured fields, False when it sends the entry to the
    text reparse (`_parse_and_add_multiple_certifications`). The dispatch and
    the bare-year attach (#1270) both ask this, so they cannot disagree."""
    certificate_number = _certificate_number_text(fields.get('certificate_number', ''))
    if not (fields.get('certifying_board') or certificate_number
            or _is_clean_specialty_only(fields, text)):
        return False
    return not _is_fused_certification(fields, _split_multi(certificate_number))


class BoardCertificationSection:
    """Section F2 writers, mixed into `WCMTemplateGenerator`."""

    def _fill_board_certification(
        self, entries: list[dict], current_year: int | None = None,
    ) -> None:
        """Fill F2. BOARD CERTIFICATION section.

        WCM template has table with: Name of specialty | Board Certificate # | Date of Certification

        Handles cases where multiple certifications are merged into one entry.

        No F2 entries still locates the table and clears it (#708): the WCM
        template ships a blank placeholder data row in this table, and this
        used to return before `_clear_table_data` ever ran, so that row
        survived into the delivered document on every CV with zero F2
        entries. The clear now always runs once the table is found; the
        row-writing loop below is simply a no-op on an empty `entries`, so
        no separate early return is needed. `tables_populated` only counts
        an actual write -- a cleared placeholder is not a populated table.

        `current_year` defaults to the run's clock (§7.4) and is read once:
        the bare-year attach and each structured row's Dates cell get the
        same year, so a year-end rollover mid-render cannot split them.
        """
        if current_year is None:
            current_year = datetime.now().year
        if self.verbose and entries:
            logger.info("Filling Board Certification (%s entries)...", len(entries))

        # Find Board Certification section - need to find the subsection header,
        # not the main "LICENSURE, BOARD CERTIFICATION" section header
        section_idx = None
        for i, para in enumerate(self.doc.paragraphs):
            text = para.text.strip()
            # Look for exact match or starts with "Board Certification"
            if text == "Board Certification" or text.startswith("Board Certification:"):
                section_idx = i
                break
        if section_idx is None:
            return

        table = self._find_table_after_paragraph(section_idx)
        if not table:
            return

        self._clear_table_data(table, keep_header=True)
        if entries:
            self.stats['tables_populated'] += 1

        # #625 thread 3850478580: the 15 sibling section writers under this
        # same header (e.g. licensure.py) sort reverse-chronologically before
        # rendering; this one didn't. The shared sorter now also reads F2's
        # own `recertification_date` and `year_certified` (both declared by
        # F2 alone, so no other section's order can shift), which is what
        # real board-certification entries actually carry -- a certification
        # issued in 2005 and recertified in 2020 sorts as 2020.
        # Neither a source header row nor a bare year is a certification of
        # its own: the year folds into the row above or is reported as a
        # skipped row, so each is set aside for the row receipt (#534).
        # A whole-table entry whose rows are entries of their own writes none
        # either: its rows are written from those entries (#1254).
        redundant = _parents_rendered_by_rows(entries)
        for entry in entries:
            if _is_source_header_row(entry) or _bare_year(entry) \
                    or any(entry is parent for parent in redundant):
                self._row_receipts.set_aside(entry)
        entries = [e for e in entries if not _is_source_header_row(e)
                   and not any(e is parent for parent in redundant)]
        entries, unattached_years = _attach_bare_years(entries, current_year)
        for year in unattached_years:
            self._warn_skipped_certification_row(year)

        for entry in sort_entries_reverse_chronological(entries):
            self._row_receipts.begin_entry(entry)  # every row below is its receipt (#534)
            fields = entry.get('extracted_fields', {}) or {}
            original_text = entry.get('text', '')

            # Structured fields (a board, a number, or a clean specialty alone,
            # #1234) for one certification render as one row; fused entries
            # (#625 thread 3850459808) and entries with no structured fields
            # are reparsed from text. See _renders_as_structured_row.
            if _renders_as_structured_row(fields, original_text):
                certificate_number = _certificate_number_text(fields.get('certificate_number', ''))
                own_line = not is_split_record(entry)
                date_str = _format_certification_date_str(
                    fields, original_text, current_year, own_line=own_line)
                # A split record's text may be built from its fields or be its
                # parent's, so it says nothing about what the CV wrote.
                board_cell = _board_cell_text(fields, original_text if own_line else '')
                self._add_board_cert_row(table, board_cell, certificate_number, date_str)
            else:
                self._parse_and_add_multiple_certifications(table, original_text, entry)
        self._row_receipts.end_entry()  # a later row is not the last entry's (#534)

    def _parse_and_add_multiple_certifications(self, table, text: str, entry: dict):
        """Parse multiple board certifications from raw text and add rows.

        HARD SAFETY NET (data-loss gate, 2026-08-25): every caller reaches
        this because something -- `_is_fused_certification`, or the "no
        structured fields at all" branch -- decided a text reparse was
        needed. Either decision can be wrong for an entry that DOES carry a
        usable `certifying_board`/`certificate_number`/`year_certified`: an
        empty (or header-only) `text` used to make this return immediately
        with no log, silently dropping the whole row; and a reparse that
        recovers no certificate number or year for ANY row would otherwise
        discard ones the entry already had. Both now fall back to rendering
        the entry's own structured fields as a single row instead of
        rendering less than the entry already provides, and log why. This
        is independent of how good `_is_fused_certification`'s predicate
        is -- it holds even if a future change to that predicate misfires.
        """
        fields = entry.get('extracted_fields', {}) or {}
        structured_board = fields.get('certifying_board', '')
        structured_cert = fields.get('certificate_number', '')
        if isinstance(structured_cert, list):
            structured_cert = ', '.join(str(c).strip() for c in structured_cert if str(c).strip())
        else:
            structured_cert = str(structured_cert) if structured_cert else ''
        has_structured_data = bool(
            structured_board or structured_cert
            or fields.get('year_certified') or fields.get('recertification_date')
        )

        def _render_structured_fallback(reason: str):
            logger.warning(
                "board certification: %s -- rendering the entry's already-"
                "extracted fields instead of losing them (certifying_board="
                "%r, certificate_number=%r)",
                reason, structured_board, structured_cert,
            )
            self._add_board_cert_row(
                table, _board_cell_text(fields, '' if is_split_record(entry) else text), structured_cert,
                _format_certification_date_str(fields, text),
            )

        if not text:
            if has_structured_data:
                _render_structured_fallback("no free text to reparse")
            else:
                logger.debug(
                    "board certification: entry has neither text nor "
                    "structured fields -- nothing to render",
                )
            return

        # Handle pipe-separated format: "Specialty | CertNum | Year"
        # First, split on newlines and filter empty lines
        lines = entry_lines(text)

        # Skip header lines (#625 thread 3850468238: exact per-cell match, not
        # "header phrase occurs somewhere in the line" -- see
        # _is_certification_header_line).
        lines = [l for l in lines if not _is_certification_header_line(l)]

        if not lines:
            if has_structured_data:
                _render_structured_fallback(
                    "text had no data lines left after header filtering")
            return

        # Try to parse pipe-separated rows first
        # Format might be: "Specialty | CertNum | Year" on each line
        # Or mixed format from extraction artifacts

        specialties: list[str] = []
        cert_numbers: list[str] = []
        years: list[str] = []
        buckets: dict[str, list[str]] = {
            'specialty': specialties, 'cert_number': cert_numbers, 'year': years,
        }

        for line in lines:
            # A pipe-separated line carries several tokens; a bare line is one
            tokens = [p.strip() for p in line.split('|')] if '|' in line else [line.strip()]
            for token in tokens:
                token_type = _classify_cert_token(token)
                if token_type is not None:
                    buckets[token_type].append(token)

        # Match specialties with cert numbers. #625 threads 3850165177 /
        # 3850459808: reconstruction now goes through an explicit helper that
        # logs when the token counts disagree instead of silently pairing by
        # position as if it were certain -- see _reconstruct_certification_rows.
        rows = _reconstruct_certification_rows(specialties, cert_numbers, years)

        # PER-ROW SAFETY NET (2026-08-25, adversarial re-gate): the
        # whole-entry fallback right below only fires when NO row recovered
        # anything. A single row that recovered a year but not a
        # certificate number (or vice versa) slips past it -- backfill that
        # from the entry's own structured fields when unambiguous, before
        # that all-or-nothing check runs. See
        # _backfill_missing_fields_from_structured for what "unambiguous"
        # means and why multi-row entries are excluded.
        rows = _backfill_missing_fields_from_structured(rows, fields, structured_cert, text)

        # HARD SAFETY NET, continued: a reparse that recovered no
        # certificate number and no year anywhere, or no row that would
        # render at all (#1270), is strictly worse than the structured
        # fields the entry already had -- prefer those.
        if has_structured_data and _reparse_renders_less_than_structured(rows):
            _render_structured_fallback(
                "reparse recovered no certificate number or year, or no "
                "specialty or certificate number, for any row")
            return

        for specialty, cert_num, year in rows:
            # Format year as yyyy per WCM template
            if year:
                year = format_date_for_section(year, 'F2')

            if specialty or cert_num:
                self._add_board_cert_row(table, specialty, cert_num, year)
            else:
                self._warn_skipped_certification_row(year)

    def _warn_skipped_certification_row(self, year: str) -> None:
        """Record a reconstructed row dropped for having neither a specialty
        nor a certificate number, so the doctor sees it instead of the
        certification vanishing silently (#1234). The sidecar record is
        logged by `_log_validation_warnings`, so no separate log call."""
        self._section_failures.append({
            "check": SKIPPED_ROW_CHECK,
            "code": "F2",
            "section": "board_certification",
            "message": ("a reconstructed board certification row had no "
                        "specialty or certificate number and was skipped"),
            "evidence": [f"year={year}"],
            "severity": "WARN",
        })

    def _add_board_cert_row(self, table, specialty: str, cert_number: str, dates: str):
        """Add a single board certification row to the table.

        The WCM template has 3 columns; a template narrowed to 2 still gets a
        usable row (cert number and date folded into one cell). A template
        narrowed below 2 columns can't carry both a specialty and a
        certificate number, and used to leave the just-added row in the
        table with nothing written into it -- a blank row with no record of
        why (#625 thread 3850492866). It's removed and the row is skipped
        instead, with a warning logged so the loss is visible; not raised,
        because a raised exception here would abort the rest of the document
        (docs/DEV_WORKFLOW.md's no-content-loss rule -- one narrow table
        should not cost every section after it).

        That guard used to live only in the too-narrow (<2 column) branch,
        which meant a caller that supplies no content at all still wrote a
        fully blank row on the >=3 and >=2 branches, with `entries_inserted`
        incremented for it (#663 item 8). The only reproduced trigger is
        synthetic -- a caller passing all-empty or whitespace-only strings
        directly, as the tests below do -- not a confirmed corpus path; no
        production caller has been shown to reach this function with
        `specialty`, `cert_number`, and `dates` all blank. The blank check
        now runs once, before any column-count branch, so every path through
        this function shares it instead of each branch needing its own copy.
        """
        row = table.add_row()
        num_cols = len(row.cells)

        if not (
            (specialty or '').strip()
            or (cert_number or '').strip()
            or (dates or '').strip()
        ):
            row._element.getparent().remove(row._element)
            logger.warning(
                "board certification: skipping blank row -- specialty, "
                "certificate number, and dates were all empty",
            )
            return

        if num_cols >= 3:
            row.cells[0].text = specialty or ''
            row.cells[1].text = cert_number or ''
            row.cells[2].text = dates or ''
        elif num_cols >= 2:
            row.cells[0].text = specialty or ''
            row.cells[1].text = f"{cert_number} ({dates})" if dates else (cert_number or '')
        else:
            row._element.getparent().remove(row._element)
            logger.warning(
                "board certification table has %d column(s), too narrow to "
                "render a row (specialty=%r, cert_number=%r, dates=%r) -- "
                "skipping",
                num_cols, specialty, cert_number, dates,
            )
            return

        for cell in row.cells:
            for para in cell.paragraphs:
                for run in para.runs:
                    _set_font(run)
        self._row_receipts.wrote(row._tr)  # the entry `begin_entry` marked (#534)
        self.stats['entries_inserted'] += 1
