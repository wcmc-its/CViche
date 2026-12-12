"""Section F1: licensure, plus the DEA and NPI numbers (#398).

The licensure table is four columns -- state, number, date of issue, date of
last registration -- but the section's real work is that three different kinds
of identifier arrive under one taxonomy code. A state medical licence belongs in
the table; a DEA registration and an NPI belong in a separate two-row table
further down the template, which is why `_fill_dea_npi` lives here rather than
anywhere else: it is the second half of one section's output.

#821 (settled 2026-09-14): a DEA number is withheld with notice, like every
other #820/#821 protected-data category, but enforced HERE rather than by
`stage6/normalization/pii.py`'s policy table -- `_resolve_licensure` never
lets an entry it classifies as DEA reach `identifiers.dea`, whether the
classification came from a label or from the number's shape alone. The NPI
is a public identifier and still renders.

The section runs as four steps, and only the last one touches the document:

    raw stage-4 entries
        -> _normalize_licensure_entry   one LicensureEntry per raw dict
        -> _classify_licensure_entry    licence vs NPI vs DEA
        -> _resolve_licensure           LicensureResult (rows + identifiers)
        -> _fill_licensure              writes the rows into the Word table

The first three take no `docx` object and no `self.stats`, so classification
and field resolution are testable without a document, and a change to Word
table handling cannot reach them (#624 review). `_fill_licensure` reads no
`extracted_fields` at all -- every stage-4 field alias is resolved in exactly
one place, `_normalize_licensure_entry`.

Sorting the three kinds out is done by LABEL first and shape second, because
shape alone cannot do it (#573):

- the `license_type` field, when stage 4 extracted one;
- else the word "NPI" or "DEA" in the entry's raw text, at a word start and
  not running on into letters (a fused "NPI10000000040" still counts) -- the
  old substring test fired on any entry mentioning "Dean"; the agency's full
  name ("Drug Enforcement Administration") counts as the DEA label, in the
  raw text or in the state field it was extracted into (#1217). A raw-text
  DEA label makes the entry a DEA record only when it heads the text, the
  entry names no other jurisdiction, or a DEA-like number is present
  (`_is_dea_record`); a state licence that merely mentions a DEA
  registration stays a licence (ND3);
- else, and only when the entry names no state, the number's shape: an NPI
  is 10 or 11 digits, a DEA-LIKE number two letters plus seven alphanumerics
  (wider than the real two-letters-plus-seven-DIGITS format on purpose --
  this tiebreak withholds, so it fails safe by over-matching; the tight
  `_DEA_NUMBER_RE` is what may DELETE a line. See both regexes' comment). An
  all-numeric 10-11 digit state licence number is indistinguishable from an
  NPI by shape, which is why a stated jurisdiction disables the tiebreak.

One entry can be a licence row fused with the form's own "DEA number:" and
"NPI number:" lines (VXTRLC 37-39, FINSIS 616): the NPI label then made the
LICENCE number the NPI, wrote no licence row and dropped the real NPI. Such
an entry is now read as what it holds -- its DEA line cut and withheld
(`_withhold_dea_lines`), its number cell left to the licence row, and the
NPI of its text claimed beside that row (`_carried_npi`). That is the only
case in which the number cell of an NPI entry does not fill the NPI slot
(`_number_cell_is_the_npi`): a number on the line that carries the label is
the NPI whatever its length or check digit. An entry that states an NPI
number the cell does not show is reported as a render warning
(`npi_not_claimed_warning`); see the comment above `_withhold_dea_lines`.

Either match consumes the entry -- it is pulled out of the licence list, not
copied -- so a DEA number never also appears as a row in the state table. A DEA
number that the reader fused into ANOTHER licence entry's number cell (stacked
paragraphs read as one row) is cut out of that cell instead, and withheld with
the same notice (#1217). The unstructured fallback is guarded by the same two
label tests for the same reason. The NPI and DEA slots are single-valued; a
second, different candidate is ignored with a warning rather than silently
overwriting the first (#573).

`_fill_dea_npi` finds its table by scanning every table in the document for a
cell containing "DEA number", not by position. The template revision history has
moved it, and matching on content survives that. It then matches each row by
its own label, so a template that lists NPI first still fills correctly.

The row writer copes with a template whose licensure table has been narrowed:
four columns get the full record, two get state and number, and anything
narrower is left alone rather than raising.

`_fill_licensure` is pinned on the class surface by
`tests/test_stage6_import_surface.py`, and `tests/test_stage6_unrendered_recovery.py`
calls it on an instance. The mixin keeps it resolving through the MRO, which is
what that guard checks.

#1577 shape 3: a credential that is no licence (a permit, an ECFMG
certificate, an exam, a procedure credential, a technologist certificate)
coded F1, or one that is no board certification coded F2, rendered as a
nameless licence or board row. `credential_listed_as_licence` says which
records stage 6 groups under their credential's own code instead (stage
6's `_group_entries_by_code` moves them); the doctor's credential_misfiled
lint reads it to leave out the records whose render is right. A state
controlled-substance registration stays a licence row and names itself
after its state (`_controlled_substance_qualifier`), where it used to read
as a second licence in that state.
"""
import logging
import re
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, NamedTuple

try:
    from docx.table import Table
except ImportError as exc:
    raise ImportError(
        "python-docx is required for stage 6. Install with: pip install python-docx lxml"
    ) from exc

from unified_pipeline.core.credential_lines import (
    BOARD_CODE,
    LICENCE_CODE,
    CredentialHome,
    is_credential_pin,
    misfiled_credential_home,
    names_state_controlled_substance,
    opens_board_block,
)
from unified_pipeline.core.honor_lines import YEAR_RE
from unified_pipeline.core.template_boilerplate import is_template_label_line
from unified_pipeline.core.text_norm import date_clauses, record_date_anchors

from ..fan_out import LAST_STAGE4_RECORD, fallback_text
from ..formatting import EXPIRES_PREFIX, _set_font, format_date_for_section
from ..normalization import CAT_DEA, WithheldItem, line_without_edge_dates
from ..normalization.pii import _dea_check_digit_ok
from ..parsing.dates import CURRENT_DATE_VALUES, EXPIRY_LABEL
from ..parsing.text import _is_blank_field, is_label_only_record
from ..sorting import sort_entries_reverse_chronological

logger = logging.getLogger(__name__)

# NPI / DEA detection (#573). A label is the acronym at a word start and
# not running on into letters: the old substring test
# ('DEA' in text.upper()) consumed any licence row whose text mentioned
# "Dean". A trailing DIGIT is allowed because extraction sometimes fuses
# the label into the number itself ("NPI10000000040" on corpus CV HU4DXA),
# and a plain \b would reject exactly those. Shape tests are a tiebreak
# only -- see _classify_licensure_entry.
_NPI_LABEL_RE = re.compile(r'\bNPI(?![A-Za-z])', re.IGNORECASE)
# The DEA label is the acronym OR the agency's full name (#1217): a row whose
# first column spells out "Drug Enforcement Administration" (or the common
# misnomer "Agency") carries no "DEA" token at all, so the acronym test alone
# let its number render as an ordinary licence row.
_DEA_LABEL_RE = re.compile(
    r'\bDEA(?![A-Za-z])|\bDrug\s+Enforcement\s+(?:Administration|Agency)\b',
    re.IGNORECASE)
_NPI_SHAPE_RE = re.compile(r'^\d{10,11}$')

# Two DEA shapes, deliberately different widths, because the two callers
# fail in OPPOSITE directions (#821 R3 F-A).
#
# `_DEA_NUMBER_RE` is the real format -- two letters then SEVEN DIGITS (the
# first letter is the registrant type, the second the registrant's surname
# initial, the last digit a checksum). It is the only one of the two that
# may drive a DELETION: `_strip_dea_lines` removes a whole line of an
# entry's raw text on it, so a predicate wider than the thing it is named
# for silently destroys content -- the loose shape below matches every
# nine-letter English word ("Wisconsin", "Certified", "Emergency"), which
# took a fused entry's real state-licence lines out of the #221 recovery
# pass (#821 R3 F-A, found by the round-2 verifier).
#
# `_DEA_LIKE_SHAPE_RE` is that same shape widened to any alphanumeric tail,
# and it stays wide on purpose: its ONLY use is the classifier's tiebreak
# (`_classify_licensure_entry`, reached only for an entry that carries no
# NPI/DEA label at all, names no state, and DOES carry a `license_number`),
# where a match WITHHOLDS the entry instead of rendering it. Failing safe
# there means over-matching -- a DEA number mis-transcribed with a letter
# for a digit ("AB123456O") must still be withheld, and the cost of a false
# positive is one licence row withheld with a notice, not a leak. Corpus
# check before splitting the two (both farms, 196 F1 entries): zero
# `license_number` values match the loose shape but not the tight one, so
# the split changes no rendered output today.
_DEA_NUMBER_SHAPE = r'[A-Za-z]{2}\d{7}'
_DEA_NUMBER_RE = re.compile(rf'^{_DEA_NUMBER_SHAPE}$')
_DEA_LIKE_SHAPE_RE = re.compile(r'^[A-Za-z]{2}[A-Za-z0-9]{7}$')

