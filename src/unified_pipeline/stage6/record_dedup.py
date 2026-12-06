"""Record-level dedup across the shapes text similarity cannot pair (#666, EBYSBC E28/E10).

`dedup.deduplicate_entries` compares raw texts inside one taxonomy code, so
four kinds of copy reach the page twice:

- one grant coded M2A in one section and M2B in another (AKPQEB-04);
- one award listed under two headings, one name a word run of the other
  (EOSAFF-06);
- one fellowship or leadership role listed once under a university and once
  under its affiliated hospital (EQGGRB-07);
- an undated header line repeating a dated appointment (RVROVQ-05, OTBUCZ-03);
- one paper coded S1 in one bibliography list and S2 or S6 in another, under
  one PMID, DOI, PMCID or 5d citation (#446, a partner reviewer's returned CV);
- one paper under two other bibliography codes, a stage-2 split whose halves
  5d completed into one citation (VGHNZD-07) or one article listed again
  under Chapters (RLADNC) (#446, `_twin_drops`).

Each rule here reads `extracted_fields`, never the text, and drops only when
the two records agree on everything that tells two records of the code apart:
the name, the year (and the month when both state one), the rank words and
the institution. Every drop is appended to the run's dedup decisions, so the
sidecar and the doctor's `dedup_drops` lint see it.

Runs after `dedup.deduplicate_entries` on what it kept. Nothing here may import
`stage_6_word_template`.
"""
import re
from collections.abc import Callable
from types import MappingProxyType
from typing import NamedTuple

from .dedup import (
    _YEAR_RE,
    _citation_fullness,
    _citation_identity_keys,
    _citations_conflict,
    _decision_fields,
    _drops_a_printed_date,
    _entry_signature_words,
    _first_author,
    _identity_drop_loses_a_date,
    _is_subsequence,
    _is_word_run,
    _ordered_words,
    _other_school,
    _part_numbers,
    _rank_qualifiers,
    _singular,
    paired,
)
from .fan_out import FANNED_OUT_FROM
from .normalization.publication import ResolvedPublication, resolve_publication
from .sorting.document_order import element_idx_sort_key

# The grant codes, one record whatever its status: grant_status_corrector moves
# a copy with an amount to M2B and leaves a copy without one in M2A (AKPQEB-04).
GRANT_FAMILY_CODES = ('M2A', 'M2B', 'M2C')
HONOR_CODE = 'H'
TRAINING_CODE = 'C'
LEADERSHIP_CODE = 'L3'
APPOINTMENT_CODE = 'D1'
# The journal-article lists: peer-reviewed, reviews and editorials, case
# reports. A paper belongs in one of them, so one PMID or DOI in two is a copy
# (#446). Stage 5's `PUBLISHED_ARTICLE_CODES` names the same three; stage 6
# keeps its own copy so it does not import stage 5, and a test pins the two
# equal. In this order, so an equal pair keeps its peer-reviewed copy.
PUBLISHED_ARTICLE_CODES = ('S1', 'S2', 'S6')
# The `dedup._citation_identity_keys` kinds that pair two article lists: the
# PMID, the DOI, the PMCID, and the whole 5d citation, which a stage-2 split's
# two halves share when 3b codes them apart (VGHNZD-07: the head S2, the tail
# S1). Title + journal + year is left out: it is the weakest kind even inside
# one list, and nothing on the farm needs it across lists.
_CROSS_LIST_KEY_KINDS = frozenset({'pmid', 'doi', 'pmcid', 'citation'})
# #446: one paper under two bibliography codes that are not both article
# lists (`_twin_drops`). Every S code but S0, the researcher-profile list.
TWIN_CODES = ('S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8', 'S9')
# The codes whose copies may pair on a PMID, DOI or PMCID: articles, books,
# chapters and non-peer-reviewed papers. A submitted paper (S7), an abstract
# (S8) or a media piece (S9) can carry its paper's PMID and still be a record
# of its own (web056: an abstract under its paper's PMID), so it pairs only on
# one whole 5d citation.
_IDENTIFIER_TWIN_CODES = frozenset({'S1', 'S2', 'S3', 'S4', 'S5', 'S6'})
_CITATION_KEY_KINDS = frozenset({'citation'})
TWIN_RULE = 'cross_code_twin'
# The sidecar decision's metric for a drop made here, followed by the rule's
# name. The doctor's dedup_drops lint reads it: these drops match on fields,
# so the text coverage it tests for a text-similarity drop says nothing.
RECORD_RULE_METRIC_PREFIX = 'record='
# The dated rows that can hold an undated appointment row's titles, with the
# field that names each: an appointment, or an institutional leadership role.
_TITLE_HOLDERS = (('D1', 'title'), ('O', 'leadership_role'))

