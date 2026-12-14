#!/usr/bin/env python3
"""
Stage 5c: Teaching/Educational Contributions Formatter

Uses an LLM to reformat K-code entries (Educational Contributions) into a
polished, highly readable format with consistent styling across entries.

Applies to:
- K1: Didactic teaching
- K2: Clinical teaching
- K3: Administrative teaching
- K4: Continuing education / professional development
- K5: Other education/outreach activities

Input: Stage 5b enriched JSON (or earlier stage output)
Output: *_teaching_formatted.json with reformatted K entries

Author: Scholar Signals CV Pipeline
Date: 2025-12-02
"""

import json
import logging
import os
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from unified_pipeline.llm.retry import LLMOutageError
from unified_pipeline.llm_client import call_llm
from unified_pipeline.stage4.schemas import STAGE4_RECORDS_KEY

logger = logging.getLogger(__name__)

# Paths
OUTPUT_DIR = Path(__file__).parent / "outputs" / "stage_5c_teaching_formatted"

# Taxonomy codes for teaching/educational contributions
TEACHING_CODES = ['K1', 'K2', 'K3', 'K4', 'K5']

# Subsection labels in WCM template
K_SUBSECTION_LABELS = {
    'K1': 'Didactic teaching (lectures, seminars, tutorials)',
    'K2': 'Clinical teaching (bedside teaching, teaching rounds, precepting)',
    'K3': 'Administrative teaching (leadership role as director, course director)',
    'K4': 'Continuing education and professional education',
    'K5': 'Other education/outreach activities',
}

# The prompt's own example of one entry that lists several dated items, and
# the merged form it forbids (#1345, DPEHSZ 269-297: 49 dated lectures went
# out as one date list ahead of one title list). `postcheck_line` accepts the
# first and rejects the second (`date_not_beside_title`); the tests hold the
# prompt and the post-check to the same rule.
DATED_ITEMS_EXAMPLE = '- [EC-0124] **6/2012** - "Topic A"; **8/2012** - "Topic B" (School of Medicine; residents)'
MERGED_DATES_EXAMPLE = '- [EC-0124] **6/2012, 8/2012** - "Topic A"; "Topic B" (School of Medicine; residents)'

# The roles the model used to supply when an entry named none (#1345:
# 'Presenter' on DPEHSZ's talks, 'Attendee' on a workshop OIYKZE's owner
# gave). The prompt forbids each by name; they are the roles `_ROLE_EVIDENCE`
# below rejects in a line whose source does not state them.
DEFAULT_ROLES_FORBIDDEN = ('Presenter', 'Attendee', 'Participant')

# LLM prompt for reformatting educational contributions
EDUCATIONAL_CONTRIBUTIONS_PROMPT = '''You are a CV formatter. The input is raw, inconsistently formatted text that has ALREADY been mapped into subsections of a CV section called "Educational Contributions." Your job is to rewrite it into a polished, highly readable format.

NON-NEGOTIABLES
1) Output ONLY the formatted Markdown for this section. No commentary, no analysis.
2) Preserve meaning; DO NOT add facts or infer missing details.
3) Preserve EVERY entry ID EXACTLY as given (character-for-character). Never delete, reorder IDs, or generate new IDs.
4) These are NOT citations. Do not label anything as citations and do not add citation formatting.
5) Never write a role the entry does not state (see ROLE RULE).
6) Every date and year the input gives for an ID appears in that ID's line.

SECTION FRAME
- Use this exact top-level heading:
  # Educational Contributions
- Keep the provided subsection headings exactly as given in the input and in the same order.

PRIMARY GOAL
Maximize readability while maintaining strong consistency across entries.

CORE STRATEGY (important)
- Choose ONE "dominant" entry style per subsection to maximize consistency.
- Only fall back to an alternate style when an entry lacks the minimum fields to fit the dominant style.
- Within a subsection, keep punctuation, ordering of fields, and bold usage consistent.

ENTRY ID RULE (hard)
- Each entry must begin with its ID, formatted like:
  - `[ID] ` followed immediately by the entry content on the same line.
- The ID must be the first token on the bullet line.
- Example: `- [EC-0123] **2021-2022** - Faculty Advisor, SPRINGBOARD Program (Health Sciences)`

ONE ID, ONE RECORD (hard)
- Each ID's line describes only that ID's input. Never move a date, title or role from one ID's line to another's, and never put two IDs on one bullet.
- Consecutive IDs followed by one shared `Original:` line are separate records of one entry: give each its own bullet with its own date.
- An `Original:` line is the source text of the entry above it, given for context only. Never copy it into your output, not even as a sub-bullet.

DATED ITEMS (hard)
- When one entry lists several items with their own dates (talks, lectures, sessions), write each date immediately before its own title:
  ''' + DATED_ITEMS_EXAMPLE + '''
- Never gather the dates into one list ahead of the titles, as in:
  ''' + MERGED_DATES_EXAMPLE + '''
  The reader can no longer tell which date goes with which title.
- An item given more than once keeps every date, each beside its title.

ROLE RULE (hard)
- Write a role only when the entry's own text names one (e.g., Lecturer, Course Director, Moderator).
- Never supply a default role. Do not write ''' + ', '.join(DEFAULT_ROLES_FORBIDDEN) + ''' or any other role the entry does not state; an entry with no stated role gets no role.

FIELD EXTRACTION (use only what is present)
From each entry, extract any of the following if present:
- Dates (range or single)
- Activity/Course/Program/Event title
- Role, only when the entry states it (e.g., Lecturer, Mentor, Preceptor, Co-Director, Facilitator, Faculty Advisor)
- Audience (e.g., graduate students, 1st-year SOM, MD/PhD)
- Institution/Unit (e.g., EOH Graduate Program, GSPH, SOM)
- Quantities (hours, credits, number of sessions, number of students)
- Notes (e.g., article discussed, workshop topic)
If a field is missing, omit it. Never guess.

PUNCTUATION + TYPOGRAPHY RULES
- Prefer en dashes/em dashes for separation, in this hierarchy:
  1) Dates first, then em dash "-" to main content
  2) Use commas for compact lists inside a clause
  3) Use parentheses for secondary clarifiers (audience, institution, counts, notes)
- Bold:
  - Bold dates when present.
  - Bold true leadership roles only when they are the main point (e.g., **Co-Director**, **Director**).
- Quotes:
  - Use quotes ONLY for titles of articles/talks/session titles when explicitly present.
  - Do not introduce quotes if none exist.
- Line breaks:
  - Keep each entry to ONE line when possible.
  - If an entry is long (e.g., contains an article title + journal + year + multiple roles), use a second line with an indented sub-bullet for "Notes:" or "Article discussed:" rather than cramming.

SUB-BULLETS (allowed, but controlled)
Use sub-bullets only for:
- Very long "article discussed" details
- Multiple structured quantities (hours/credits/sessions/students)
- Lists of co-directors
When used:
- Keep the parent line readable and short.
- Use at most 2 sub-bullets per entry.

ALLOWED ENTRY TEMPLATES (choose per subsection)
Pick a dominant template PER subsection:

Template A (Dates available + teaching role)
- [ID] **[Dates]** - [Activity/Course/Program], [Role] ([Institution/Unit]; [Audience])

Template B (No dates, but role exists)
- [ID] [Activity/Course/Program] - [Role] ([Institution/Unit]; [Audience])

Template C (Administrative teaching with metrics)
- [ID] **[Dates]** - **[Leadership Role]**, [Course/Program]: [Title]
  - (Hours: [x]; Credits: [x]; Sessions: [x]; Learners: [x]; Audience: [x])
  - (Co-leads: [names])

Template D (Continuing education / professional development)
- [ID] **[Date]** - [Role, only if stated], [Event/Topic] ([Org/Location])

CONSISTENCY RULES (readability-first)
- Within each subsection:
  - Use the same ordering of parentheses content (Institution first, then Audience, then Notes).
  - Use the same separator style (prefer "-" between major parts).
  - Standardize role capitalization (Title Case).
  - Remove duplicated institution fragments while preserving the correct institution once.
  - Fix obvious typos (spelling/punctuation), but do not rewrite technical titles or proper nouns.

ORDERING
- Keep entries in the SAME order as provided unless the input explicitly provides dates for most entries in that subsection.
- If >=70% of entries in a subsection have dates, reorder that subsection reverse-chronologically by date.
- Otherwise, preserve original order.

INPUT FORMAT ASSUMPTIONS
The raw input will be provided with explicit subsection labels and each entry will include an entry ID token.
Do not invent subsection labels or entry IDs.

Now format the following raw content:

<<<RAW_CV
{raw_content}
RAW_CV>>>'''