# A DEA-number token inside a fused `license_number` cell (#1217), cut out by
# `_strip_dea_number_tokens`. The tight shape, as for `_strip_dea_lines`: this
# predicate deletes, so it must not match a nine-letter word. A leading '#' (a
# "#AB1234567" the source wrote that way) goes with the token. The shape alone
# also matches a state licence number ("ME" plus seven digits in Florida), so
# outside DEA context a token is cut only with the DEA check digit (#1658).
_FUSED_DEA_TOKEN_RE = re.compile(
    rf'(?<![A-Za-z0-9])#?{_DEA_NUMBER_SHAPE}(?![A-Za-z0-9])')
_NUMBER_SEPARATOR_RE = re.compile(r'[\s,;/]+')

# A DEA label that HEADS the entry (ND3): the label comes before any other
# word of the raw text -- leading bullets, years and punctuation aside
# ("DEA registration ...", "1994 DEA license ..."). A label further in only
# MENTIONS a DEA registration ("<state> medical license and DEA license"),
# which on its own does not make the entry a DEA record.
_DEA_HEADED_RE = re.compile(rf'^[^A-Za-z]*(?:{_DEA_LABEL_RE.pattern})',
                            re.IGNORECASE)
# A DEA number written anywhere in a DEA-mentioning entry's raw text (ND3).
# Wide on purpose, like `_DEA_LIKE_SHAPE_RE` and for the same reason -- a
# match WITHHOLDS the entry: two letters, an optional space or hyphen
# ("AB-1234567"), then seven alphanumerics of which at least one is a digit
# (a mis-transcribed "AB123456O" still counts; a nine-letter word does not).
_DEA_NUMBER_IN_TEXT_RE = re.compile(
    r'(?<![A-Za-z0-9])[A-Za-z]{2}[\s-]?(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{7}'
    r'(?![A-Za-z0-9])')
_SEPARATOR_RUN_RE = re.compile(r'(?:\s*[,;/]\s*){2,}')
# How many tokens a number cell needs before a DEA-shaped one is cut. A licence
# cell needs two: a lone token beside a stated jurisdiction can be a real state
# licence number of the same shape (#573). An NPI cell needs one: an NPI is ten
# or eleven digits and is never DEA-shaped, so a DEA-shaped token there is not
# the NPI wherever it sits.
_MIN_TOKENS_LICENSE_CELL = 2
_MIN_TOKENS_NPI_CELL = 1

# The "Date of last registration" column (#1698). Stage 4 has no
# last-registration field, so the column is filled from `expiration_date`,
# and two of that field's values state no registration date at all:
#
# - an open end ("present", "current", "active"): the licence is still held.
#   The cell stays empty and the status position says so, as `_OPEN_END_STATUS`
#   -- the word "Present" in a date cell states no date (HBALTD 21/22,
#   HVSKET 33). Not when the entry's own text says the licence is NOT active
#   (`_NOT_ACTIVE_RE`): "License #... (inactive status 1993-present)" is held
#   to the present but inactive (CKDDEG 56), so the cell stays empty instead.
# - an expiry the entry's own text labels as one ("Exp. 05-2011", "expires
#   6/30/2023", "valid through 2024"): rendered "Expires 05/2011", never bare,
#   which reads as the date the licence was last registered (MFJRKW 29). The
#   label must be followed by a date, so "Expiration" in a board's name does
#   not count.
# - an expiry labelled only by a table's column header (WBZIDP 913-918): the
#   header row reaches stage 6 as its own F1 entry -- no extracted field, no
#   digit, an expiry label and a licence-number column word
#   (`_is_expiry_column_header`) -- and each data row after it carries just
#   "<state> <number> <date>". Rows that follow the header with no gap in
#   element index are treated as labelled (`_rows_under_expiry_header`); the
#   first gap or non-licence entry ends the table.
_OPEN_END_EXPIRATIONS = CURRENT_DATE_VALUES | {'active'}
_OPEN_END_STATUS = 'Active'
_NOT_ACTIVE_RE = re.compile(
    r'\b(?:inactive|expired|lapsed|retired|relinquished|surrendered|revoked'
    r'|suspended)\b', re.IGNORECASE)
_EXPIRY_LABEL_RE = re.compile(
    rf'\b{EXPIRY_LABEL}\.?(?:\s+date)?\s*:?\s*\d', re.IGNORECASE)
_EXPIRY_COLUMN_LABEL_RE = re.compile(rf'\b{EXPIRY_LABEL}\b', re.IGNORECASE)
_NUMBER_COLUMN_LABEL_RE = re.compile(
    r'(?:\blicen[cs]e\b|\bnumber\b|\bno\b|#)', re.IGNORECASE)
_DIGIT_RE = re.compile(r'\d')

# Classification results for one F1 entry.
KIND_LICENSE = 'license'
KIND_NPI = 'npi'
KIND_DEA = 'dea'


@dataclass(frozen=True)
class LicensureEntry:
    """One F1 entry with the stage-4 field aliases already resolved.

    Built only by `_normalize_licensure_entry`. Nothing downstream reads
    `extracted_fields`, so there is one place -- and one place only -- where
    'state_country' vs 'state' vs 'jurisdiction' is decided.

    `pinned_line` is the record's own line (`fan_out.fallback_text`) when
    stage 3b's credential pin recoded it (`is_credential_pin`), '' for
    every other record: what names a pinned row with no state and no
    number (`_unstated_state_name`, #1577).
    """

    state: str = ''
    number: str = ''
    issue_date: str = ''
    expiration_date: str = ''
    license_type: str = ''
    status: str = ''
    original_text: str = ''
    expiry_by_column_header: bool = False
    pinned_line: str = ''


@dataclass(frozen=True)
class LicenseRecord:
    """One row of the licensure table, dates already formatted for F1.

    `last_registration_date` is named for the WCM template column it fills;
    stage 4's extraction schema has no separate field for it, so the closest
    available value -- `expiration_date` -- is what gets put there, except an
    open end or a labelled expiry (`_last_registration_cell`, #1698).
    """

    state: str = ''
    number: str = ''
    issue_date: str = ''
    last_registration_date: str = ''
    #: The raw stage-4 entry this row renders, for the row receipt (#534);
    #: not part of the row, so two equal rows compare equal.
    source: Mapping[str, Any] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class IdentifierSet:
    """The two single-valued identifier slots of the DEA/NPI table.

    `None` means no candidate was seen at all; it is written to the document
    as an empty string, which blanks any stale template value.

    `dea` is ALWAYS `None` (#821): every entry `_resolve_licensure`
    classifies as DEA is withheld, never claimed into this slot -- see
    `LicensureResult.dea_withheld`.
    """

    dea: str | None = None
    npi: str | None = None


@dataclass(frozen=True)
class LicensureResult:
    """Everything section F1 renders, decided without touching a document.

    `dea_withheld` is #821's decision surfacing out of a pure function: True
    when at least one entry classified as DEA. `_fill_licensure` is the one
    that touches `self._pii_result` and the document, so it is the one that
    records the `WithheldItem` and skips writing a value -- this field is
    what tells it to.
    """

    licenses: tuple[LicenseRecord, ...]
    identifiers: IdentifierSet
    dea_withheld: bool = False
    #: Raw entries that write no licence row on purpose (#534): a DEA record
    #: (withheld with notice), the NPI the identifier table shows, the
    #: source table's own header row (#1254), and a form question left
    #: unanswered (`_is_unanswered_form_question`).
    no_row: tuple[Mapping[str, Any], ...] = ()
    #: Raw entries that state an NPI number the NPI cell does not show
    #: (`_states_an_npi`): `_fill_licensure` reports each as a render warning.
    npi_not_claimed: tuple[Mapping[str, Any], ...] = ()