# A shorter award name inside a longer one is the same award only when it is a
# name of its own, not a generic phrase ("Teaching Award" sits inside many).
# EOSAFF-06's shorter name has 8 words.
HONOR_MIN_NAME_WORDS = 4
# A training specialty inside another ("Pediatric Critical Care" in "...
# Medicine") must be more than one word: "Surgery" sits inside every surgical
# specialty.
TRAINING_MIN_SPECIALTY_WORDS = 2
# The longest bare acronym read as an institution of unknown expansion ("NGCH").
INSTITUTION_ACRONYM_MAX_CHARS = 8

# Words every institution name shares; two names agreeing only on these are
# not shown to be one institution or a parent and its affiliate.
_GENERIC_INSTITUTION_WORDS = frozenset({
    'university', 'univ', 'hospital', 'hospitals', 'college', 'school', 'medical',
    'medicine', 'center', 'centre', 'health', 'healthcare', 'institute', 'department',
    'dept', 'division', 'children', 'childrens', 'clinic', 'clinics', 'system',
    'science', 'sciences', 'campus', 'program', 'faculty', 'graduate', 'national',
    'state', 'city', 'county', 'general', 'memorial', 'regional', 'community'})

# Abbreviations a header line and an appointment table write differently.
_TITLE_ABBREVIATIONS = MappingProxyType({
    'prof': 'professor', 'assoc': 'associate', 'asst': 'assistant',
    'clin': 'clinical', 'univ': 'university', 'dept': 'department'})
# The training level a record's type names: an intern year and a residency of
# one programme agree on specialty, years and institution and are still two
# records (#666, WWRSAL 31: stage 4 split one row naming both years into an
# intern record and a resident record, and the intern one was dropped). A type
# naming no level ("Postdoctoral Research Associate") says nothing.
_TRAINING_LEVELS = MappingProxyType({
    'intern': 'intern', 'internship': 'intern', 'resident': 'resident',
    'residency': 'resident', 'fellow': 'fellow', 'fellowship': 'fellow'})
_OPEN_END_WORDS = frozenset({'present', 'current', 'now', 'ongoing'})
_TITLE_PIECE_SEPARATOR = ';'


def _field(entry: dict, key: str) -> str:
    value = (entry.get('extracted_fields') or {}).get(key)
    return value.strip() if isinstance(value, str) else ''


def _year(value: str) -> str | None:
    match = _YEAR_RE.search(value or '')
    return match.group(0) if match else None


def _month(value: str) -> str | None:
    """The month of an ISO-shaped "YYYY-MM[-DD]" date, None otherwise."""
    match = re.match(r'(?:19|20)\d{2}-(\d{2})', value or '')
    return match.group(1) if match else None


def _same_date(first: str, second: str) -> bool:
    """Both dates name the same year, and the same month when both name one."""
    year = _year(first)
    if year is None or year != _year(second):
        return False
    months = (_month(first), _month(second))
    return None in months or months[0] == months[1]


def _norm_words(text: str) -> list[str]:
    """`_ordered_words` with abbreviations spelled out and plural s dropped
    (`dedup._singular`: "Health Sciences Center" reads as "Health Science
    Center", OTBUCZ-03)."""
    return [_singular(_TITLE_ABBREVIATIONS.get(word, word)) for word in _ordered_words(text)]


