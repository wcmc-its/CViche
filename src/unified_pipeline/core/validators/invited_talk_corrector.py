"""
Invited Talk Corrector

Post-classification validator that corrects S8 (Abstracts & Conference
Proceedings) to R (Invitations to Speak/Present) for invited talks
at conferences.

Problem: LLM sometimes classifies invited conference talks as S8
         (abstracts/proceedings) when they should be R (invited talks)
         because they occur at conferences.

Rule: If a talk is explicitly "invited" at a conference, or is a
      keynote/plenary, or is at a federal/interagency event, it's R.
      Regular contributed talks and poster presentations are S8.
      Exception: an authored abstract the CV files under its abstracts,
      whose only cue is Keynote or Plenary, stays S8 (KYRYIJ-17).
"""

import re

# Patterns indicating R (invited talk) even at a conference
INVITED_TALK_PATTERNS = [
    # Explicit invited signals
    r'\bInvited\s+(?:Talk|Lecture|Speaker|Presentation|Address)\b',
    r'\bInvited\s+Scientific\s+Talk\b',
    r'\bInvited\s+Oral\b',

    # Keynote and plenary (always R)
    r'\bKeynote\b',
    r'\bPlenary\b',
    r'\bFeatured\s+Speaker\b',
    r'\bFeatured\s+Lecture\b',
    r'\bDistinguished\s+Lecture\b',
    r'\bNamed\s+Lecture\b',

    # Federal/Interagency events (usually invited)
    r'\bFederal\s+Interagency\b',
    r'\bInteragency\s+Conference\b',
    r'\bNIH\s+(?:Workshop|Symposium|Meeting)\b',
    r'\bCDC\s+(?:Workshop|Symposium|Meeting)\b',
    r'\bFDA\s+(?:Workshop|Symposium|Meeting)\b',

    # State-of-the-art sessions
    r'\bState-of-the-Art\b',
    r'\bState\s+of\s+the\s+Art\b',

    # Panel presentations when explicitly invited
    r'\bInvited\s+Panel\b',
    r'\bInvited\s+Participant\b',
    r'\bInvited\s+Discussant\b',

    # Grand Rounds (always R)
    r'\bGrand\s+Rounds\b',
]

# Patterns indicating S8 (conference abstracts/proceedings) - should NOT be corrected
S8_PATTERNS = [
    r'\bPoster\s+Presentation\b',
    r'\bPoster\s+Session\b',
    r'\bAbstract\s+#?\d+\b',
    r'\bContributed\s+(?:Talk|Presentation|Paper)\b',
    r'\bOral\s+Presentation\b(?!\s+\(Invited\))',  # Unless marked invited
    r'\bSubmitted\s+Abstract\b',
    r'\bAccepted\s+Abstract\b',
    r'\bPlatform\s+Presentation\b',
]

# Conference hierarchy signals (help identify context)
CONFERENCE_HIERARCHY_SIGNALS = [
    'conference',
    'meeting',
    'symposium',
    'congress',
    'workshop',
    'presentation',
    'abstract',
]

# Compile patterns
INVITED_PATTERNS_COMPILED = [re.compile(p, re.IGNORECASE) for p in INVITED_TALK_PATTERNS]
S8_PATTERNS_COMPILED = [re.compile(p, re.IGNORECASE) for p in S8_PATTERNS]

# KYRYIJ-17 (#2194 item 27): an abstract under "Selected Abstracts" that opens
# with ten authors and says "Plenary Presentation" was flipped to R, though the
# model had coded it S8 ("still an abstract-driven conference contribution").
# A plenary or keynote slot names where an abstract was presented, not that the
# owner was invited. So when the CV's own heading names abstracts, the line
# opens with an author list, and Keynote/Plenary is the only invited cue, the
# model's S8 stands. Any other cue ("Invited Talk", "Grand Rounds", or just
# "invited plenary") still flips.
SESSION_ONLY_CUES = frozenset({r'\bKeynote\b', r'\bPlenary\b'})
SESSION_CUE = re.compile(r'\b(?:Keynote|Plenary)\b', re.IGNORECASE)
INVITED_WORD = re.compile(r'\binvited\b', re.IGNORECASE)
ABSTRACTS_HEADING = re.compile(r'\babstracts?\b', re.IGNORECASE)
# Upper-case letters, Latin-1 included ("Ñ", "É", "Å").
_UPPER = 'A-Z\u00c0-\u00d6\u00d8-\u00de'
_NAME_WORD = rf"[{_UPPER}][^\W\d_]*(?:['\u2019-][^\W\d_]+)*"
_NAME_TOKEN = (rf"(?:[{_UPPER}]\.(?:\s?[{_UPPER}]\.)*|{_NAME_WORD}\.?"
               r"|(?:van|von|de|der|del|da|di|du|la|le|et\s+al)\.?)")