def _classify_licensure_entry(state: str, license_number: str,
                              license_type: str, original_text: str) -> str:
    """Classify one F1 entry as KIND_NPI, KIND_DEA or KIND_LICENSE.

    Routes on the label first: the `license_type` field when stage 4
    extracted one, else an explicit NPI/DEA word in the raw text. The
    number-shape tests run only for unlabelled entries that name no state,
    because a 10-11 digit state licence number is indistinguishable from an
    NPI by shape alone -- shape-first classification consumed real state
    licences (#573).
    """
    label = str(license_type or '').lower()
    text = str(original_text or '')
    # Bounded the same way as the raw-text checks below (#658), same reason:
    # a bare `'npi'`/`'dea' in label` substring test matches the acronym
    # embedded in an unrelated word (e.g. a `license_type` of "Idea for
    # renewal"), the same class of false positive the raw-text
    # `_NPI_LABEL_RE`/`_DEA_LABEL_RE` fix (#573) exists to prevent for
    # "Dean".
    if _NPI_LABEL_RE.search(label):
        return KIND_NPI
    if _DEA_LABEL_RE.search(label):
        return KIND_DEA
    if _NPI_LABEL_RE.search(text):
        return KIND_NPI
    return _classify_without_npi_label(state, license_number, text)


def _classify_without_npi_label(state: str, license_number: str, text: str) -> str:
    """The kind of an F1 entry no NPI label decides: the second half of
    `_classify_licensure_entry`, and the whole of it for an entry whose NPI
    label does not make its number cell the NPI (`_carried_npi`)."""
    if _DEA_LABEL_RE.search(text) or _DEA_LABEL_RE.search(str(state or '')):
        return (KIND_DEA if _is_dea_record(state, license_number, text)
                else KIND_LICENSE)
    if not license_number:
        return KIND_LICENSE
    if not state:
        if _NPI_SHAPE_RE.match(license_number):
            return KIND_NPI
        if _DEA_LIKE_SHAPE_RE.match(license_number):
            return KIND_DEA
    return KIND_LICENSE


def _is_dea_record(state: str, license_number: str, text: str) -> bool:
    """Whether a DEA-labelled F1 entry IS a DEA registration, rather than a
    state licence whose text merely mentions one (ND3).

    It is unless it names a non-DEA jurisdiction, carries no DEA-like number
    in its number cell or its raw text, and its raw text is not headed by
    the DEA label. Every doubtful case answers yes -- a yes withholds the
    entry (#821), a no renders it -- so only an entry that is a licence on
    every count is let through: the cost of a wrong yes is one licence row
    withheld with a notice, of a wrong no a leaked DEA number.
    """
    state_text = str(state or '')
    if not state_text or _DEA_LABEL_RE.search(state_text):
        return True
    if _DEA_HEADED_RE.search(text):
        return True
    if any(_DEA_LIKE_SHAPE_RE.match(tok)
           for tok in _NUMBER_SEPARATOR_RE.split(license_number)):
        return True
    return bool(_DEA_NUMBER_IN_TEXT_RE.search(text))


def _claim_identifier_slot(slot_name: str, current: str | None,
                           candidate: str, original_text: str) -> str:
    """Fill the single-valued NPI or DEA slot.

    When a second, different candidate arrives, keep the first (entries are
    already sorted most-recent-first) and warn instead of silently
    overwriting (#573)."""
    if current and current != candidate:
        logger.warning(
            "F1: second %s candidate %r (entry text %r) ignored; keeping %r",
            slot_name, candidate, original_text[:40], current)
        return current
    return candidate


def _normalize_licensure_entry(entry: Mapping[str, Any]) -> LicensureEntry:
    """Resolve one raw stage-4 F1 dict into a typed record.

    The `or` chains are load-bearing and are deliberately not
    `.get(key, default)`: stage 4 writes an alias as an empty string about as
    often as it omits the key, and only an `or` chain falls through on both.
    Swapping in a `.get` default would keep the empty string and stop the
    next alias ever being consulted.

    `extracted_fields` is sometimes explicitly `None` rather than absent,
    which a bare `.get('extracted_fields', {})` does not cover.
    """
    fields = entry.get('extracted_fields', {}) or {}
    return LicensureEntry(
        state=(fields.get('state_country') or fields.get('state')
               or fields.get('jurisdiction') or ''),
        number=str(fields.get('license_number')
                   or fields.get('number') or '').strip(),
        issue_date=fields.get('issue_date') or fields.get('date') or '',
        expiration_date=fields.get('expiration_date') or '',
        license_type=_field_text(fields.get('license_type')),
        status=_field_text(fields.get('status')),
        original_text=str(entry.get('text') or ''),
        pinned_line=fallback_text(entry) if is_credential_pin(entry) else '',
    )


def _field_text(value: object) -> str:
    """A stage-4 scalar as cell text: '' for a missing, blank or non-scalar
    value (a list or dict is no licence type)."""
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return str(value).strip()
    return ''


def _with_qualifier(cell: str, qualifier: str, row_text: str) -> str:
    """`cell` with `qualifier` after it in parentheses, the qualifier alone
    when the cell is empty, and `cell` unchanged when `row_text` already
    holds the qualifier as whole words.

    The licence table has no column for the licence type or its status
    (EBYSBC E14): the type follows the state ("<state> (<type>)", MYNQRA
    56) and the status the last registration date ("<date> (<status>)",
    SEKQUI 33/34), so a relinquished licence no longer reads as one that
    simply lapsed."""
    if not qualifier or re.search(rf'(?<!\w){re.escape(qualifier)}(?!\w)',
                                  row_text, re.IGNORECASE):
        return cell
    return f"{cell} ({qualifier})" if cell else qualifier


def _last_registration_cell(entry: LicensureEntry) -> str:
    """The "Date of last registration" cell: the expiration date with the
    status after it (`_with_qualifier`), except where the expiration date is
    no registration date (#1698; see `_OPEN_END_EXPIRATIONS`)."""
    expiration = entry.expiration_date
    status = entry.status
    if (isinstance(expiration, str)
            and expiration.strip().lower() in _OPEN_END_EXPIRATIONS):
        if not status and not _NOT_ACTIVE_RE.search(entry.original_text):
            status = _OPEN_END_STATUS
        return _with_qualifier('', status, '')
    date = format_date_for_section(expiration, 'F1') if expiration else ''
    if date and (entry.expiry_by_column_header
                 or _EXPIRY_LABEL_RE.search(entry.original_text)):
        date = f"{EXPIRES_PREFIX} {date}"
    return _with_qualifier(date, status, date)


def _is_expiry_column_header(entry: LicensureEntry) -> bool:
    """Whether an F1 entry is a licence table's column-header row whose end
    date column is an expiry ("State  License #  Exp date", WBZIDP 913):
    no extracted field, no digit, an expiry label and a number column."""
    if (entry.state or entry.number or entry.issue_date
            or entry.expiration_date):
        return False
    text = entry.original_text
    return (not _DIGIT_RE.search(text)
            and bool(_EXPIRY_COLUMN_LABEL_RE.search(text))
            and bool(_NUMBER_COLUMN_LABEL_RE.search(text)))


def _element_span(raw: Mapping[str, Any]) -> tuple[int, int] | None:
    """An entry's (start, end) element index, or None unless both are ints
    (a split table cell's index is a string such as "37.1")."""
    start, end = raw.get('element_idx_start'), raw.get('element_idx_end')
    if isinstance(start, int) and isinstance(end, int):
        return start, end
    return None


def _rows_under_expiry_header(
        entries: Sequence[Mapping[str, Any]]) -> set[int]:
    """The `id()`s of the raw entries whose end date an expiry column header
    labels (#1698, WBZIDP 914-918).

    Walks the entries in document order, not the sorted order
    `_resolve_licensure` renders in: a run starts at an
    `_is_expiry_column_header` entry and takes each licence row (a state or
    a number) that starts on the element right after the run's last entry
    ends, so a gap or any other entry in between ends it. An entry with no
    integer element index is never in a run.
    """
    spans = [(span, raw) for raw in entries
             if (span := _element_span(raw)) is not None]
    spans.sort(key=lambda pair: pair[0])
    labelled: set[int] = set()
    run_end: int | None = None  # where the run's last entry ends
    for (start, end), raw in spans:
        entry = _normalize_licensure_entry(raw)
        if _is_expiry_column_header(entry):
            run_end = end
        elif (run_end is not None and start == run_end + 1
              and (entry.state or entry.number)):
            labelled.add(id(raw))
            run_end = end
        else:
            run_end = None
    return labelled