def _filled_count(entry: dict) -> int:
    fields = entry.get('extracted_fields') or {}
    return sum(1 for value in fields.values() if value not in (None, '', [], {}))


def _fuller_first(first: dict, second: dict) -> tuple[dict, dict]:
    """(kept, dropped): the copy with more filled fields, then the longer text."""
    def weight(entry: dict) -> tuple[int, int]:
        return _filled_count(entry), len(entry.get('text') or '')
    return (first, second) if weight(first) >= weight(second) else (second, first)


def _compatible(first: str, second: str) -> bool:
    """Empty on either side, or one value's words are the other's in order."""
    a, b = _norm_words(first), _norm_words(second)
    return not a or not b or _is_subsequence(a, b) or _is_subsequence(b, a)


def _same_grant(first: dict, second: dict) -> dict | None:
    """The copy to drop when two grant-family records are one grant: the same
    title, start year, role, agency and grant number."""
    title = _norm_words(_field(first, 'title'))
    if not title or title != _norm_words(_field(second, 'title')):
        return None
    if not _same_date(_field(first, 'start_date'), _field(second, 'start_date')):
        return None
    ends = (_field(first, 'end_date'), _field(second, 'end_date'))
    if all(ends) and not _same_date(*ends):
        return None
    numbers = [re.sub(r'[^a-z0-9]', '', _field(e, 'grant_number').lower()) for e in (first, second)]
    if all(numbers) and numbers[0] != numbers[1]:
        return None
    if not (_compatible(_field(first, 'pi_role'), _field(second, 'pi_role'))
            and _compatible(_field(first, 'agency'), _field(second, 'agency'))):
        return None
    return _fuller_first(first, second)[1]


def _lists_disagree(kind: str, first: tuple[dict, ResolvedPublication],
                    second: tuple[dict, ResolvedPublication]) -> bool:
    """True when two copies in two article lists that share a PMID or DOI name
    another first author or another part number: a titled commentary under
    the paper's DOI ("Editorial: <its title>" by another author), or a Part I
    and Part II that share one DOI. Inside one list `dedup._citations_conflict`
    refuses the same pairs, but matches the first author's name words
    order-blind and one letter apart against every author of the other copy,
    since a CV's own spelling, name order or co-first order is not a second
    paper (RXYBVF); across lists a lost paper costs more than
    a duplicate, so the stricter first-word reading stays (#446 review). A
    shared whole 5d citation already prints both."""
    if kind == 'citation':
        return False
    (_first_entry, first_pub), (_second_entry, second_pub) = first, second
    authors = _first_author(first_pub), _first_author(second_pub)
    return ((all(authors) and authors[0] != authors[1])
            or _part_numbers(first_pub.identity_title) != _part_numbers(second_pub.identity_title))


def _agreeing_kinds(first: tuple[dict, ResolvedPublication],
                    second: tuple[dict, ResolvedPublication],
                    kinds: frozenset[str]) -> set[str]:
    """The `kinds` of `dedup._citation_identity_keys` key two copies in two
    lists share with nothing apart: neither `dedup._citations_conflict` nor
    `_lists_disagree` refuses the kind.

    Empty when either copy is exempt, as in `dedup._drop_citation_copies`: a
    fanned-out record (#983), or an in-press listing stage 5 superseded,
    which stage 6 renders as a tracked deletion of the published copy it
    names (BMAMWE). Empty too when either names no title: a title-less line
    in another list is a note about the paper, not a second listing of it
    (web172: "Editorial in Radiology: Artificial Intelligence DOI: ..." under
    the paper's own DOI, which stage 4 also wrote onto the paper)."""
    if any(entry.get(FANNED_OUT_FROM) or entry.get('in_press_superseded') is True
           for entry, _pub in (first, second)):
        return set()
    if not (first[1].identity_title and second[1].identity_title):
        return set()
    first_keys, second_keys = ({key for key in _citation_identity_keys(*copy) if key[0] in kinds}
                               for copy in (first, second))
    return {kind for kind, _value in first_keys & second_keys
            if not (_citations_conflict(kind, first, second)
                    or _lists_disagree(kind, first, second))}