_NAME_CHUNK = rf"{_NAME_TOKEN}(?:\s+{_NAME_TOKEN}){{0,5}}"
# The run of comma-separated names a line opens with, after any numbering
# ("12.", "54.*"). Session names and places later in the line ("<City> NY,",
# "<Society> ESC,") are not a byline (#2250 review).
LEADING_NAMES = re.compile(
    rf"[\s\d.*#()\[\]-]*{_NAME_CHUNK}"
    rf"(?:\s*(?:[,;&]|\band\b)\s*(?:and\s+)?{_NAME_CHUNK})*"
)
# One author: "Doe, J.A." / "Doe J." / "Doe JA" (the stage-3b header pin's
# _AUTHOR_LIST shape; "Washington, D.C." is a place, removed first).
BYLINE_AUTHOR = re.compile(
    rf"\b{_NAME_WORD},?\s+(?:[{_UPPER}]\.\s?){{1,3}}(?=[,;.\s*]|$)"
    rf"|\b{_NAME_WORD}\s+[{_UPPER}]{{1,3}}(?=[,;.]|$)"
)
PLACE_INITIALS = re.compile(r'\bD\.\s?C\.')
ET_AL = re.compile(r'\bet\s+al\b', re.IGNORECASE)
# Two names at least: one name-and-initials is as often a place ("<City> NY,").
MIN_BYLINE_AUTHORS = 2


def is_invited_talk(text: str) -> tuple[bool, str]:
    """Check if text indicates an invited talk."""
    for pattern in INVITED_PATTERNS_COMPILED:
        match = pattern.search(text)
        if match:
            return True, match.group()
    return False, ""


def matched_invited_cues(text: str) -> set[str]:
    """The INVITED_TALK_PATTERNS that match anywhere in text."""
    return {p.pattern for p in INVITED_PATTERNS_COMPILED if p.search(text)}


def leading_byline(line: str) -> str:
    """The names a line opens with, up to its first Keynote/Plenary cue."""
    run = LEADING_NAMES.match(line)
    names = run.group() if run else ''
    cue = SESSION_CUE.search(names)
    return names[:cue.start()] if cue else names


def has_multi_author_byline(line: str) -> bool:
    """Whether a line opens with two authors or more, or "et al"."""
    byline = leading_byline(line)
    names = BYLINE_AUTHOR.findall(PLACE_INITIALS.sub('', byline))
    return len(names) >= MIN_BYLINE_AUTHORS or bool(ET_AL.search(byline))


def is_abstract_at_session(text: str, hierarchy: list[str]) -> bool:
    """An authored abstract filed under abstracts, whose only invited cue is
    the session it was given in (Keynote/Plenary): the model's S8 stands."""
    if not any(ABSTRACTS_HEADING.search(str(level)) for level in hierarchy):
        return False
    if INVITED_WORD.search(text) or not matched_invited_cues(text) <= SESSION_ONLY_CUES:
        return False
    cue_lines = [line for line in text.splitlines() if SESSION_CUE.search(line)]
    return all(has_multi_author_byline(line) for line in cue_lines)


def is_contributed_abstract(text: str) -> bool:
    """Check if text indicates a contributed abstract/poster."""
    for pattern in S8_PATTERNS_COMPILED:
        if pattern.search(text):
            return True
    return False


def correct_invited_talk(entry: dict) -> dict:
    """
    Correct S8 to R if the entry is an invited talk at a conference.

    Args:
        entry: Classified entry dict with 'taxonomy_code', 'text'

    Returns:
        Entry with potentially corrected taxonomy_code
    """
    code = entry.get('taxonomy_code', '')
    text = entry.get('text', '')

    # Only review S8 entries
    if code != 'S8':
        return entry

    # Check if it's clearly a contributed abstract/poster (should stay S8)
    if is_contributed_abstract(text):
        return entry  # Keep as S8

    # An authored abstract given in a plenary/keynote session (KYRYIJ-17)
    if is_abstract_at_session(text, entry.get('hierarchy') or []):
        return entry  # Keep as S8

    # Check if it's an invited talk
    is_invited, invited_match = is_invited_talk(text)
    if is_invited:
        entry = entry.copy()
        entry['taxonomy_code'] = 'R'
        entry['original_taxonomy_code'] = code
        entry['invited_talk_correction'] = {
            'from': code,
            'to': 'R',
            'reason': f"Invited talk detected: '{invited_match}' indicates invited presentation (R), not contributed abstract (S8)"
        }

    return entry


def apply_invited_talk_corrections(entries: list[dict]) -> tuple[list[dict], dict]:
    """
    Apply invited talk corrections to all entries.

    Args:
        entries: List of classified entry dicts

    Returns:
        (corrected_entries, stats)
    """
    corrected = []
    stats = {
        's8_entries_reviewed': 0,
        'corrections_applied': 0,
        'correction_details': []
    }

    for entry in entries:
        code = entry.get('taxonomy_code', '')

        if code == 'S8':
            stats['s8_entries_reviewed'] += 1

        corrected_entry = correct_invited_talk(entry)

        if 'invited_talk_correction' in corrected_entry:
            stats['corrections_applied'] += 1
            stats['correction_details'].append({
                'element_idx': corrected_entry.get('element_idx_start'),
                'text_preview': corrected_entry.get('text', '')[:100],
                'correction': corrected_entry['invited_talk_correction']
            })

        corrected.append(corrected_entry)

    return corrected, stats