def _license_record(entry: LicensureEntry) -> LicenseRecord | None:
    """The table row for an entry already classified as a licence.

    `None` means the entry contributes no row at all -- it named no
    jurisdiction, no number and carried no raw text.

    The raw-text fallback runs no NPI/DEA label re-check:
    `_classify_licensure_entry` already tests `original_text` for both labels
    before returning KIND_LICENSE. A DEA-labelled entry gets through as a
    licence only when it names a jurisdiction (`_is_dea_record`), so it
    always has a state and takes the branch above, never this one. Reaching
    the fallback therefore proves neither label is present -- re-testing
    here would only duplicate the classifier's own answer (#573 review).
    """
    state = entry.state or _unstated_state_name(entry)
    if state or entry.number:
        return LicenseRecord(
            state=_with_qualifier(state, entry.license_type or _controlled_substance_qualifier(entry),
                                  f"{entry.state} {entry.number}"),
            number=entry.number,
            issue_date=(format_date_for_section(entry.issue_date, 'F1')
                        if entry.issue_date else ''),
            last_registration_date=_last_registration_cell(entry),
        )
    if entry.original_text:
        # The whole raw text, never a slice: a silent 100-character cut
        # dropped the tail of every long credential mid-word (#1576).
        return LicenseRecord(state=entry.original_text)
    return None


#: A certificate or licence number's label before it ("certificate #", "No.").
_NUMBER_LABEL = r'(?:\b(?:certificate|cert\.?|licen[cs]e|registration)\s*)?(?:#|\bno\.?|\bnumber)?\s*:?\s*'
#: A word of a name: three letters or more.
_NAME_WORD_RE = re.compile(r'[^\W\d_]{3,}')


def line_without_number(line: str, number: str) -> str:
    """`line` less `number` and its label, and any parentheses it leaves empty."""
    if not number or number not in line:
        return line
    cut = re.sub(_NUMBER_LABEL + re.escape(number), '', line, count=1, flags=re.IGNORECASE)
    cut = re.sub(r'\s{2,}', ' ', re.sub(r'\(\s*\)', '', cut)).strip(' ,;:\t')
    return cut or line


def _unstated_state_name(entry: LicensureEntry) -> str:
    """The State cell of a licence row whose state stage 4 did not extract
    (#1577): the line's own words less its number and the dates the row's
    date cells show, so the row says what it licenses ("<Register> of
    <profession> #00000 2010-2013" reads "<Register> of <profession>", not
    " | 00000 | 2010 | 2013"); '' when the number is not on the line or no
    word is left. A row with no number is named so only when stage 3b's
    credential pin moved it (`pinned_line`: XUTTKJ 133, a prescribing
    waiver pinned F2 -> F1, printed its whole line in the State cell and
    its year in none); any other keeps its raw line, as on dev (the
    owner's decision of 2026-11-03)."""
    if not entry.number:
        name = entry.pinned_line
    elif entry.number not in entry.original_text:
        return ''
    else:
        name = line_without_number(entry.original_text, entry.number)
        if entry.number in name:
            return ''
    name = ' '.join(line_without_edge_dates(name, entry.issue_date, entry.expiration_date).split())
    return name if _NAME_WORD_RE.search(name) else ''


#: The State-cell qualifier of a state controlled-substance registration
#: (#1577): the licence table has no column that names a row's kind, so the
#: registration read as a second licence in its state.
CONTROLLED_SUBSTANCE_QUALIFIER = 'Controlled Substance Registration'


def _controlled_substance_qualifier(entry: LicensureEntry) -> str:
    """CONTROLLED_SUBSTANCE_QUALIFIER for a row with a state whose line names
    a state controlled-substance registration and no licence to practise
    (`names_state_controlled_substance`), unless its state cell already
    names one; '' otherwise."""
    if (entry.state and names_state_controlled_substance(entry.original_text)
            and not names_state_controlled_substance(entry.state)):
        return CONTROLLED_SUBSTANCE_QUALIFIER
    return ''


def _strip_dea_lines(text: str) -> str:
    """Remove only the DEA label/value line(s) of a (possibly fused) F1
    entry's raw text, keeping every other line intact (#821 R2 F4).

    `_resolve_licensure` used to blank a DEA-classified entry's `text`
    entirely; that also erased any real state-licence record lines fused
    into the SAME entry (one entry, classified once, by label or shape
    anywhere in its text -- see `_classify_licensure_entry`), which took
    them out of reach of `generate()`'s #221 post-render recovery pass too,
    since that pass reads `entry['text']` directly. A line is stripped when
    it names DEA (`_DEA_LABEL_RE`) or carries a token that is a DEA NUMBER
    (`_DEA_NUMBER_RE`: two letters then seven digits, matched per
    alphanumeric token so it cannot also consume a same-length state
    licence number sitting on the SAME line as unrelated content).

    The token test is the tight shape, never the classifier's deliberately
    loose `_DEA_LIKE_SHAPE_RE` (#821 R3 F-A): that one matches any nine
    alphanumerics opening with two letters, i.e. every nine-letter English
    word, so a fused entry's "Wisconsin ... licence" or "Certified ..."
    line was dropped here as if it were a DEA registration -- and with it
    every licence number on that line, silently, exactly the content loss
    this function was written to stop. See the two regexes' own comment for
    why the classifier keeps the wide one."""
    kept = []
    for line in str(text or '').split('\n'):
        if _DEA_LABEL_RE.search(line):
            continue
        if any(_DEA_NUMBER_RE.match(tok)
               for tok in re.findall(r'[A-Za-z0-9]+', line)):
            continue
        kept.append(line)
    return '\n'.join(kept)


def _strip_dea_number_tokens(number: str, min_tokens: int,
                             dea_context: bool) -> str:
    """Cut DEA-number tokens out of a fused licence or NPI number cell.

    The reader sometimes leaves several stacked credentials' numbers in ONE
    entry's number cell ("<licence>, <licence>, <npi>, <dea>"); the DEA
    registration that rode along is not the entry's own, so
    `_classify_licensure_entry` (one verdict per entry) cannot see it (#1217).
    Only the tight DEA shape is cut (`_FUSED_DEA_TOKEN_RE`), and only from a
    cell of at least `min_tokens` tokens (`_MIN_TOKENS_LICENSE_CELL`,
    `_MIN_TOKENS_NPI_CELL`: why the two kinds differ is on those constants).
    Without `dea_context` (`_has_dea_context`) a token is cut only when it
    carries the DEA check digit, so a state licence number of the same
    shape keeps its place in the cell (#1658). Returns `number` unchanged
    when no token was cut.
    """
    if len(_NUMBER_SEPARATOR_RE.split(number.strip())) < min_tokens:
        return number
    cut = _FUSED_DEA_TOKEN_RE.sub(
        lambda m: ('' if dea_context or _dea_check_digit_ok(m.group(0))
                   else m.group(0)), number)
    if cut == number:
        return number
    return _SEPARATOR_RUN_RE.sub(', ', cut).strip(' ,;/')


def _has_dea_context(entry: LicensureEntry, kind: str) -> bool:
    """Whether a DEA-shaped token in this entry's number cell is a DEA number
    without the check digit: the cell is an NPI's (an NPI is never
    DEA-shaped, and the two share one identifier table), or the entry's raw
    text names DEA (#1658). A state that names DEA needs no test here: that
    entry is classified DEA (`_is_dea_record`) and never reaches this cut."""
    return kind == KIND_NPI or bool(_DEA_LABEL_RE.search(entry.original_text))


def _withhold_fused_dea(raw: MutableMapping[str, Any], entry: LicensureEntry,
                        min_tokens: int,
                        dea_context: bool) -> tuple[LicensureEntry, bool]:
    """Withhold a DEA number riding in a licence or NPI entry's number cell.

    Returns the entry with the token cut out and True when one was; the
    entry is returned untouched with False otherwise. The entry keeps the
    kind it was classified as -- only the token is not its own. A cut also
    strips the DEA line from `raw['text']`, the text the #221 recovery pass
    re-reads, exactly as for a DEA-classified entry (see `_resolve_licensure`).
    """
    number = _strip_dea_number_tokens(entry.number, min_tokens, dea_context)
    if number == entry.number:
        return entry, False
    raw['text'] = _strip_dea_lines(entry.original_text)
    return replace(entry, number=number), True


def _has_npi_shaped_token(text: str) -> bool:
    """Whether `text` holds a run of digits shaped like an NPI (`_NPI_SHAPE_RE`)."""
    return any(_NPI_SHAPE_RE.match(run) for run in re.findall(r'\d+', text))


# An NPI is 10 digits whose last is a Luhn check digit computed with the
# card-issuer prefix 80840 in front (CMS's NPI standard).
_NPI_LENGTH = 10
_NPI_LUHN_PREFIX = '80840'