def _same_paper(first: dict, second: dict) -> dict | None:
    """The less full copy (`dedup._citation_fullness`) when two article
    records share a PMID, a DOI, a PMCID or a whole 5d citation with nothing
    apart (`_agreeing_kinds`): the bibliography-group rule of
    `dedup._drop_citation_copies`, asked across codes, with its exemptions:
    a pair only shape A makes keeps both copies when the dropped one alone
    prints a date (`dedup._identity_drop_loses_a_date`, GLC5JG 577/578).
    An equal pair drops `second`."""
    copies = (first, resolve_publication(first)), (second, resolve_publication(second))
    agreeing = _agreeing_kinds(*copies, _CROSS_LIST_KEY_KINDS)
    if not agreeing:
        return None
    dropped, kept = (copies if _citation_fullness(*copies[0]) < _citation_fullness(*copies[1])
                     else copies[::-1])
    if _identity_drop_loses_a_date(agreeing, dropped, kept):
        return None
    return dropped[0]


def _same_honor(first: dict, second: dict) -> dict | None:
    """The shorter-named copy when one award name is a run of the other's
    words, both name the same year, no rank word or part number differs, and
    neither granting body is the other with another school added
    (`dedup._other_school`)."""
    (short, dropped), (long, kept) = sorted(
        ((_ordered_words(_field(e, 'award_name')), e) for e in (first, second)),
        key=lambda pair: len(pair[0]))
    if len(short) < HONOR_MIN_NAME_WORDS or not _is_word_run(short, long):
        return None
    if not _same_date(_field(dropped, 'date'), _field(kept, 'date')):
        return None
    keys = ('award_name',)
    if (_rank_qualifiers(dropped.get('extracted_fields') or {}, keys)
            != _rank_qualifiers(kept.get('extracted_fields') or {}, keys)):
        return None
    if _part_numbers(_field(dropped, 'award_name')) != _part_numbers(_field(kept, 'award_name')):
        return None
    if not _compatible(_field(dropped, 'granting_body'), _field(kept, 'granting_body')):
        return None
    if _other_school(HONOR_CODE, dropped.get('extracted_fields') or {},
                     kept.get('extracted_fields') or {}):
        return None
    return dropped


def _distinctive_words(institution: str) -> set[str]:
    return {word for word in _norm_words(institution) if word not in _GENERIC_INSTITUTION_WORDS}


def _is_acronym(institution: str) -> bool:
    return bool(re.fullmatch(rf'[A-Z]{{2,{INSTITUTION_ACRONYM_MAX_CHARS}}}', institution))


def _affiliated(first: dict, second: dict) -> bool:
    """One institution, or a parent and its affiliate: the names share a word
    that is not generic ("Acme University", "Gadget Children's Hospital at
    Acme"), or one is a bare acronym the record does not expand."""
    names = (_field(first, 'institution'), _field(second, 'institution'))
    if not all(names):
        return False
    if any(_is_acronym(name) for name in names):
        return True
    return bool(_distinctive_words(names[0]) & _distinctive_words(names[1]))


def _same_span(first: dict, second: dict) -> bool:
    """Both records state a start and an end, and they name the same years."""
    return all(_same_date(_field(first, key), _field(second, key))
               for key in ('start_date', 'end_date'))


def _training_levels(entry: dict) -> set[str]:
    """The `_TRAINING_LEVELS` the entry's training type names, a plural as
    its singular (`_norm_words`: "Residents" names the resident level)."""
    return {_TRAINING_LEVELS[word] for word in _norm_words(_field(entry, 'training_type'))
            if word in _TRAINING_LEVELS}