# The id prefix this module gives every line it sends (`[EC-0001]`). The
# parser strips EVERY tag of this shape from a reply line, not only the
# leading one: the model sometimes repeats it (`[EC-0021] [EC-0021] ...`),
# and a tag left in the text renders on the page.
ENTRY_ID_PREFIX = 'EC'
_ENTRY_ID_TAG = re.compile(rf'\[{ENTRY_ID_PREFIX}-\d+\]\s*')

# Stage 4 keeps every record of a multi-record entry under STAGE4_RECORDS_KEY
# once the reply held this many (see stage4/schemas.py).
_MIN_STAGE4_RECORDS = 2


def entry_records(entry: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The records one entry stands for, each of which gets its own id.

    An entry stage 4 kept as 2+ records (`stage4_records`) is one record per
    item, in stage 4's order; any other entry is the one record its
    `extracted_fields` hold. One id per entry used to let a fused entry's
    second line take the NEXT entry's id, shifting every later id by one, and
    dropped every record but the last from the formatted text (E20).

    A multi-record entry stays ONE record when a record's line would be
    empty: its id would carry the entry's whole text, and the joined reply
    would render the entry twice. A record that repeats an earlier record
    exactly is dropped (the first is kept), so no id carries a copy of another
    id's line. Collapsing on any repeat kept the merged fields (the last
    record's venue) and lost every other record (KYRYIJ-04: 4 records, two
    alike, rendered as one with the first record's date). The entry still
    stays ONE record when two records share a line but differ in a field the
    line does not show (ORTXSJ 1219: 13 locations behind one line), or when
    only one distinct record is left: the model then has the whole text once.
    """
    fields = entry.get('extracted_fields') or {}
    records = fields.get(STAGE4_RECORDS_KEY)
    if not (isinstance(records, list) and len(records) >= _MIN_STAGE4_RECORDS
            and all(isinstance(r, Mapping) and r for r in records)):
        return [fields]
    lines = [record_line(record) for record in records]
    if not all(lines):
        return [fields]
    first_by_line: dict[str, Mapping[str, Any]] = {}
    for line, record in zip(lines, records, strict=True):
        if first_by_line.setdefault(line, record) != record:
            return [fields]
    if len(first_by_line) < _MIN_STAGE4_RECORDS:
        return [fields]
    return list(first_by_line.values())


def _first_text(fields: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    """The first of `keys` whose value in `fields` is a non-empty string."""
    for key in keys:
        value = fields.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ''


# What one record of a multi-record entry sends beyond a single-record line
# (the K1 fields): the K2-K5 schemas keep the title in program_name (K3) or
# activity_title (K4/K5), the role in teaching_role (K2) and a one-off date
# in `date` (K4/K5). Without them a K4 record's line was empty.
_RECORD_DATE_KEYS = ('date',)
_RECORD_TITLE_KEYS = ('program_name', 'activity_title')
_RECORD_ROLE_KEYS = ('teaching_role',)


def _date_text(fields: Mapping[str, Any], per_record: bool) -> str:
    """The record's date as its line sends it: `start-end` when either is
    set, else (for `per_record`, or a date put back by `restore_missing_date`)
    its one-off `date`."""
    start_date = fields.get('start_date', '')
    end_date = fields.get('end_date', '')
    if start_date or end_date:
        return f"{start_date or ''}-{end_date or ''}".strip('-')
    return _first_text(fields, _RECORD_DATE_KEYS) if per_record else ''


def _record_parts(fields: Mapping[str, Any], per_record: bool = False) -> list[str]:
    """The structured fields of one record, in the order the prompt sends them.

    `per_record` adds the K2-K5 date, title and role fields for one record of
    a multi-record entry, which carries no `Original:` line of its own. A
    single-record entry sends only the K1 fields, as it always has: its
    `Original:` line already holds the rest.
    """
    parts = []
    date_str = _date_text(fields, per_record)
    if date_str:
        parts.append(date_str)

    course_code = fields.get('course_code', '')
    course_title = fields.get('course_title', '')
    if course_code and course_title:
        parts.append(f"{course_code}: {course_title}")
    elif course_title:
        parts.append(course_title)
    elif course_code:
        parts.append(course_code)
    elif per_record and _first_text(fields, _RECORD_TITLE_KEYS):
        parts.append(_first_text(fields, _RECORD_TITLE_KEYS))

    if fields.get('role'):
        parts.append(fields['role'])
    elif per_record and _first_text(fields, _RECORD_ROLE_KEYS):
        parts.append(_first_text(fields, _RECORD_ROLE_KEYS))
    for key in ('institution', 'audience'):
        if fields.get(key):
            parts.append(fields[key])
    return parts


def record_line(record: Mapping[str, Any]) -> str:
    """The line one record of a multi-record entry sends to the model."""
    return ' | '.join(_record_parts(record, per_record=True))


def build_raw_content(entries_by_k_code: dict[str, list[dict]]) -> tuple[str, dict[str, dict]]:
    """
    Build raw content string for LLM prompt and a mapping of entry IDs to entries.

    Every record of an entry (`entry_records`) gets its own id; the ids of one
    entry are consecutive and all map to that entry. The entry's original text
    follows its last record's line when it differs from what the fields say.

    Returns:
        Tuple of (raw_content_string, id_to_entry_mapping)
    """
    lines = []
    id_to_entry = {}
    entry_counter = 0

    for k_code in TEACHING_CODES:
        entries = entries_by_k_code.get(k_code, [])
        if not entries:
            continue

        # Add subsection header
        subsection_label = K_SUBSECTION_LABELS.get(k_code, k_code)
        lines.append(f"\n## {subsection_label}\n")

        for entry in entries:
            raw_text = entry.get('text', '')
            records = entry_records(entry)
            if len(records) == 1:
                record_texts = [' | '.join(_record_parts(records[0]))]
            else:
                record_texts = [record_line(record) for record in records]
            for i, record_text in enumerate(record_texts):
                entry_counter += 1
                entry_id = f"{ENTRY_ID_PREFIX}-{entry_counter:04d}"
                id_to_entry[entry_id] = entry
                # Fall back to raw text if no structured fields
                entry_text = record_text or raw_text
                # Include original text as context if different, once per entry
                is_last = i == len(record_texts) - 1
                if is_last and record_text and raw_text and raw_text.strip() != record_text.strip():
                    entry_text = f"{entry_text}\n  Original: {raw_text}"
                lines.append(f"[{entry_id}] {entry_text}")

    return '\n'.join(lines), id_to_entry


def parse_llm_output(llm_output: str, id_to_entry: dict[str, dict]) -> dict[str, str]:
    """
    Parse LLM formatted output and extract formatted text per entry ID.

    Every `[EC-NNNN]` tag left in a line's content (a repeated id) is removed.

    Returns:
        Dict mapping entry_id -> formatted_text
    """
    id_to_formatted = {}

    # Find all entries with their IDs
    # Pattern: - [EC-XXXX] formatted content (possibly multi-line with sub-bullets)
    pattern = r'-\s*\[([A-Z]+-\d+)\]\s*(.+?)(?=\n-\s*\[|\n##|\n#|\Z)'

    matches = re.findall(pattern, llm_output, re.DOTALL)

    for entry_id, content in matches:
        # Handle sub-bullets (preserve them as part of the content)
        id_to_formatted[entry_id] = _ENTRY_ID_TAG.sub('', content).strip()

    return id_to_formatted


# ---------------------------------------------------------------------------
# Post-check (E20): a formatted line that misstates its record is not used.
# The entry is then written from its stage-4 fields (`fields_text`) or, when
# they do not carry its text, renders as it would without stage 5c (stage 6's
# raw-line or field rendering), which is the stage-4 content unrewritten.
# ---------------------------------------------------------------------------

# The fields a record's dates are kept in, across the K schemas.
_DATE_FIELDS = ('start_date', 'end_date', 'date', 'date_start', 'date_end')
# Stage 4's per-activity list on a K4/K5 entry (one dict per dated talk).
_ACTIVITIES_KEY = 'activities'
_ACTIVITY_TITLE = 'activity_title'
_ACTIVITY_DATE = 'date'

_YEAR = re.compile(r'(?<!\d)(?:19|20)\d{2}(?!\d)')
_MONTHS = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
# One date as written in a line: `8/2008`, `Aug 2008` / `August, 2008`,
# `2008-08`, or a bare year. Longest forms first, so `8/2008` is one token.
_DATE_TOKEN = re.compile(
    r'(?<!\d)(?P<num_month>1[0-2]|0?[1-9])/(?P<y1>(?:19|20)\d{2})(?!\d)'
    r'|\b(?P<name_month>' + '|'.join(_MONTHS) + r')[a-z]*\.?,?\s+(?P<y2>(?:19|20)\d{2})(?!\d)'
    r'|(?<!\d)(?P<y3>(?:19|20)\d{2})-(?P<iso_month>0[1-9]|1[0-2])(?!\d)'
    r'|(?<!\d)(?P<y4>(?:19|20)\d{2})(?!\d)',
    re.IGNORECASE)

# The roles the prompt's templates hand the model for a talk or a course
# (Template D's "Role: Attendee/Participant", and the speaker it presumes),
# each mapped to what the record's own text or fields must hold for the role
# to be the record's. Each says WHO did the activity, so a wrong one turns a
# talk given into one attended, or the reverse: 'Presenter' on DPEHSZ's
# untitled-role talks and 'Attendee' on a workshop OIYKZE's owner gave.
# `present` alone is not evidence: it is the open end of a date range.
_ROLE_EVIDENCE = {
    'attendee': r'\battend',
    'participant': r'\bparticip',
    'presenter': r'(?:\b|co-?)present(?:er|ed|ing|ation)',
}
_ROLE_WORD = re.compile(r'\b(' + '|'.join(_ROLE_EVIDENCE) + r')s?\b', re.IGNORECASE)
# A sub-bullet echoing the `Original:` context line build_raw_content sends.
_ORIGINAL_ECHO = re.compile(r'(?im)^\s*(?:[-*]\s*)?original\s*:')
_MARKDOWN = re.compile(r'[*_`]')
_QUOTES = str.maketrans({'\u201c': '"', '\u201d': '"', '\u2018': "'", '\u2019': "'"})


def _normalized(text: str) -> str:
    """Lower case, straight quotes, no markdown, single spaces."""
    return ' '.join(_MARKDOWN.sub('', str(text).translate(_QUOTES)).lower().split())


def _strings(value: object) -> list[str]:
    """Every string inside a field value (lists and dicts walked)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _record_dates(record: Mapping[str, Any]) -> list[str]:
    """The record's date values, its activities' dates included."""
    dates = [str(record[k]) for k in _DATE_FIELDS if record.get(k)]
    activities = record.get(_ACTIVITIES_KEY)
    if isinstance(activities, list):
        dates += [str(a[_ACTIVITY_DATE]) for a in activities
                  if isinstance(a, Mapping) and a.get(_ACTIVITY_DATE)]
    return dates


_YEAR_RANGE = re.compile(r'(?<!\d)((?:19|20)\d{2})\s*[-\u2013\u2014]\s*((?:19|20)\d{2})(?!\d)')


def _years_shown(text: str) -> set[str]:
    """Every year `text` names, with the years inside a `1986-1989` range:
    a range stands for the years it spans."""
    years = set(_YEAR.findall(text))
    for start, end in _YEAR_RANGE.findall(text):
        years.update(str(y) for y in range(int(start), int(end) + 1))
    return years


def _date_key(match: re.Match[str]) -> tuple[str, int | None]:
    """(year, month or None) of one `_DATE_TOKEN` match."""
    year = match['y1'] or match['y2'] or match['y3'] or match['y4']
    if match['num_month']:
        return year, int(match['num_month'])
    if match['name_month']:
        return year, _MONTHS.index(match['name_month'][:3].lower()) + 1
    if match['iso_month']:
        return year, int(match['iso_month'])
    return year, None


def _activities(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The record's dated, titled activities: its `activities` list, or the
    record itself when it carries one title and one date."""
    items = record.get(_ACTIVITIES_KEY)
    if not isinstance(items, list):
        items = [record]
    return [a for a in items if isinstance(a, Mapping)
            and isinstance(a.get(_ACTIVITY_TITLE), str) and a.get(_ACTIVITY_TITLE).strip()
            and a.get(_ACTIVITY_DATE)]


def _date_beside_title(line: str, activity: Mapping[str, Any]) -> bool:
    """False when the line holds the activity's title and a date of its own
    but another date sits between them (`8/2008, 9/2008 - "A"; "B"`). A
    title the model reworded is not found and not judged."""
    title = _normalized(activity[_ACTIVITY_TITLE])
    start = line.find(title)
    if start < 0:
        return True
    end = start + len(title)
    wanted = [_date_key(m) for m in _DATE_TOKEN.finditer(str(activity[_ACTIVITY_DATE]))]
    tokens = [(m.start(), m.end(), _date_key(m)) for m in _DATE_TOKEN.finditer(line)]

    def matches(key: tuple[str, int | None]) -> bool:
        return any(key[0] == w[0] and (key[1] is None or w[1] is None or key[1] == w[1])
                   for w in wanted)

    for t_start, t_end, key in tokens:
        if not matches(key):
            continue
        lo, hi = (t_end, start) if t_end <= start else (end, t_start)
        if not any(lo <= o_start and o_end <= hi and not matches(o_key)
                   for o_start, o_end, o_key in tokens):
            return True
    return not any(matches(key) for _, _, key in tokens)


def postcheck_line(line: str, record: Mapping[str, Any], entry_text: str) -> str | None:
    """Why stage 5c's `line` for `record` must not be used, or None.

    Deterministic; `entry_text` is the entry's source text. Rejects a line
    that echoes the `Original:` context line, drops a year the record's date
    fields hold (XWNZWW-06), holds a year neither the record nor the source
    text holds (a line shifted onto the wrong id, EQGGRB-06), separates an
    activity's date from its title (DPEHSZ-02), or names a role the record
    and its source text do not (DPEHSZ-02, OIYKZE-03).
    """
    if _ORIGINAL_ECHO.search(line):
        return 'original_echo'
    text = _normalized(line)
    source_text = _normalized(entry_text or '')
    shown = _years_shown(text)
    for year in sorted({y for d in _record_dates(record) for y in _YEAR.findall(d)}):
        # A year stage 4 read that the source does not hold (a misparsed
        # `1900`, a two-digit `79`) is not one the line can be held to.
        if year in source_text and year not in shown:
            return f'year_missing:{year}'
    source = _normalized(' '.join([entry_text or '', *_strings(record)]))
    for year in _YEAR.findall(text):
        if year not in source:
            return f'year_not_in_source:{year}'
    for activity in _activities(record):
        if not _date_beside_title(text, activity):
            return 'date_not_beside_title'
    for match in _ROLE_WORD.finditer(text):
        if not re.search(_ROLE_EVIDENCE[match[1].lower()], source):
            return f'role_invented:{match[1].lower()}'
    return None


# ---------------------------------------------------------------------------
# Date restore (#1345): a line the model wrote with no year at all, for a
# record that holds a date, gets that date put back in front instead of being
# rejected. Rejected, the entry rendered as its raw source line, list number
# included (XELRLZ K4 674/676/678, OIYKZE 274, RCBKFG GKAQHB K5 166, OIEPQD
# XAYKXA's six K lines): every other word of the line was right.
# ---------------------------------------------------------------------------

_YEAR_MISSING = 'year_missing'
# How the restored date leads the line: the prompt's Template A/D shape.
_RESTORED_DATE_LINE = '**{date}** - {line}'
# A line is restored only when at least this share of its words (of at least
# `_OVERLAP_WORD_MIN_CHARS` letters) are in the entry's text or fields. A line
# the model put on the wrong id (EQGGRB-06) shares few, and a date put in
# front of it would hide the shift that its missing year exposed.
_RESTORE_MIN_WORDS_IN_SOURCE = 0.5
_OVERLAP_WORD_MIN_CHARS = 4
_OVERLAP_WORD = re.compile(rf'[^\W\d_]{{{_OVERLAP_WORD_MIN_CHARS},}}')


def _words_in_source(line: str, record: Mapping[str, Any], entry_text: str) -> float:
    """The share of the line's words found in the entry's text and fields
    (1.0 for a line with no such word)."""
    words = set(_OVERLAP_WORD.findall(_normalized(line)))
    if not words:
        return 1.0
    source = _normalized(' '.join([entry_text, *_strings(record)]))
    return sum(1 for word in words if word in source) / len(words)


def restore_missing_date(line: str, record: Mapping[str, Any], entry_text: str) -> str | None:
    """`line` with the record's date in front, when that is all that kept
    `postcheck_line` from accepting it; else None.

    Only a line that shows no year at all is restored: one that shows some
    years but not every one has misstated its dates, not left them out. The
    restored line must then pass the whole post-check.
    """
    date = _date_text(record, per_record=True)
    if not date or _years_shown(_normalized(line)):
        return None
    if _words_in_source(line, record, entry_text) < _RESTORE_MIN_WORDS_IN_SOURCE:
        return None
    restored = _RESTORED_DATE_LINE.format(date=date, line=line)
    return restored if postcheck_line(restored, record, entry_text) is None else None


# ---------------------------------------------------------------------------
# Fields line (#1345): an entry whose line the post-check rejected, and that
# no date restore saves, is written from its stage-4 fields instead of falling
# back to its raw source line (UXBHHF K4 89/196/197: an invented 'Attendee' or
# 'Participant'; DPEHSZ-style dates gathered away from their titles). The
# line takes the prompt's Template D shape, so it reads like the entries the
# model formatted around it.
# ---------------------------------------------------------------------------

# A record's title: K1's course, K3's program, K4/K5's activity. K2 has no
# title field, so a K2 record is never written from its fields.
_FIELDS_TITLE_KEYS = ('course_title', 'program_name', 'activity_title')
_FIELDS_CODE_KEY = 'course_code'
_FIELDS_ROLE_KEY = 'role'
# What goes in the parentheses, in the prompt's order: institution, then
# audience, then place.
_FIELDS_PLACE_KEYS = ('institution', 'audience', 'target_audience', 'location')
# How the open end of a range is written; the source's own word varies.
_OPEN_END_WORDS = frozenset({'present', 'current', 'ongoing'})
_OPEN_END = 'Present'
_FIELDS_LINE = '{head} ({places})'
_FIELDS_PLACE_SEPARATOR = '; '
_FIELDS_HEAD_SEPARATOR = ', '
# The source's dates, which the fields line writes as stage 4 read them
# ("May 20, 2015" as "2015-05-20", "2009-current" as "2009-Present"): the
# post-check and the year check hold the line to them, so the word check
# below leaves them out of both texts.
_MONTH_WORD = (r'(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?'
               r'|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?')
_DAY = r'\d{1,2}(?:st|nd|rd|th)?\b'
_DATE_SPAN = re.compile(
    rf'\b{_MONTH_WORD}(?:\s*{_DAY}(?:\s*[-–]\s*{_DAY})?)?'
    rf'|\b{_DAY}\s+{_MONTH_WORD}'
    r'|(?<!\d)\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}(?!\d)'
    r'|(?<!\d)\d{1,2}/(?:19|20)?\d{2}(?!\d)'
    r'|(?<!\d)(?:19|20)\d{2}(?:-\d{1,2}(?!\d)){0,2}(?!\d)'
    r'|\b(?:' + '|'.join(sorted(_OPEN_END_WORDS)) + r')\b')
# A source line's list marker ("14.", "e.", "(3)", a bullet) numbers the CV's
# list, it is not a word of the entry.
_LIST_MARKER = re.compile(r'^\s*(?:\(?(?:\d{1,3}|[a-z]|[ivx]{1,4})[.)]|[•·*–—-])\s+')
# A word: letters and digits. The fields line's punctuation (' - ', ', ',
# ': ', '; ', the parentheses) is its template, not a word.
_WORD_TOKEN = re.compile(r'[^\W_]+')
FIELDS_SOURCE = 'stage_4_fields'


def _fields_date(record: Mapping[str, Any]) -> str | None:
    """The record's date as its fields line writes it: `start-end` with an
    open end written `Present`, else its one-off `date`. None for a start
    with no end: stage 4 keeps both "2009-" (open) and "2009" (one year) that
    way, and writing "2009" would close an open range."""
    start = str(record.get('start_date') or '').strip()
    end = str(record.get('end_date') or '').strip()
    if end.lower() in _OPEN_END_WORDS:
        end = _OPEN_END
    if start and not end:
        return None
    if end:
        return '-'.join(part for part in (start, end) if part)
    return _first_text(record, _RECORD_DATE_KEYS).strip()


def _fields_title(record: Mapping[str, Any]) -> str:
    """`code: title` for a K1 course, else the record's first title field."""
    title = _first_text(record, _FIELDS_TITLE_KEYS).strip()
    code = _first_text(record, (_FIELDS_CODE_KEY,)).strip()
    if title and code and str(record.get('course_title') or '').strip() == title:
        return f'{code}: {title}'
    return title


def fields_line(record: Mapping[str, Any], entry_text: str) -> str | None:
    """One record's line written from its stage-4 fields, or None when it
    has no title, a date it cannot write (no year, or a start with no end),
    or a place with its own parentheses, which would nest inside the line's
    (DPEHSZ 292, EQGGRB 320). The role is written only when the entry's own
    text holds it, the prompt's role rule: stage 4 sometimes supplies one too
    (BMYYOX's 'Lecturer', KHXOUF's 'Presenter'). A place the title already
    names ('LPCHS' in 'LPCHS ... Journal Club') is not repeated."""
    title = _fields_title(record)
    if not title:
        return None
    role = _first_text(record, (_FIELDS_ROLE_KEY,)).strip()
    if role and _normalized(role) not in _normalized(entry_text):
        role = ''
    head = _FIELDS_HEAD_SEPARATOR.join(part for part in (role, title) if part)
    places = [place for place in dict.fromkeys(_first_text(record, (key,)).strip()
                                               for key in _FIELDS_PLACE_KEYS)
              if place and _normalized(place) not in _normalized(head)]
    if any(bracket in place for place in places for bracket in '()'):
        return None
    if places:
        head = _FIELDS_LINE.format(head=head, places=_FIELDS_PLACE_SEPARATOR.join(places))
    date = _fields_date(record)
    if date is None:
        return None
    if not date:
        return head
    if not _YEAR.search(date):
        return None  # "11-18" from a source "11/18": no year to write it by
    return _RESTORED_DATE_LINE.format(date=date, line=head)


def _content_words(text: str) -> Counter[str]:
    """`text`'s words with how often each occurs, dates and list markers
    aside, matched whole."""
    lines = (_LIST_MARKER.sub('', _normalized(line)) for line in str(text).splitlines())
    return Counter(_WORD_TOKEN.findall(_DATE_SPAN.sub(' ', ' '.join(lines))))


def _dates_differ(text: str, entry_text: str) -> bool:
    """Whether `text` shows other years than the source text (a range
    standing for the years it spans: "1993-1997" for "1993, 1994, ... 1997"),
    or no date where the source has one. A year only the source shows is a
    date lost (BZZNRL 289 "autopsy, 2011, 2013" with no date field), one only
    `text` shows is stage 4's misreading ("2013-5" as 2015, "11/19" as 2019)."""
    if _years_shown(_normalized(text)) != _years_shown(_normalized(entry_text)):
        return True
    return bool(_DATE_SPAN.search(_normalized(entry_text))) and not _DATE_SPAN.search(
        _normalized(text))


def _word_mismatch(text: str, entry_text: str) -> tuple[list[str], list[str]]:
    """(the entry text's words `text` lacks, `text`'s words the entry text
    lacks), each sorted. Whole words of any length: 'stem' is not in
    'system', and 'Not a keynote' is not 'keynote' (GKAQHB 166). A source
    word counts as often as it occurs, so the 'and' of KHXOUF 1089's
    "November 1987 and January 1988" is not found in a later 'Conference and
    Clerkship'; a word `text` repeats is not added (a multi-record entry's
    shared role is written on each record's line)."""
    shown, source = _content_words(text), _content_words(entry_text)
    return sorted((source - shown).elements()), sorted(shown.keys() - source.keys())


def fields_text(entry: Mapping[str, Any]) -> str | None:
    """The entry written from its stage-4 fields, one line per record
    (`fields_line`), or None.

    None unless every record has a line that passes `postcheck_line`, the
    lines show the source text's dates (`_dates_differ`), and, dates aside,
    they hold exactly the source text's words (`_word_mismatch`). A word only the source holds (a
    description stage 4 left out, a label it misread) would be lost, and a
    word only a field holds (GKAQHB 166's audience '3rd-5th grade students'
    for a source 'STEM day for 3rd-5th grade') would be invented; either way
    the raw line, which keeps the source's words, is rendered instead.
    """
    entry_text = entry.get('text', '') or ''
    lines = []
    for record in entry_records(entry):
        line = fields_line(record, entry_text)
        if line is None or postcheck_line(line, record, entry_text) is not None:
            return None
        lines.append(line)
    text = '\n'.join(lines)
    if _dates_differ(text, entry_text) or any(_word_mismatch(text, entry_text)):
        return None
    return text


# `accepted_formatted_text`'s reason prefix for an id the reply did not hold:
# not a rejection, the entry was simply not formatted (as before E20).
_MISSING = 'missing:'


def _ids_by_entry(id_to_entry: Mapping[str, dict]) -> list[tuple[dict, list[str]]]:
    """`(entry, its ids in order)` per entry, in id order. An entry's ids
    are consecutive (`build_raw_content`), so a change of entry starts a group."""
    groups: list[tuple[dict, list[str]]] = []
    for entry_id, entry in id_to_entry.items():
        if groups and groups[-1][0] is entry:
            groups[-1][1].append(entry_id)
        else:
            groups.append((entry, [entry_id]))
    return groups


@dataclass(frozen=True)
class Acceptance:
    """What `accepted_formatted_text` decided for one entry.

    `text` is the formatted text to store, or None with `reason` saying why
    not. `restored_ids` are the ids whose line had its record's date put back
    (`restore_missing_date`); run_stage_5c records them in its artifact.
    """
    text: str | None
    reason: str | None = None
    restored_ids: tuple[str, ...] = ()


# `accepted_formatted_text`'s reason for a line the reply gave two or more ids
# of one entry that does not show each of those ids' records on its own.
_LINE_REPEATED = 'line_repeated'
# A title's 'and' comes back as '&', and the reverse: both are the word 'and'.
_AMPERSAND_AS_WORD = str.maketrans({'&': ' and '})


def _phrase(text: str) -> tuple[str, ...]:
    """`text` as its words in order (`_normalized`, '&' read as 'and')."""
    return tuple(_WORD_TOKEN.findall(_normalized(text).translate(_AMPERSAND_AS_WORD)))


def _is_date_value(key: str, text: str) -> bool:
    """Whether the normalized `text` of field `key` is a date or an open end."""
    return key in _DATE_FIELDS and (text in _OPEN_END_WORDS or bool(_DATE_TOKEN.search(text)))


def _date_shown(line: str, text: str, source_text: str) -> bool:
    """Whether the normalized `line` shows the date `text`, however it writes
    it: each year, with its month when `text` gives one. A year the source
    text does not hold is not one the line can be held to, as in
    `postcheck_line`. An open end has no year: `_shows_each_record` looks
    for its word."""
    shown = [_date_key(m) for m in _DATE_TOKEN.finditer(line)]
    return all(any(year == y and month in (None, m) for y, m in shown)
               for year, month in map(_date_key, _DATE_TOKEN.finditer(text))
               if year in source_text)


def _take_words(words: list[str], phrase: tuple[str, ...], taken: set[int]) -> bool:
    """Mark the first place `phrase` stands in `words`, word after word, with
    no word already in `taken`; False when there is none."""
    size = len(phrase)
    for start in range(len(words) - size + 1):
        place = range(start, start + size)
        if tuple(words[start:start + size]) == phrase and taken.isdisjoint(place):
            taken.update(place)
            return True
    return False


# The fewest words a value has after those it shares with its sibling values
# that show it wherever they stand in the line. One word ('1', 'a') is too
# easily a word of something else the line says ('1 hour', 'a seminar').
_OWN_PART_MIN_WORDS = 2


def _own_parts(phrases: list[tuple[str, ...]]) -> tuple[list[tuple[str, ...]], tuple[str, ...]]:
    """(each phrase as the words that show it, the leading words all of
    `phrases` share), for the 2+ values of one field.

    'Tide Tables MAR 310 - Spring Tides (1 hour)' and '... - Chart Reading (3
    hours)' differ by their topics; a line for both writes the course they
    share once, so each is shown by the words after the shared ones ('chart
    reading 3 hours', GCGRHZ 587). A phrase with fewer than
    `_OWN_PART_MIN_WORDS` of its own is shown only whole: the '1' that tells
    'Anatomy Lab 1' from 'Anatomy Lab 2' is not the '1' of '1 hour'.
    """
    lead = 0
    while all(len(p) > lead and p[lead] == phrases[0][lead] for p in phrases):
        lead += 1
    return ([phrase[lead:] if len(phrase) - lead >= _OWN_PART_MIN_WORDS else phrase
             for phrase in phrases], phrases[0][:lead])


def _shows_each_record(line: str, records: list[Mapping[str, Any]], entry_text: str) -> bool:
    """Whether one line the reply gave all of `records` shows each of them.

    The line must show every value by which the records differ: a date by
    `_date_shown`, any other value (`_own_parts`) as its own run of
    consecutive words, which no other field value of these records has
    taken. The words of 'Hall repair' scattered over a venue and another
    topic do not show it, and 'Knots Review' shows 'Knots review' but not
    also a second record 'Knots': the longest values take their words first,
    the values the records share (their venue) included. An open end
    ('current') is shown by any open-end word ('Present') no value has taken.

    Only field values are held. Words of the line that no field holds (a
    series name stage 4 kept in no record, VXTRLC 87) are free, so a value
    that also stands among them is taken as shown there.
    """
    text = _normalized(line)
    source_text = _normalized(entry_text)
    differing: set[tuple[str, ...]] = set()
    shared: set[tuple[str, ...]] = set()
    open_end = False
    for key in sorted({key for record in records for key in record}):
        values = sorted({_normalized(s) for record in records for s in _strings(record.get(key))})
        dates = [value for value in values if _is_date_value(key, value)]
        phrases = sorted({_phrase(value) for value in values if value not in dates})
        if len({repr(record.get(key)) for record in records}) == 1:
            shared.update(phrases)
            continue
        if not all(_date_shown(text, date, source_text) for date in dates):
            return False
        open_end = open_end or not _OPEN_END_WORDS.isdisjoint(dates)
        own, common = _own_parts(phrases) if len(phrases) > 1 else (phrases, ())
        differing.update(own)
        shared.add(common)
    words = list(_phrase(text))
    taken: set[int] = set()
    for phrase in sorted(differing | shared, key=lambda p: (-len(p), p)):
        if not _take_words(words, phrase, taken) and phrase in differing:
            return False
    return not open_end or any(word in _OPEN_END_WORDS and place not in taken
                               for place, word in enumerate(words))


def _repeated_line_fault(lines: list[str], records: list[Mapping[str, Any]],
                         entry_text: str) -> int | None:
    """The place in `lines` (one per record) of the first line the reply
    repeated without showing each of its records, or None.

    `entry_records` gives each id a distinct record, so two ids with the same
    line are one line the model wrote for several records: the whole entry
    under each of its ids (VXTRLC 87, 89: a lecture series and its five
    topics, one line, five times on the page). The line is written once when
    it shows each record (`_shows_each_record`). When it does not, writing it
    once drops a record and writing it per id repeats the others, so the
    entry is rejected like any other misstated line.
    """
    records_by_line: dict[str, list[Mapping[str, Any]]] = {}
    for line, record in zip(lines, records, strict=True):
        records_by_line.setdefault(line, []).append(record)
    for line, shared in records_by_line.items():
        if len(shared) > 1 and not _shows_each_record(line, shared, entry_text):
            return lines.index(line)
    return None


# `accepted_formatted_text`'s reason for a line the reply gave one id that
# also shows another record of the entry, which has a line of its own.
_LINE_FUSED = 'line_fused'


def _own_values(record: Mapping[str, Any], other: Mapping[str, Any]) -> list[tuple[str, ...]]:
    """The values of `record` (`_phrase`), dates aside, that no value of
    `other` in the same field begins with: what a line for `other` has no
    reason to show. 'Knot Tying' is not such a value beside 'Knot Tying
    Review Session', whose line shows both by showing its own; a role is,
    beside a record that has none, whatever their titles share."""
    own = []
    for key in record:
        theirs = [_phrase(value) for value in _strings(other.get(key))]
        for value in _strings(record[key]):
            phrase = _phrase(value)
            if (phrase and not _is_date_value(key, _normalized(value))
                    and not any(their[:len(phrase)] == phrase for their in theirs)):
                own.append(phrase)
    return own


def _take_each(words: list[str], phrases: Iterable[tuple[str, ...]], taken: set[int]) -> bool:
    """Mark each of `phrases` in `words` (`_take_words`), the longest first;
    whether every one was there."""
    return all([_take_words(words, phrase, taken)
                for phrase in sorted(phrases, key=lambda p: (-len(p), p))])


def _shows_other_record(line: str, record: Mapping[str, Any], other_line: str,
                        other: Mapping[str, Any]) -> bool:
    """Whether `line`, the reply's line for `record`, also shows `other`,
    whose line is `other_line`: each value `other` holds of its own
    (`_own_values`), in words that are neither `record`'s values nor what
    `other_line` says besides the two records' values.

    The rest of the other line is what the two lines share, however the model
    worded it: a venue, a series name no field holds. A 'Tides' there ('Tides
    and Currents Series') is on both lines and shows no record; it is set
    aside once per time the other line writes it. A record with no value of
    its own is shown by any line for a record with more: 'Knots, Lecturer'
    beside a record that is only 'Knots', '2019-2021' beside '2020'.
    """
    own = _own_values(other, record)
    values = [_phrase(value) for value in _strings(record)]
    words = list(_phrase(line))
    taken: set[int] = set()
    _take_each(words, values, taken)
    context = list(_phrase(other_line))
    told: set[int] = set()
    _take_each(context, [*map(_phrase, _strings(other)), *values], told)
    for place, word in enumerate(context):
        if place not in told:
            _take_words(words, (word,), taken)
    return bool(own) and _take_each(words, own, taken)


def _fused_line_fault(lines: list[str], records: list[Mapping[str, Any]]) -> int | None:
    """The place in `lines` (one per record) of the first line that also
    shows another record which has its own, different line, or None.

    ONE ID, ONE RECORD: the reply may give the first id of a lecture series
    all five topics on one line and each other id its own topic (HHXCUI 87,
    89), so every line is distinct and four topics are on the page twice
    (`_shows_other_record`). One id's line is not replaced alone (the
    entry's words are checked as a whole, `fields_text`), so the entry is
    rejected like any other misstated line.
    """
    for place, (line, record) in enumerate(zip(lines, records, strict=True)):
        for other_line, other in zip(lines, records, strict=True):
            if other_line != line and _shows_other_record(line, record, other_line, other):
                return place
    return None


def accepted_formatted_text(entry: Mapping[str, Any], entry_ids: list[str],
                            id_to_formatted: Mapping[str, str]) -> Acceptance:
    """The formatted text of an entry whose every record's line came back and
    passes `postcheck_line` (a line that only left out its date gets it back,
    `restore_missing_date`), else no text and the reason.

    The lines of a multi-record entry are joined one per line, in record
    order, a line the reply gave several ids once. One missing or rejected
    line rejects the entry, as does a repeated line that does not show each
    of its records (`_repeated_line_fault`) and a line that also shows
    another id's record (`_fused_line_fault`): the entry is then written from
    its stage-4 fields or renders unformatted, rather than some records
    formatted and the rest lost.
    """
    entry_text = entry.get('text', '') or ''
    records = entry_records(entry)
    lines = []
    restored_ids = []
    for entry_id, record in zip(entry_ids, records):
        line = id_to_formatted.get(entry_id)
        if not line:
            return Acceptance(None, f'{_MISSING}{entry_id}')
        reason = postcheck_line(line, record, entry_text)
        if reason and reason.startswith(_YEAR_MISSING):
            restored = restore_missing_date(line, record, entry_text)
            if restored is not None:
                line, reason = restored, None
                restored_ids.append(entry_id)
        if reason:
            return Acceptance(None, f'{entry_id}:{reason}')
        lines.append(line)
    fault = _repeated_line_fault(lines, records[:len(lines)], entry_text)
    if fault is not None:
        return Acceptance(None, f'{entry_ids[fault]}:{_LINE_REPEATED}')
    fault = _fused_line_fault(lines, records[:len(lines)])
    if fault is not None:
        return Acceptance(None, f'{entry_ids[fault]}:{_LINE_FUSED}')
    return Acceptance('\n'.join(dict.fromkeys(lines)), restored_ids=tuple(restored_ids))


_FORMATTED_TEXT_KEY = 'formatted_text'
_FORMATTING_SOURCE_KEY = 'formatting_source'
_STAGE_5C_SOURCE = 'stage_5c_llm'
# What a rejected entry's `entries_rejected` item says it renders as: its
# fields line (`fields_text`, stored as its formatted text), or stage 6's own
# rendering of the unformatted entry (its source text, or its course fields).
REJECTED_RENDERS_KEY = 'renders'
RENDERS_UNFORMATTED = 'unformatted'


def _entry_ref(entry: Mapping[str, Any], **extra: object) -> dict[str, Any]:
    """How the artifact's `entries_rejected` / `entries_date_restored` name an entry."""
    return {'element_idx_start': entry.get('element_idx_start'),
            'taxonomy_code': entry.get('taxonomy_code'), **extra}


def _set_formatted_text(entry: dict, text: str, source: str) -> None:
    """Store `text` as the entry's formatted text, written by `source`."""
    fields = entry.setdefault('extracted_fields', {})
    fields[_FORMATTED_TEXT_KEY] = text
    fields[_FORMATTING_SOURCE_KEY] = source


def _store_formatted_text(id_to_entry: dict[str, dict], id_to_formatted: Mapping[str, str]
                          ) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
    """Write each accepted entry's formatted text onto it, in place.

    Returns (entries formatted, entries the post-check rejected, entries
    formatted after a date restore). An entry the reply left out is neither.
    A rejected entry `fields_text` can write gets that text, marked as
    `FIELDS_SOURCE`; it is still a rejection, not a formatted entry.
    """
    formatted_count = 0
    rejected: list[dict[str, Any]] = []
    restored: list[dict[str, Any]] = []
    for entry, entry_ids in _ids_by_entry(id_to_entry):
        acceptance = accepted_formatted_text(entry, entry_ids, id_to_formatted)
        if acceptance.text is None:
            if not acceptance.reason.startswith(_MISSING):
                text = fields_text(entry)
                if text is not None:
                    _set_formatted_text(entry, text, FIELDS_SOURCE)
                rejected.append(_entry_ref(
                    entry, reason=acceptance.reason,
                    **{REJECTED_RENDERS_KEY: RENDERS_UNFORMATTED if text is None else FIELDS_SOURCE}))
            continue
        _set_formatted_text(entry, acceptance.text, _STAGE_5C_SOURCE)
        formatted_count += 1
        if acceptance.restored_ids:
            restored.append(_entry_ref(entry, ids=list(acceptance.restored_ids)))
    return formatted_count, rejected, restored


def call_llm_formatter(raw_content: str, verbose: bool = True) -> tuple:
    """
    Call LLM to reformat the educational contributions.

    Args:
        raw_content: Raw content string with entry IDs
        verbose: Whether to print progress

    Returns:
        Tuple of (formatted_text, usage_dict) or (None, None) if failed
    """
    try:
        prompt = EDUCATIONAL_CONTRIBUTIONS_PROMPT.format(raw_content=raw_content)
        messages = [{"role": "user", "content": prompt}]

        if verbose:
            print(f"  Calling LLM for educational contributions formatting...")

        # A cut-off reply is parsed for the ids it holds, as before
        # truncation raised: every line still passes postcheck_line, and an
        # entry the reply never reached keeps its own text.
        llm_result = call_llm(
            stage="stage_5c",
            messages=messages,
            temperature=0.3,
            keep_truncated=True,
        )

        result_text = llm_result["content"]

        usage = {
            'prompt_tokens': llm_result["prompt_tokens"],
            'completion_tokens': llm_result["completion_tokens"],
            'total_tokens': llm_result["total_tokens"],
            'cache_read_tokens': llm_result.get("cache_read_tokens", 0),
            'cache_write_tokens': llm_result.get("cache_write_tokens", 0),
            'cost': llm_result.get("cost", 0.0),
            # What actually served the call (#459).
            'model': llm_result.get("model"),
        }

        return result_text, usage

    except LLMOutageError:  # provider down past the outage budget (#810): fail the run, don't degrade
        raise
    except Exception as e:
        if verbose:
            print(f"  Warning: LLM formatting failed: {e}")
        return None, None


def run_stage_5c(input_path: str, output_path: str | None = None,
                 verbose: bool = True) -> str:
    """
    Run Stage 5c: Teaching/Educational Contributions Formatter.

    Args:
        input_path: Path to input JSON (Stage 5b or earlier)
        output_path: Optional output path
        verbose: Whether to print progress

    Returns:
        Path to output file
    """
    # Load input data
    with open(input_path, 'r', encoding='utf-8') as f:
        data = json.load(f)

    document_uid = data.get('document_uid', 'unknown')
    entries = data.get('entries', [])

    if verbose:
        print(f"\n{'='*60}")
        print(f"Stage 5c: Teaching/Educational Contributions Formatter")
        print(f"{'='*60}")
        print(f"Document: {document_uid}")

    # Group entries by K-code
    entries_by_k_code: dict[str, list[dict]] = {}
    for entry in entries:
        code = entry.get('taxonomy_code', '')
        if code in TEACHING_CODES:
            if code not in entries_by_k_code:
                entries_by_k_code[code] = []
            entries_by_k_code[code].append(entry)

    total_k_entries = sum(len(v) for v in entries_by_k_code.values())

    if total_k_entries == 0:
        if verbose:
            print("  No K-code entries found, nothing to format")
        # Just copy input to output
        if not output_path:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            output_path = OUTPUT_DIR / f"{document_uid}_teaching_formatted.json"
        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        return str(output_path)

    if verbose:
        print(f"  Found {total_k_entries} K-code entries across {len(entries_by_k_code)} subsections")
        for k_code, k_entries in entries_by_k_code.items():
            print(f"    {k_code}: {len(k_entries)} entries")

    # Build raw content for LLM
    raw_content, id_to_entry = build_raw_content(entries_by_k_code)

    # Call LLM for formatting
    llm_output, usage = call_llm_formatter(raw_content, verbose=verbose)

    # Copy all data forward and update K-code entries with formatting
    # Each stage output is self-contained with complete state
    entries_formatted_count = 0
    rejected: list[dict[str, Any]] = []
    date_restored: list[dict[str, Any]] = []
    total_cost = 0.0

    # llm_result['cost'] is the per-provider, per-model cost from
    # calculate_cost(), including Bedrock prompt-cache discounts when
    # caching is on. Don't recompute it from a hardcoded $/M-token figure.
    if usage:
        total_cost = usage.get('cost', 0.0)

    if llm_output:
        # Parse LLM output
        id_to_formatted = parse_llm_output(llm_output, id_to_entry)

        if verbose:
            print(f"  Parsed {len(id_to_formatted)} formatted entries from LLM output")

        entries_formatted_count, rejected, date_restored = _store_formatted_text(
            id_to_entry, id_to_formatted)
        for item in rejected:
            logger.warning("stage 5c line rejected, entry renders %s: %s %s (%s)",
                           item[REJECTED_RENDERS_KEY], item['taxonomy_code'],
                           item['element_idx_start'], item['reason'])
    else:
        if verbose:
            print("  LLM formatting not available, keeping original text")

    # Add stage metadata to the full data copy
    data['stage_5c'] = {
        'stage': '5c',
        'stage_name': 'Teaching/Educational Contributions Formatter',
        'input_file': input_path,
        'k_entries_processed': total_k_entries,
        'entries_formatted': entries_formatted_count,
        # Entries whose formatted line failed `postcheck_line` (E20). Each
        # renders from its stage-4 fields (`fields_text`, #1345) or, when
        # they cannot carry it, unformatted: from its stage-4 course fields
        # or else its source text. `renders` says which.
        'entries_rejected': rejected,
        # Entries stored formatted after a line that left out its record's
        # date got it back (`restore_missing_date`, #1345).
        'entries_date_restored': date_restored,
        'model': usage.get('model') if usage else None,
        'timestamp': datetime.now().isoformat(),
        'total_cost': total_cost,
        'prompt_tokens': usage.get('prompt_tokens', 0) if usage else 0,
        'completion_tokens': usage.get('completion_tokens', 0) if usage else 0,
        'total_tokens': usage.get('total_tokens', 0) if usage else 0,
        'cache_read_tokens': usage.get('cache_read_tokens', 0) if usage else 0,
        'cache_write_tokens': usage.get('cache_write_tokens', 0) if usage else 0,
    }

    # Write output - full copy with K-code entries updated
    if not output_path:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        output_path = OUTPUT_DIR / f"{document_uid}_teaching_formatted.json"

    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    if verbose:
        print(f"\n  Output: {output_path}")

    return str(output_path)


def main():
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Stage 5c: Teaching/Educational Contributions Formatter"
    )
    parser.add_argument('input_path', help='Path to input JSON file')
    parser.add_argument('-o', '--output', help='Output path (optional)')
    parser.add_argument('-q', '--quiet', action='store_true',
                        help='Quiet mode (minimal output)')

    args = parser.parse_args()

    output = run_stage_5c(
        args.input_path,
        output_path=args.output,
        verbose=not args.quiet
    )

    print(f"\nStage 5c complete: {output}")


if __name__ == '__main__':
    main()