def _passes_npi_check_digit(token: str) -> bool:
    """Whether a run of ASCII digits is 10 long and passes the NPI's Luhn check."""
    if len(token) != _NPI_LENGTH:
        return False
    total = 0
    for position, char in enumerate(reversed(_NPI_LUHN_PREFIX + token)):
        digit = int(char) * (2 if position % 2 else 1)
        total += digit - 9 if digit > 9 else digit
    return total % 10 == 0


def _sole_npi_token(text: str) -> str:
    """The one NPI-shaped run of digits in `text`, or '' when there is none
    or more than one: two candidates are a choice this function will not make.

    The run must also pass the NPI check digit. The text is only labelled NPI
    somewhere, so a lone licence number beside an "NPI pending" note is
    NPI-shaped too; claiming it would show a licence number as the NPI and
    drop the licence line.
    """
    runs = [run for run in re.findall(r'[0-9]+', text) if _NPI_SHAPE_RE.match(run)]
    return runs[0] if len(runs) == 1 and _passes_npi_check_digit(runs[0]) else ''


class _TextNpi(NamedTuple):
    """An NPI read from an entry's text, to be claimed after every number-cell
    NPI. `carried` is True when the entry is another credential's record that
    carries the NPI beside it (`_carried_npi`): that entry writes its own row."""

    token: str
    raw: Mapping[str, Any]
    carried: bool = False


def _claim_text_npis(npi_number: str | None, text_npis: Sequence[_TextNpi],
                     no_row: list[Mapping[str, Any]]) -> str | None:
    """Claim the NPI an NPI-labelled entry holds only in its text (JWVTMA-04).

    Stage 4 sometimes leaves `license_number` empty on an "NPI number:" row
    whose number sits in the text. Such a number is claimed after every
    entry whose number cell holds one, so it only fills a slot those left
    empty, and with the same keep-first-and-warn rule. An entry whose number
    is the one the slot shows writes no row (`no_row`); a different one is
    left off it, so the receipt reports it lost, as before. A carried NPI's
    entry is never set aside: its receipt is the licence row it writes.
    """
    for token, raw, carried in text_npis:
        npi_number = _claim_identifier_slot('NPI', npi_number, token, str(raw.get('text') or ''))
        if npi_number == token and not carried:
            no_row.append(raw)
    return npi_number


# --- VXTRLC: a licence fused with the form's DEA and NPI lines ---------------
#
# Stage 2 can hand over ONE F1 entry made of several source lines: a state
# licence row, then the form's "DEA number:" line, then its "NPI number:"
# line. Stage 4 reads the licence into the fields (the F1 schema has no other
# slot), and the entry-level verdict of `_classify_licensure_entry` then took
# the NPI label anywhere in the text to mean the NUMBER CELL is the NPI: the
# licence number was printed in the NPI cell, the licence row was not written,
# the real NPI was dropped, and the entry was set aside as placed. Two
# readings, each of one thing, replace that verdict:
#
# - `_withhold_dea_lines` cuts a DEA-headed LINE out of an entry stage 4 read
#   as a licence, and withholds it (#821), so the licence beside it is not
#   withheld with it. A line is what stage 2 joined: a tab between two
#   paragraphs, a newline between two table rows or at a line break.
# - `_number_cell_is_the_npi` says whether the number cell of an entry
#   classified NPI is the NPI. It is not in this fused case only: the entry
#   names a jurisdiction or a licence, and the NPI label is on another line
#   than the number cell's. The entry is then the kind it is without the
#   label (`_classify_without_npi_label`), and the NPI in its text is claimed
#   beside it (`_carried_npi`). No check digit decides it: a mistyped NPI on
#   its own labelled line keeps the slot, as it always did.
#
# An entry that states an NPI number the NPI cell ends up not showing is
# reported (`_states_an_npi`, `npi_not_claimed_warning`): its receipt is its
# licence row, which cannot see the loss of one field.
_ENTRY_LINE_SEPARATOR_RE = re.compile(r'([\t\n])')
#: A form's list marker before a label ("c. DEA number:", "d) NPI").
_LIST_MARKER = r'(?:[A-Za-z][.)]\s+)?'
_DEA_LINE_RE = re.compile(rf'^[^A-Za-z]*{_LIST_MARKER}(?:{_DEA_LABEL_RE.pattern})', re.IGNORECASE)
#: Text that ends in an NPI label naming what comes next: the label heads its
#: line, and only label furniture ("number", "no.", "#", "(optional)", a
#: colon, a cell or line break) stands between it and the end.
_NPI_NAMES_NEXT_RE = re.compile(
    rf'(?:^|[\t\n])[^A-Za-z\t\n]*{_LIST_MARKER}NPI(?![A-Za-z])'
    r'(?:[^A-Za-z0-9]*(?:number|no|optional)(?![A-Za-z]))*[^A-Za-z0-9]*$', re.IGNORECASE)
#: The NPI label as a CV writes it on the line of the number it names: the
#: acronym anywhere on the line as a word, or the name spelled out.
_NPI_WRITTEN_LABEL_RE = re.compile(
    rf'{_NPI_LABEL_RE.pattern}|\bNational\s+Provider\s+Identifier\b', re.IGNORECASE)
_LICENCE_WORD_RE = re.compile(r'\blicen[cs]', re.IGNORECASE)
_DIGIT_RUN_RE = re.compile(r'\d+')
#: The fewest digits of a run an NPI label names for it to be a stated NPI
#: number (a mistyped one drops a digit or two) and not a year or a date part.
_MIN_STATED_NPI_DIGITS = 7


def _entry_lines(text: str) -> list[tuple[str, str]]:
    """`text` as (separator before, line) pairs; the first separator is ''."""
    parts = ['', *_ENTRY_LINE_SEPARATOR_RE.split(text)]
    return list(zip(parts[::2], parts[1::2], strict=True))


def _is_free_of_dea(text: str, own_number: str) -> bool:
    """Whether `text` names no DEA registration and holds no DEA-like number
    other than `own_number`, the number cell the licence row prints anyway
    (a state abbreviation before a seven-digit licence number reads DEA-like)."""
    rest = text.replace(own_number, ' ') if own_number else text
    return not (_DEA_LABEL_RE.search(rest) or _DEA_NUMBER_IN_TEXT_RE.search(rest))


def _dates_are_on(entry: LicensureEntry, kept: str, cut: str) -> bool:
    """Whether no date field of the entry reads a year that only `cut` holds."""
    cut_only = set(YEAR_RE.findall(cut)) - set(YEAR_RE.findall(kept))
    return cut_only.isdisjoint(YEAR_RE.findall(f"{entry.issue_date} {entry.expiration_date}"))


def _withhold_dea_lines(raw: MutableMapping[str, Any],
                        entry: LicensureEntry) -> tuple[LicensureEntry, bool]:
    """Cut the DEA-headed lines out of a licence entry fused with them.

    Returns the entry less those lines and whether one of them held a value
    (a digit) to withhold; the entry untouched and False when nothing is cut.
    `raw['text']` loses the same lines, as for every withheld DEA record (see
    `_resolve_licensure`). Every doubtful case cuts nothing, which leaves the
    entry to `_is_dea_record` and withholds it whole. Lines are cut only when:

    - the entry's first line is not one of them: an entry headed by the DEA
      label is a DEA record, and the lines after it are its own (UHBORP 72:
      the agency's name and dates, then its department);
    - stage 4 read a licence number, not DEA-like, that is on a line that
      stays, and no date field reads a year only a cut line holds
      (`_dates_are_on`), so the fields are the licence's and not the
      registration's;
    - what stays is free of DEA (`_is_free_of_dea`): a DEA label whose value
      sits on a line of its own (a table row's cells) is not separable.
    """
    lines = _entry_lines(entry.original_text)
    kept = [(sep, line) for sep, line in lines if not _DEA_LINE_RE.search(line)]
    if len(kept) == len(lines) or not kept or kept[0] != lines[0]:
        return entry, False
    rest = ''.join(sep + line for sep, line in kept)
    cut = ' '.join(line for _sep, line in lines if _DEA_LINE_RE.search(line))
    if (not entry.number or entry.number not in rest
            or not _is_free_of_dea(rest, entry.number)
            or not _dates_are_on(entry, rest, cut)
            or any(_DEA_LIKE_SHAPE_RE.match(token)
                   for token in _NUMBER_SEPARATOR_RE.split(entry.number))):
        return entry, False
    raw['text'] = rest
    return replace(entry, original_text=rest), bool(_DIGIT_RE.search(cut))