def _levels_cover(kept: dict, dropped: dict) -> bool:
    """True when the kept copy's training type names every level the dropped
    copy's names, or names none (no evidence either way)."""
    kept_levels = _training_levels(kept)
    return not kept_levels or _training_levels(dropped) <= kept_levels


def _same_training(first: dict, second: dict) -> dict | None:
    """The copy with the shorter specialty when one specialty is a run of the
    other's words, the years are the same, the institutions affiliated and
    the other copy's type names every level this one's names. With equal
    specialties the less full copy goes, or the fuller one when only the
    less full one names every level: a row naming an internship and a
    residency holds a resident copy, and a resident row does not hold that
    row. Two records that each name a role in the programme and name
    different ones (`_compatible`) are two records, whatever else they share:
    stage 4 fans one residency line out into one record per role it lists
    (#666, RSRRUF 28: chief resident, a student chapter's founder, a resident
    representative), and C renders the role."""
    if not _compatible(_field(first, 'role'), _field(second, 'role')):
        return None
    (short, dropped), (long, kept) = sorted(
        ((_norm_words(_field(e, 'specialty')), e) for e in (first, second)),
        key=lambda pair: len(pair[0]))
    if len(short) < TRAINING_MIN_SPECIALTY_WORDS or not _is_word_run(short, long):
        return None
    if not (_same_span(first, second) and _affiliated(first, second)):
        return None
    if len(short) < len(long):
        return dropped if _levels_cover(kept, dropped) else None
    kept, dropped = _fuller_first(first, second)
    if _levels_cover(kept, dropped):
        return dropped
    return kept if _levels_cover(dropped, kept) else None


def _same_leadership(first: dict, second: dict) -> dict | None:
    """The fuller copy's twin when the role and the unit are the same, the
    years are the same and the institutions affiliated."""
    for key in ('leadership_role', 'unit_program'):
        words = _norm_words(_field(first, key))
        if not words or words != _norm_words(_field(second, key)):
            return None
    if not (_same_span(first, second) and _affiliated(first, second)):
        return None
    return _fuller_first(first, second)[1]


def _is_undated(entry: dict) -> bool:
    return not _field(entry, 'start_date') and _YEAR_RE.search(entry.get('text') or '') is None


def _is_open_ended(entry: dict) -> bool:
    end = _field(entry, 'end_date')
    return not end or end.lower() in _OPEN_END_WORDS


def _piece_inside(piece: str, institution: str, row: dict, name_key: str) -> bool:
    """`piece` (one title) is the dated `row`'s, its words in order in the
    row's name and institution and no rank word apart, and `institution` is
    empty or the row's, in order."""
    words = _norm_words(piece)
    row_name, row_institution = _field(row, name_key), _field(row, 'institution')
    return (bool(words) and _is_subsequence(words, _norm_words(f'{row_name} {row_institution}'))
            and _rank_qualifiers({'title': piece}, ('title',))
            == _rank_qualifiers({'title': row_name}, ('title',))
            and (not institution
                 or _is_subsequence(_norm_words(institution), _norm_words(row_institution))))


def _undated_inside(entry: dict, dated: list[tuple[dict, str]]) -> dict | None:
    """The first dated row that holds every title of an undated appointment
    row, or None. `dated` pairs each row with its name field. An undated row
    states a current title, so only a row still open (no end, or "present")
    holds it: a past "Associate Professor" row does not say the owner holds
    that rank now."""
    pieces = [p.strip() for p in _field(entry, 'title').split(_TITLE_PIECE_SEPARATOR) if p.strip()]
    if not pieces or not _is_undated(entry):
        return None
    institution = _field(entry, 'institution')
    rows = [(row, key) for row, key in dated if _is_open_ended(row)]
    holders = [next((row for row, key in rows if _piece_inside(piece, institution, row, key)), None)
               for piece in pieces]
    return None if any(holder is None for holder in holders) else holders[0]


def _decision(dropped: dict, kept: dict, code: str, kept_code: str, rule: str) -> dict:
    """A sidecar decision shaped like `deduplicate_entries`'s, naming the rule."""
    dropped_sig, kept_sig = _entry_signature_words(dropped), _entry_signature_words(kept)
    union = dropped_sig | kept_sig
    smaller = min(len(dropped_sig), len(kept_sig))
    shared = len(dropped_sig & kept_sig)
    return {
        "metric": f"{RECORD_RULE_METRIC_PREFIX}{rule}",
        "jaccard": round(shared / len(union), 2) if union else 0,
        "containment": round(shared / smaller, 2) if smaller else 0,
        "title_containment": 0.0,
        "dropped_text": (dropped.get('text') or '')[:500],
        "kept_text": (kept.get('text') or '')[:500],
        "dropped_fields": _decision_fields(dropped, code),
        "kept_fields": _decision_fields(kept, kept_code),
        "code": code,
        "kept_code": kept_code,
    }


def _pairwise_drops(members: list[tuple[str, dict]], same: Callable[[dict, dict], dict | None],
                    rule: str, cross_code_only: bool) -> list[tuple[str, dict, dict, str]]:
    """(code, dropped, kept, kept_code) for each pair `same` judges one
    record. An entry already dropped neither drops nor vouches again."""
    gone: set[int] = set()
    drops = []
    for i, (code_i, first) in enumerate(members):
        for code_j, second in members[i + 1:]:
            if id(first) in gone:
                break
            if id(second) in gone or (cross_code_only and code_i == code_j):
                continue
            dropped = same(first, second)
            if dropped is None:
                continue
            kept, kept_code = (second, code_j) if dropped is first else (first, code_i)
            gone.add(id(dropped))
            drops.append((code_i if dropped is first else code_j, dropped, kept, kept_code))
    return drops


def _undated_drops(entries_by_code: dict[str, list[dict]]) -> list[tuple[str, dict, dict, str]]:
    """An undated appointment row held by dated appointment or leadership
    rows: a CV banner listing current titles (QNZADH-07) repeats both."""
    dated = [(row, key, code) for code, key in _TITLE_HOLDERS
             for row in entries_by_code.get(code, []) if not _is_undated(row)]
    code_of = {id(row): code for row, _key, code in dated}
    drops = []
    for entry in entries_by_code.get(APPOINTMENT_CODE, []):
        holder = _undated_inside(entry, [(row, key) for row, key, _code in dated])
        if holder is not None:
            drops.append((APPOINTMENT_CODE, entry, holder, code_of[id(holder)]))
    return drops


class _Listing(NamedTuple):
    """One bibliography entry, the code it is grouped under, and its
    citation, resolved once."""
    code: str
    entry: dict
    pub: ResolvedPublication


def _twin_keep_order(listing: _Listing, by_identifier: bool) -> tuple:
    """Sort key; the first copy is kept. The owner ruling of 2026-10-30
    (#1435, #2005 Q7): one fact under two headings renders once, in the
    section the template expects for it, else the first in source order. A
    pair matched on an identifier keeps its article-list copy (S1/S2/S6),
    then the lower element index wins, then the fuller copy
    (`dedup._citation_fullness`)."""
    in_article_list = by_identifier and listing.code in PUBLISHED_ARTICLE_CODES
    fullness = _citation_fullness(listing.entry, listing.pub)
    return (not in_article_list, element_idx_sort_key(listing.entry.get('element_idx_start')),
            tuple(-int(value) for value in fullness))