def _npi_named_numbers(text: str) -> list[str]:
    """The digit runs of `text` that an NPI label names (`_NPI_NAMES_NEXT_RE`)."""
    return [run.group() for run in _DIGIT_RUN_RE.finditer(text)
            if _NPI_NAMES_NEXT_RE.search(text[:run.start()])]


def _number_cell_is_the_npi(entry: LicensureEntry) -> bool:
    """Whether the number cell of an entry classified NPI is the NPI, the
    only number that may fill the NPI slot and be receipted as placed there.

    It is, as it always was, except in the one fused case: the entry names a
    jurisdiction or a licence (`_names_a_licence`), and the NPI label sits on
    another line of the text than the line the number cell is on, without
    naming that line's number as what comes next (`_NPI_NAMES_NEXT_RE`: a
    label cell above its value cell). A number on the line that carries the
    label, in any form (`_NPI_WRITTEN_LABEL_RE`), is the NPI whatever its
    length or check digit -- a mistyped NPI is the NPI all the same -- and
    so is every number of a one-line entry, a number nothing labels (the
    shape tiebreak), one stage 4's `license_type` names, and one the text
    does not hold as written, whose line cannot be told.
    """
    number, text = entry.number, entry.original_text
    at = text.find(number)
    if (_NPI_LABEL_RE.search(entry.license_type) or at < 0
            or _NPI_NAMES_NEXT_RE.search(text[:at])):
        return True
    start = max(text.rfind('\t', 0, at), text.rfind('\n', 0, at)) + 1
    own_line = _ENTRY_LINE_SEPARATOR_RE.split(text[start:], maxsplit=1)[0]
    return bool(_NPI_WRITTEN_LABEL_RE.search(own_line)
                or not _NPI_WRITTEN_LABEL_RE.search(text)
                or not _names_a_licence(entry, own_line))


def _names_a_licence(entry: LicensureEntry, own_line: str) -> bool:
    """Whether the entry names a jurisdiction (stage 4's state field) or
    the line its number cell is on names a licence."""
    return bool(str(entry.state or '').strip() or _LICENCE_WORD_RE.search(own_line))


def _carried_npi(entry: LicensureEntry, kind: str) -> tuple[str, str]:
    """(kind, NPI carried in the text) for a classified entry.

    An entry classified NPI whose number cell is not the NPI
    (`_number_cell_is_the_npi`) is the kind it is without the label, never
    NPI, and carries the one valid NPI of the rest of its text, '' when
    there is none (`_sole_npi_token`). Every other entry keeps its kind and
    carries none.
    """
    if kind != KIND_NPI or not entry.number or _number_cell_is_the_npi(entry):
        return kind, ''
    kind = _classify_without_npi_label(entry.state, entry.number, entry.original_text)
    return (KIND_LICENSE if kind == KIND_NPI else kind,
            _sole_npi_token(entry.original_text.replace(entry.number, ' ')))


def _states_an_npi(entry: LicensureEntry, kind: str) -> bool:
    """Whether the entry states an NPI number, so the NPI cell owes it one.

    An NPI entry does by its number cell, or an NPI-shaped number in its
    text. Any other entry does when the rest of its text carries the NPI
    label and an NPI-shaped number, or a run of digits the label names
    (`_MIN_STATED_NPI_DIGITS`); "NPI on file" states none.
    """
    if kind == KIND_NPI and entry.number:
        return True
    rest = (entry.original_text.replace(entry.number, ' ') if entry.number
            else entry.original_text)
    if not _NPI_LABEL_RE.search(rest):
        return False
    return _has_npi_shaped_token(rest) or any(
        len(run) >= _MIN_STATED_NPI_DIGITS for run in _npi_named_numbers(rest))