def _twin_to_drop(first: _Listing, second: _Listing) -> _Listing | None:
    """The copy to drop when two listings under two codes are one paper;
    None otherwise. They pair on one whole 5d citation, or, when both codes
    are in `_IDENTIFIER_TWIN_CODES`, on a PMID, DOI or PMCID too, with
    nothing apart (`_agreeing_kinds`). Two article lists' copies are
    `_same_paper`'s to judge, so a pair it kept on the page is not paired
    here. Every drop here is #446's, so it is refused when the dropped copy
    alone prints a date (`dedup._drops_a_printed_date`, #446 review). An
    equal pair drops `second`."""
    codes = {first.code, second.code}
    if len(codes) == 1 or codes <= set(PUBLISHED_ARTICLE_CODES):
        return None
    kinds = _CROSS_LIST_KEY_KINDS if codes <= _IDENTIFIER_TWIN_CODES else _CITATION_KEY_KINDS
    agreeing = _agreeing_kinds((first.entry, first.pub), (second.entry, second.pub), kinds)
    if not agreeing:
        return None
    by_identifier = bool(agreeing - _CITATION_KEY_KINDS)
    kept = min((first, second), key=lambda listing: _twin_keep_order(listing, by_identifier))
    dropped = second if kept is first else first
    if _drops_a_printed_date(dropped.entry, kept.entry):
        return None
    return dropped


def _twin_drops(entries_by_code: dict[str, list[dict]],
                gone: set[int]) -> list[tuple[str, dict, dict, str]]:
    """(code, dropped, kept, kept_code) for each pair of `TWIN_CODES`
    listings `_twin_to_drop` judges one paper, in `_pairwise_drops`' order.
    An entry in `gone` (dropped by an earlier rule) is not listed, and one
    dropped here neither drops nor vouches again.

    Each citation is resolved once and only listings sharing an identity key
    are judged: the largest #1243 farm run holds 1.55 million cross-code
    pairs of S1-S9 entries, too many to resolve two citations for each."""
    listings = [_Listing(code, entry, resolve_publication(entry)) for code in TWIN_CODES
                for entry in entries_by_code.get(code, []) if id(entry) not in gone]
    holders: dict[tuple[str, str], list[int]] = {}
    for index, listing in enumerate(listings):
        for key in _citation_identity_keys(listing.entry, listing.pub):
            holders.setdefault(key, []).append(index)
    pairs = sorted({(i, j) for held in holders.values() for i in held for j in held if i < j})
    dropped_ids: set[int] = set()
    drops = []
    for i, j in pairs:
        first, second = listings[i], listings[j]
        if id(first.entry) in dropped_ids or id(second.entry) in dropped_ids:
            continue
        loser = _twin_to_drop(first, second)
        if loser is None:
            continue
        winner = second if loser is first else first
        dropped_ids.add(id(loser.entry))
        drops.append((loser.code, loser.entry, winner.entry, winner.code))
    return drops


_PAIR_RULES = (
    (GRANT_FAMILY_CODES, _same_grant, 'grant_family', True),
    ((HONOR_CODE,), _same_honor, 'honor_name', False),
    ((TRAINING_CODE,), _same_training, 'training_affiliate', False),
    ((LEADERSHIP_CODE,), _same_leadership, 'leadership_affiliate', False),
    (PUBLISHED_ARTICLE_CODES, _same_paper, 'paper_identifier', True),
)


def deduplicate_record_groups(entries_by_code: dict[str, list[dict]],
                              decisions: list[dict],
                              dropped_ids: set[int]) -> int:
    """Drop the record-level copies `deduplicate_entries` cannot pair, in
    place, appending one decision per drop and each dropped entry's `id()` to
    `dropped_ids`. Returns how many were dropped."""
    drops = []
    for codes, same, rule, cross_code_only in _PAIR_RULES:
        members = [(code, entry) for code in codes for entry in entries_by_code.get(code, [])]
        drops += [drop + (rule,) for drop in _pairwise_drops(members, same, rule, cross_code_only)]
    drops += [drop + ('undated_appointment',) for drop in _undated_drops(entries_by_code)]
    gone = {id(dropped) for _code, dropped, *_rest in drops}
    drops += [drop + (TWIN_RULE,) for drop in _twin_drops(entries_by_code, gone)]
    for code, dropped, kept, kept_code, rule in drops:
        entries_by_code[code] = [e for e in entries_by_code[code] if e is not dropped]
        dropped_ids.add(id(dropped))
        decisions.append(paired(_decision(dropped, kept, code, kept_code, rule), dropped, kept))
    return len(drops)