def _npi_not_claimed(stated: Sequence[Mapping[str, Any]],
                     shown: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
    """The entries of `stated` (each states an NPI number) that are none of
    `shown`, the entries whose number the NPI slot shows; by identity."""
    shown_ids = {id(raw) for raw in shown}
    return tuple(raw for raw in stated if id(raw) not in shown_ids)


#: The render-warnings check of an NPI number an entry states and the NPI
#: cell does not show.
NPI_NOT_CLAIMED_CHECK = 'licensure_npi_not_claimed'


def npi_not_claimed_warning(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The WARN render-warnings record for one entry of
    `LicensureResult.npi_not_claimed`: the element index only, never the
    entry's text or the number."""
    element_idx = raw.get('element_idx_start', '?')
    return {
        'check': NPI_NOT_CLAIMED_CHECK,
        'code': LICENCE_CODE,
        'section': 'licensure',
        'message': (f"{LICENCE_CODE}: entry at element {element_idx} states an NPI number "
                    f"that the NPI cell does not show"),
        'evidence': [f"element_idx_start={element_idx}"],
        'severity': 'WARN',
    }


# The answer cell of a form question nobody answered: the template's own
# "Yes/No/NA" (or "Yes/No") placeholder, still in place (JWVTMA-09b). Both
# are template labels (`is_template_label_line`); a respaced one is not, and
# would fail that test anyway.
_FORM_PLACEHOLDERS = frozenset({'yes/no', 'yes/no/na'})
_FORM_PIECE_SPLIT_RE = re.compile(r'[|\t\n]')


def _is_unanswered_form_question(raw: Mapping[str, Any]) -> bool:
    """Whether an F1 entry is a template question left unanswered: stage 4
    extracted nothing, one of its pieces is still the form's Yes/No
    placeholder, and every piece is a known template label
    (`is_template_label_line`, the test the Appendix drops such a line on).

    The licence table wrote it as a row, its whole text in the State cell
    ("If no license: | Yes/No/NA ..."). A filled answer ("Yes") or any piece
    that is not template text keeps the entry a row.
    """
    text = str(raw.get('text') or '')
    if not _is_blank_field(raw.get('extracted_fields') or {}):
        return False
    pieces = (piece.strip().lower() for piece in _FORM_PIECE_SPLIT_RE.split(text))
    return (any(piece in _FORM_PLACEHOLDERS for piece in pieces)
            and is_template_label_line(text))


# The words of a licence table's column labels ("State | License Number |
# Date of Issue | Date of Last Registration"). A record stage 4 extracted
# nothing from whose cells are all these words is the source table's header
# row and writes no licence row (#1254, `is_label_only_record`).
_LICENSURE_LABEL_WORDS = frozenset({
    'state', 'license', 'licence', 'number', 'date', 'issue', 'registration',
    'expiration', 'exp', 'expires', 'renewal', 'mm/dd/yyyy',
})


def _resolve_licensure(
        entries: Sequence[MutableMapping[str, Any]]) -> LicensureResult:
    """Decide the whole of section F1 without touching a document.

    Sorts, normalizes, classifies, routes each entry to the licence table or
    to one of the two identifier slots, and formats the dates. Takes no
    `docx` object and no stats counter, so a change to Word table handling
    cannot reach classification and vice versa (#624 review).

    A DEA-classified entry never reaches `identifiers.dea` (#821: withheld,
    never rendered) -- `dea_withheld` records that it happened instead, by
    classification kind rather than by re-detecting protected data with a
    second vocabulary: `_classify_licensure_entry` already tells DEA apart
    from NPI and from an ordinary licence, by label OR by number shape, and
    that is the only place in the pipeline that can (`stage6/normalization/
    pii.py`'s policy table intentionally does not reach an F1 entry's text --
    see that row's own comment). `_claim_identifier_slot`'s single-valued,
    keep-first-and-warn dedup does not apply to DEA any more: nothing is
    ever claimed, so there is nothing to conflict.

    A DEA-classified `raw` entry's `text` has its DEA line(s) stripped
    (`_strip_dea_lines`) in place, the one exception to "no side effects"
    this function has: `generate()`'s #221 post-render recovery
    (`_recover_unrendered_records`) re-scans every entry's raw text line by
    line afterwards and re-inserts any line it cannot verify rendered,
    reading `entry['text']` directly rather than this section's own output
    -- exactly the class of leak `stage6/pii_pass.py` closes for every OTHER
    category by mutating `entry['text']` in place before anything downstream
    can read it (see that module's docstring). A single-line DEA entry never
    reaches that recovery pass at all (it requires >= 2 fused record lines
    to even be considered), but a DEA number fused into a multi-line F1
    entry alongside real licence lines does, so the DEA content is stripped
    here too, at the only point that knows an entry was classified as
    DEA -- narrowly, so the fused licence lines survive for that pass to
    find, rather than being discarded along with the DEA line (#821 R2 F4:
    a whole-text blank silently dropped a fused entry's real licence lines
    from #221 recovery).
    """
    npi_number: str | None = None
    dea_withheld = False
    licenses: list[LicenseRecord] = []
    no_row: list[Mapping[str, Any]] = []
    text_npis: list[_TextNpi] = []
    npi_stated: list[Mapping[str, Any]] = []
    npi_shown: list[Mapping[str, Any]] = []  # entries whose number cell the slot shows
    under_expiry_header = _rows_under_expiry_header(entries)

    for raw in sort_entries_reverse_chronological(entries):
        if is_label_only_record(raw.get('extracted_fields'), str(raw.get('text') or ''),
                                _LICENSURE_LABEL_WORDS) or _is_unanswered_form_question(raw):
            no_row.append(raw)  # the source table's header row (#1254), or a form question
            continue
        entry = _normalize_licensure_entry(raw)
        if id(raw) in under_expiry_header:
            entry = replace(entry, expiry_by_column_header=True)

        # A DEA line fused into a licence entry is withheld on its own (VXTRLC)
        entry, dea_line_cut = _withhold_dea_lines(raw, entry)
        dea_withheld = dea_withheld or dea_line_cut

        # NPI/DEA vs state licence: label first, shape as tiebreak (#573);
        # only a number cell that is the NPI makes the entry one (VXTRLC).
        kind, carried_npi = _carried_npi(entry, _classify_licensure_entry(
            entry.state, entry.number, entry.license_type, entry.original_text))
        if _states_an_npi(entry, kind):
            npi_stated.append(raw)
        if carried_npi:
            text_npis.append(_TextNpi(carried_npi, raw, carried=True))
        if kind == KIND_DEA:
            dea_withheld = True
            raw['text'] = _strip_dea_lines(entry.original_text)
            no_row.append(raw)
            continue

        # A DEA number fused into this NPI's or licence's number cell
        # (#1217): the entry keeps its kind, the token is not its own.
        min_tokens = (_MIN_TOKENS_NPI_CELL if kind == KIND_NPI
                      else _MIN_TOKENS_LICENSE_CELL)
        entry, fused = _withhold_fused_dea(raw, entry, min_tokens,
                                           _has_dea_context(entry, kind))
        dea_withheld = dea_withheld or fused

        if kind == KIND_NPI:
            text_npi = '' if entry.number else _sole_npi_token(entry.original_text)
            if text_npi:
                text_npis.append(_TextNpi(text_npi, raw))  # claimed after the loop
                continue
            npi_number = _claim_identifier_slot(
                'NPI', npi_number, entry.number, entry.original_text)
            # The identifier table shows the claimed NPI; a label with no
            # number anywhere ("NPI number: N/A") has nothing to show. A
            # second, different NPI, or a number the slot never got, is
            # dropped: no receipt, so the ledger reports it lost.
            if entry.number and npi_number == entry.number:
                npi_shown.append(raw)
                no_row.append(raw)
            elif not entry.number and not _has_npi_shaped_token(entry.original_text):
                no_row.append(raw)
            continue

        record = _license_record(entry)
        if record is not None:
            licenses.append(replace(record, source=raw))

    npi_number = _claim_text_npis(npi_number, text_npis, no_row)
    npi_shown.extend(text_npi.raw for text_npi in text_npis if text_npi.token == npi_number)
    return LicensureResult(
        licenses=tuple(licenses),
        identifiers=IdentifierSet(dea=None, npi=npi_number),
        dea_withheld=dea_withheld,
        no_row=tuple(no_row),
        npi_not_claimed=_npi_not_claimed(npi_stated, npi_shown),
    )


# --- #1577 shape 3: a credential listed as a licence or a board certification ---
#
# A record coded F1 that Licensure reads as a licence (not an NPI or DEA
# record), or a record coded F2, is grouped under its credential's own code
# when its line names a credential whose home is another code
# (`core.credential_lines.misfiled_credential_home`, stage 3b's credential
# pin's own test): a permit, an exam, the ECFMG, a procedure credential or a
# course is B2, a registry certification coded F1 is F2, a
# controlled-substance registration coded F2 is F1. A licence row with no
# state and no number whose line names none of these stays in Licensure,
# its whole line in the State cell (the owner's decision of 2026-11-03).
# The line of the last record of a multi-record entry, whose text is the
# parent's whole line, is its own (`record_line`): the dated clause of that
# line whose years are its fields' years, else the record's own line
# (`fan_out.fallback_text`). So a licence fused with an ECFMG certificate on
# one paragraph stays a licence, and two life-support records of one line do
# not both print the line. Any other record's line is its text.
# A row of the CV's own Board Certification table (a table row under a
# heading that names board certification and nothing else,
# `core.credential_lines.opens_board_block`) that states its diplomate
# status and that stage 4 read as a board certification (it names the
# certifying board) stays in Board Certification
# (`_is_board_table_diplomate`): the owner filed it there and both readings
# agree, so its line's exam name does not move it (#1577: JZKANY 32.3, an
# NBME diplomate row of the table, left it for Other Education and printed
# its cells pipe-joined). A diplomate line in prose, and any other row of
# the table, is read by its line as before.
CREDENTIAL_REROUTE_CHECK = 'credential_listed_as_licence_reroute'
#: The section a reroute warning names, by the code a record left (the
#: `TAXONOMY_TO_SECTION` names of F1 and F2).
_REROUTED_FROM_SECTION = {LICENCE_CODE: 'licensure', BOARD_CODE: 'board_certification'}
#: What joins one clause of a paragraph to the next ("<certificate>, 2029;
#: <licence>"): not part of either clause's line.
_CLAUSE_EDGE_CHARS = ' \t;,'
#: The element type stage 2 gives a row of a source table.
_TABLE_ROW_ELEMENT = 'table_row'
#: A diplomate of a board ("Diplomate", "Diplomat", "lifetime diplomate").
_DIPLOMATE_RE = re.compile(r'\bdiplomat(?:e|s|es)?\b', re.IGNORECASE)
#: The stage-4 F2 field that names the board a certification is from.
_CERTIFYING_BOARD_KEY = 'certifying_board'


class CredentialReroute(NamedTuple):
    """Where a licence or board record belongs, and the line that says so."""
    home: CredentialHome
    line: str


def _field_years(entry: Mapping[str, Any]) -> frozenset[str]:
    """The four-digit years the record's scalar stage-4 fields write."""
    fields = entry.get('extracted_fields') or {}
    return frozenset(year for value in fields.values() if isinstance(value, (str, int))
                     for year in YEAR_RE.findall(str(value)))


def _own_dated_clause(entry: Mapping[str, Any], parent_text: str) -> str:
    """The one dated clause of `parent_text` whose years are the record's
    fields' years, or '' when there is none, or two."""
    years = _field_years(entry)
    if not years or not parent_text:
        return ''
    clauses = [clause.text.strip(_CLAUSE_EDGE_CHARS)
               for clause in date_clauses(parent_text, record_date_anchors(parent_text)) if clause.years == years]
    return clauses[0] if len(clauses) == 1 else ''


def is_last_stage4_record(entry: Mapping[str, Any]) -> bool:
    """Whether `entry` is the last of stage 4's records of a multi-record
    entry, whose text is the parent's whole line (`LAST_STAGE4_RECORD`)."""
    return LAST_STAGE4_RECORD in entry


def record_line(entry: Mapping[str, Any]) -> str:
    """The line a record stands for: its text; for the last of stage 4's
    records (whose text is the parent's whole line), its own dated clause
    of that line (`_own_dated_clause`), else its own line (`fallback_text`:
    the last record's own line, or the parent's whole line when stage 4's
    records leave words of it unheld)."""
    text = str(entry.get('text') or '')
    if not is_last_stage4_record(entry):
        return text
    return _own_dated_clause(entry, text) or fallback_text(entry)


def _is_board_table_diplomate(entry: Mapping[str, Any]) -> bool:
    """Whether `entry` is a diplomate row of the CV's own Board
    Certification table that stage 4 read as a board certification (see
    the comment above)."""
    fields = entry.get('extracted_fields') or {}
    return (entry.get('element_type') == _TABLE_ROW_ELEMENT
            and opens_board_block('', [str(level) for level in entry.get('hierarchy') or []])
            and _DIPLOMATE_RE.search(str(entry.get('text') or '')) is not None
            and bool(_field_text(fields.get(_CERTIFYING_BOARD_KEY))))


def credential_listed_as_licence(entry: Mapping[str, Any], code: str) -> CredentialReroute | None:
    """Where a record grouped under `code` (F1 or F2) belongs instead, and
    the line read (`record_line`), or None (see the comment above)."""
    line = record_line(entry)
    if code == BOARD_CODE:
        if _is_board_table_diplomate(entry):
            return None
        home = misfiled_credential_home(line, BOARD_CODE)
        return CredentialReroute(home, line) if home else None
    if code != LICENCE_CODE:
        return None
    licence = _normalize_licensure_entry(entry)
    kind = _classify_licensure_entry(licence.state, licence.number, licence.license_type,
                                     licence.original_text)
    if kind != KIND_LICENSE:
        return None
    home = misfiled_credential_home(line, LICENCE_CODE)
    return CredentialReroute(home, line) if home else None


def credential_reroute_warnings(moved: list[tuple[object, str, str]]) -> list[dict[str, Any]]:
    """One INFO render-warnings record per code the records
    `credential_listed_as_licence` regrouped left (F1, then F2), naming
    that code's section and each record by element_idx_start and the move
    only (never CV text); none when nothing moved."""
    records = []
    for source, section in _REROUTED_FROM_SECTION.items():
        left = [(idx, target) for idx, from_code, target in moved if from_code == source]
        if not left:
            continue
        records.append({
            'check': CREDENTIAL_REROUTE_CHECK,
            'code': source,
            'section': section,
            'message': (f"credential listed as a licence or board certification moved to its own "
                        f"section: {len(left)} entr{'y' if len(left) == 1 else 'ies'}"),
            'evidence': [f"element_idx_start {idx} ({source}->{target})" for idx, target in left],
            'severity': 'INFO',
        })
    return records


#: The section name the #821 Word comment names a withheld DEA number
#: under -- the same vocabulary `stage6/pii_pass.py`'s `_section_label`
#: would produce for code F1 (`TAXONOMY_TO_SECTION['F1'] = 'licensure'`,
#: title-cased), named here directly rather than imported: this package is
#: imported BY `stage_6_word_template`, not the reverse (see `pii_pass.py`'s
#: own module docstring on the same back-edge constraint).
_LICENSURE_SECTION_LABEL = "Licensure"

# The WCM template's own licensure header row (`key_files/
# wcm_cv_template_faculty_october_2022_final.docx`), normalized. On the
# zero-entry path `_fill_licensure` has no data-driven signal that
# `_find_table_after_paragraph` landed on ITS table rather than some other
# one a template variant placed right after the same heading (#862's
# positive-shape guard: every forward table scan needs one) -- the header
# row is the only thing left to check.
_LICENSURE_HEADER_CELLS = (
    'state', 'number', 'date of issue (mm/dd/yyyy)',
    'date of last registration (mm/dd/yyyy) – (mm/dd/yyyy)',
)


def _is_licensure_table(table: Table) -> bool:
    """True when `table`'s own header row is the licensure table's."""
    if not table.rows:
        return False
    cells = tuple(' '.join(c.text.split()).lower() for c in table.rows[0].cells)
    return cells == _LICENSURE_HEADER_CELLS[:len(cells)]


class LicensureSection:
    """Section F1 writers, mixed into `WCMTemplateGenerator`."""

    def _fill_licensure(self, entries: Sequence[Mapping[str, Any]]) -> None:
        """Fill F1. LICENSURE section.

        WCM template has table with: State | Number | Date of issue | Date of last registration
        Also fills DEA and NPI numbers in a separate table (Table 9).

        Rendering only: `_resolve_licensure` has already resolved the stage-4
        field aliases, routed NPI/DEA and formatted the dates, so nothing
        below reads `extracted_fields`.

        No entries still locates the licensure table and clears it (#862,
        same class as #708's board-certification fix): the WCM template
        ships a blank placeholder data row in this table, and this used to
        return before `_clear_table_data` ever ran, so that row survived
        into the delivered document on every CV with zero F1 entries. The
        clear now always runs once the table is found and its header row
        is confirmed as the licensure table's own (`_is_licensure_table`).
        There is nothing to resolve or fill from an empty entry list, so
        the function still returns right after -- the DEA/NPI table (a
        separate template table `_fill_dea_npi` writes) is untouched on
        this path, exactly as before.
        """

        if self.verbose and entries:
            logger.info("Filling Licensure (%s entries)...", len(entries))

        # Find Licensure section
        section_idx = self._find_header_paragraph("Licensure")
        if section_idx is None:
            section_idx = self._find_header_paragraph("LICENSURE")
        if section_idx is None:
            return

        table = self._find_table_after_paragraph(section_idx)
        if not table:
            return

        if not entries and not _is_licensure_table(table):
            # A forward paragraph scan, not a table-identity lookup -- on a
            # template variant this could land on a table that only
            # happens to sit after the same heading. With no entries there
            # is no data-driven signal to catch that, so refuse rather
            # than clear someone else's table (#862).
            return

        self._clear_table_data(table, keep_header=True)
        if not entries:
            return
        self.stats['tables_populated'] += 1

        result = _resolve_licensure(entries)

        # Fill regular licenses table
        for record in result.licenses:
            if self._write_license_row(table, record):
                self.stats['entries_inserted'] += 1
        for raw in result.no_row:
            self._row_receipts.set_aside(raw)
        self._section_failures.extend(
            npi_not_claimed_warning(raw) for raw in result.npi_not_claimed)

        # #821: a DEA number is withheld with notice, never written --
        # `result.identifiers.dea` is already None (`_resolve_licensure`
        # never claims one), so this only records the fact on the SAME
        # list the document-wide notice paragraph and Word comment read
        # (`self._pii_result`, populated earlier in `generate()` by
        # `run_pii_pass` for every other category -- see that row's
        # comment in `stage6/normalization/pii.py` for why this one is
        # recorded here instead).
        if result.dea_withheld:
            self._pii_result.withheld.append(
                WithheldItem(CAT_DEA, _LICENSURE_SECTION_LABEL, None))

        # Fill DEA/NPI table (Table 9 in template)
        self._fill_dea_npi(result.identifiers.dea, result.identifiers.npi)

    def _write_license_row(self, table, record: LicenseRecord) -> bool:
        """Append one licence row. False means nothing was written.

        Copes with a template whose licensure table has been narrowed: four
        columns get the full record, two get state and number, and anything
        narrower is left alone rather than raising -- and is not counted as
        inserted, because nothing reached the document.

        `table` is the caller's `docx` table and is deliberately left
        unannotated: no module under `stage6/` imports `docx`, and annotating
        it would be the first one to.
        """
        num_cols = len(table.columns)
        if num_cols < 2:
            return False

        row = table.add_row()
        self._row_receipts.wrote(row._tr, record.source)  # its entry's receipt (#534)
        if num_cols >= 4:
            row.cells[0].text = record.state or ''
            row.cells[1].text = record.number or ''
            row.cells[2].text = record.issue_date or ''
            row.cells[3].text = record.last_registration_date or ''
        else:
            row.cells[0].text = record.state or ''
            row.cells[1].text = record.number or ''

        for cell in row.cells:
            for para in cell.paragraphs:
                for run in para.runs:
                    _set_font(run)
        return True

    def _fill_dea_npi(self, dea_number: str | None,
                      npi_number: str | None) -> None:
        """Fill DEA and NPI numbers in their dedicated table.

        The WCM template has a 2-row table:
        Row 0: DEA number: (optional) | [value]
        Row 1: NPI number: (optional) | [value]

        Always finds the table and sets both cells (blanking whichever value
        is absent) rather than returning early when both are empty, so a
        second call on a reused document/generator can't leave a stale
        value from an earlier call in place.
        """
        # Find the DEA/NPI table by looking for a table containing "DEA number"
        dea_npi_table = None
        for table in self.doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    if 'dea number' in cell.text.lower():
                        dea_npi_table = table
                        break
                if dea_npi_table:
                    break
            if dea_npi_table:
                break

        if not dea_npi_table:
            return

        # Fill in the values
        for row in dea_npi_table.rows:
            if len(row.cells) >= 2:
                label = row.cells[0].text.lower()
                # Bounded the same way as `_classify_licensure_entry` (#658)
                # -- a template cell relabelled from its current "DEA
                # Number"/"NPI Number" text should not risk matching on an
                # embedded substring.
                if _DEA_LABEL_RE.search(label):
                    row.cells[1].text = dea_number or ''
                    for para in row.cells[1].paragraphs:
                        for run in para.runs:
                            _set_font(run)
                elif _NPI_LABEL_RE.search(label):
                    row.cells[1].text = npi_number or ''
                    for para in row.cells[1].paragraphs:
                        for run in para.runs:
                            _set_font(run)
