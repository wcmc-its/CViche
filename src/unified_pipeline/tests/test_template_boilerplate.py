"""Tests for the WCM-template instruction boilerplate detector (issue #141).

Pure-function tests: no DB, no FastAPI app, no backend conftest. Run with:

    python3 -m pytest src/unified_pipeline/tests/test_template_boilerplate.py -p no:cacheprovider

The detector is PRECISION-BIASED: dropping real CV content is the cardinal sin,
so the bulk of these tests pin the false-positive surface (NEGATIVES) that an
adversarial review of the first implementation found to be over-broad.
"""

import logging
import sys
from pathlib import Path

import pytest

# Ensure the repo's ``src`` directory is importable regardless of cwd/rootdir,
# so this test does not depend on the backend package layout or its conftest.
_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.core.template_boilerplate import (  # noqa: E402
    filter_template_instructions,
    holds_words,
    is_foreign_template_instruction,
    is_near_template_instruction,
    is_template_instruction,
    is_template_label_line,
    is_unanswered_prompt,
    wrapped_template_label,
    wrapped_template_labels,
)

# --- Boilerplate that leaked into run B2RRRA. MUST be detected (return True). ---
POSITIVES = [
    # Full directive sentences (exact match).
    "When preparing the WCM CV template, below, please keep the following in mind",
    "Duplicate table below as needed. For each funding vehicle, please include the following:",
    # Parenthetical subcategory prompts (exact match).
    "Didactic teaching (lectures, seminars, tutorials,)",
    "Clinical teaching (bedside teaching, teaching rounds, teaching in operating room, "
    "precepting in clinic, morning report, etc.)",
    "Research Activities: In a paragraph or bullet points (up to 300 words), briefly "
    "highlight your various research interests",
    # Field-label row whose distinctive cell (>= the exact-match floor) is template text.
    "Name of Committee | Role (i.e., member, secretary, etc.)",
    # Verbatim FRAGMENTS of long template paragraphs the faculty left in
    # (caught by reverse-containment, not exact match).
    "Please include title/audience/dates as applicable for each prompt below",
    "Please list trainees and faculty that you have formally supervised",
]

# --- Real CV content. MUST NOT be dropped (return False). ---
# This list is the heart of the suite: each group is a false-positive class the
# review reproduced against the first implementation.
NEGATIVES = [
    # Plain real entries.
    "M.D. | Boston University School of Medicine | 08/1997-06/2001",
    "Fellow, OB/GYN – PGY 5-7 Urogynecology & Reconstructive Pelvic Surgery",
    "American Board of Obstetrics & Gynecologists: Female Pelvic Medicine and "
    "Reconstructive Surgery",
    "Northwell Health – Staten Island University Hospital",
    # Pipe-joined REAL table rows whose last cell collides with a short template
    # label (Teaching/National/Regional/Administrative/Research/State). Real data
    # in the other cells must keep the row.
    "Professor of Surgery | Weill Cornell | Teaching",
    "Grant Reviewer | NIH CSR | National",
    "Awardee | American Heart Association | Regional",
    "Smith, J | Harvard | Research",
    "Director | Dept of Medicine | Administrative",
    "License # | State | Date",
    # Real table rows that retain ONE distinctive leftover instruction cell must
    # keep the row (the real data cells win). Whole-row drop was a data-loss bug.
    "Cardiovascular Disease | 123456 | (indicate if board eligible) | 2015-2025",
    "Internal Medicine | 98765 | (indicate if board eligible) | 06/2010-06/2020",
    # Bare single-word entries that collide with template field labels.
    "Teaching", "Clinical", "Administrative", "Research",
    "International", "National", "Regional",
    "Total", "Organization", "Title", "Mentees", "Description", "State", "Number",
    # Bibliography category headings faculty legitimately use (protected).
    "Peer-reviewed Research Articles", "Reviews and Editorials",
    "Non-peer-reviewed Research Publications", "Books", "Chapters",
    # Real prose that merely opens with a directive-sounding word.
    "Please include me in the cc list.",
    "Include year-over-year revenue growth in the model",
    "List trainees mentored: 14 PhD students",
    "Number the entries were 200 in total",
]


@pytest.mark.parametrize("text", POSITIVES)
def test_positives_are_detected(text):
    assert is_template_instruction(text) is True, f"expected DROP for: {text!r}"


@pytest.mark.parametrize("text", NEGATIVES)
def test_negatives_are_kept(text):
    assert is_template_instruction(text) is False, f"expected KEEP for: {text!r}"


def test_empty_and_none_safe():
    assert is_template_instruction("") is False
    assert is_template_instruction(None) is False
    assert is_template_instruction("   ") is False


def test_bullet_and_list_prefixes_normalized():
    # Leading bullets / list numbers / asterisks must not defeat detection.
    assert is_template_instruction("• Didactic teaching (lectures, seminars, tutorials,)") is True
    assert is_template_instruction(
        "1. Please list trainees and faculty that you have formally supervised"
    ) is True
    assert is_template_instruction(
        "* Duplicate table below as needed. For each funding vehicle, please include the following:"
    ) is True


def test_section_headers_are_not_dropped():
    for header in ["PERSONAL DATA", "EDUCATION", "BIBLIOGRAPHY", "RESEARCH", "MENTORING"]:
        assert is_template_instruction(header) is False, f"section header dropped: {header!r}"


def test_containment_with_appended_faculty_text():
    # A full template sentence with extra faculty text appended -> still dropped
    # (containment of the known sentence inside the entry).
    text = ("Duplicate table below as needed. For each funding vehicle, please "
            "include the following: (we currently hold 3 grants)")
    assert is_template_instruction(text) is True


def test_pipe_rows_only_drop_on_a_distinctive_template_cell():
    # Drops when a cell is a distinctive (long) template label...
    assert is_template_instruction("Name of Committee | Role (i.e., member, secretary, etc.)") is True
    # ...but a real row whose only colliding cell is a SHORT generic label is kept...
    assert is_template_instruction("Professor of Surgery | Weill Cornell | Teaching") is False
    # ...and a purely real row is kept.
    assert is_template_instruction("M.D. | Harvard | 2001") is False


@pytest.mark.parametrize("row", [
    # #897: a filled label|value row whose LABEL is a >= 40-char template
    # phrase. Rule (b) sees the real cell and keeps the row; rules (c)/(d)
    # must not get a second look at the joined string.
    "Is your eligibility to work in the U.S. based on an employment visa?: | No",
    "If yes, please provide Visa type (Examples: J-1, H-1B, E-3, TN, etc.): | H-1B",
    "Name of Committee | Role (i.e., member, secretary, etc.) | Chair",
])
def test_a_filled_row_with_a_long_template_label_is_kept(row):
    assert is_template_instruction(row) is False


@pytest.mark.parametrize("row", [
    # the same labels UNFILLED are still scaffolding and still drop
    "Is your eligibility to work in the U.S. based on an employment visa?: |",
    "If yes, please provide Visa type (Examples: J-1, H-1B, E-3, TN, etc.): | ",
])
def test_an_unfilled_row_with_a_long_template_label_still_drops(row):
    assert is_template_instruction(row) is True


# --- #2193: whole_text_only -- a long template phrase plus the CV's own text ---

@pytest.mark.parametrize("text", [
    # the template's own heading, then the faculty member's narrative under it
    "Weill Cornell Activity (Current or Anticipated)\tI chaired an example working "
    "group on sample review workflows, 2001-2004.",
    "Award Source (funding agency, type of grant): Example Foundation",
    # whole words only: "Nana" is a name, not the unanswered "na" twice, and
    # neither word below is the labels "Books" and "Name" run together
    "Award Source (funding agency, type of grant): Nana",
    "Award Source (funding agency, type of grant): Namebooks",
    "Award Source (funding agency, type of grant): Booksname",
    # a list number is one or two digits, never a year
    "Award Source (funding agency, type of grant) (2019)",
])
def test_whole_text_only_keeps_a_template_phrase_beside_the_cvs_own_text(text):
    assert is_template_instruction(text) is True  # default: rule (c) unchanged
    assert is_template_instruction(text, whole_text_only=True) is False


@pytest.mark.parametrize("text", [
    "Didactic teaching (lectures, seminars, tutorials,)\tPlease complete if relevant or DELETE entirely.",
    # a short label, a list number and an "N/A" answer are template text too
    "If no license:\n2) Award Source (funding agency, type of grant): N/A\n"
    "3. Duration of support (mm/yyyy-mm/yyyy)",
    # a protected section heading joined to a directive is still template
    "Honors and Awards\nPlease complete if relevant or DELETE entirely.",
])
def test_whole_text_only_drops_text_that_is_nothing_but_template(text):
    assert is_template_instruction(text, whole_text_only=True) is True


# --- #829: another template revision's wording of a long instruction ---
# Each is the tracked Oct-2022 phrase with the edit an older revision made
# (A5IZ6Q): the exact and containment rules above all miss it.
NEAR_MATCHES = [
    # the 2020-2022 revisions' wording, minus the comma after "NYP"
    "Please list activities at WCM and affiliates, NYP and previously employed "
    "institutions, including division or department positions, directorships, "
    "deanships, chairmanships on major institutional committees.",
    # an extra comma, plus the faculty member's "N/A" answer appended
    "Include year(s), leadership role, and description of activity/program, i.e., "
    "director/head of service/clinic or procedure area.: N/A",
    # the 2020-2022 label with "the" added. (Earlier fixtures here -- "Have you
    # passed the examination ...? N/A", then the label without "the" -- are
    # now exact matches against tracked revisions; see EXACT_IN_A_REVISION.)
    "Continuing education and professional education (role and scope of the activity)",
]

# Wording that only a 2020-2022 faculty revision carries (#829): an exact
# match now that every revision is tracked, not a near one.
EXACT_IN_A_REVISION = [
    "Please list activities at WCM and affiliates, NYP, and previously employed "
    "institutions, including division or department positions, directorships, "
    "deanships, chairmanships on major institutional committees.",
    "Continuing education and professional education (role and scope of activity)",
    "(When not yet at WCM, report activities at current site; when already at WCM, "
    "report only WCM activities.)",
]


@pytest.mark.parametrize("text", EXACT_IN_A_REVISION)
def test_a_tracked_revisions_own_wording_drops_exactly(text):
    assert is_template_instruction(text)


@pytest.mark.parametrize("text", NEAR_MATCHES)
def test_a_reworded_long_instruction_is_a_near_match(text):
    assert not is_template_instruction(text)  # the gap this rule closes
    assert is_near_template_instruction(text)


@pytest.mark.parametrize("text", [
    # A filled "label | answer" row whose label is a long instruction: the
    # answer is real data (#897), so '|' rows are never near-matched.
    "Is your eligibility to work in the U.S. based on an employment visa?: | No",
    "If yes, please provide Visa type (Examples: J-1, H-1B, E-3, TN): | H-1B",
    # Pipe-free label + answer at 0.90 similarity -- below the threshold.
    "Eligibility to work in the U.S. based on an employment visa: No",
    # Real content that shares vocabulary with an instruction.
    "Director of the residency program, 2015-present, Department of Medicine, "
    "Weill Cornell Medicine",
    # Too short to near-match at all, even though it is a known label.
    "If no license:",
    "",
])
def test_near_match_keeps_answers_and_real_content(text):
    assert not is_near_template_instruction(text)


def test_a_protected_term_is_never_near_matched(monkeypatch):
    """No protected term is both >= 40 chars and a known instruction today,
    but generating the phrase set from more template revisions (#829) could
    make one -- and a section header must still never drop."""
    from unified_pipeline.core import template_boilerplate as tb
    header = "professional organizations and society memberships"
    assert header in tb._PROTECTED
    monkeypatch.setattr(tb, "_INSTRUCTION_SET", tb._INSTRUCTION_SET | {header})
    assert not is_near_template_instruction("PROFESSIONAL ORGANIZATIONS AND SOCIETY MEMBERSHIPS")


@pytest.mark.parametrize("text", [
    "N/A",
    "Not Applicable",
    "None",
    "Listed above",
    "N/A |  |",
    "Not Applicable |  |  |",
    "Primary Hospital Affiliation: | N/A",
    # #1942: a whole template grant table answered N/A once, as one entry.
    "Award Source: (funding agency \u2013 federal, foundation, industry; type of grant)* | N/A\n"
    "Project title: |\nDuration of support: | \n(mm/yyyy-mm/yyyy)\nYour role*: |",
    "Award Source (funding agency, type of grant): | N/A\nProject title: |",
    # #2141 (9TUVGW): the value with a "?" or written more than once.
    "N/A?",
    "N/A?N/A?",
    "N/A?N/A? |  |",
    "None. N/A",
    "Primary Hospital Affiliation: | N/A?N/A?",
])
def test_an_unanswered_prompt_is_detected(text):
    assert is_unanswered_prompt(text)


@pytest.mark.parametrize("text", [
    "",
    "|  |",                       # nothing at all: the renders-empty check's job
    "Primary Hospital Affiliation: | NewYork-Presbyterian",  # answered
    "Grant pending | N/A",        # an unrecognised cell is faculty data
    "N/A for 2019; resumed 2020", # an answer that says something
    "Primary Hospital Affiliation:",  # an unfilled label with no N/A
    "Nana",                       # #2141: a name, not "na" twice
    "N/A?N/A? pending",
    "N/A/2019",
    # #1942: one answered row keeps the whole multi-row block.
    "Award Source (funding agency, type of grant): | N/A\nProject title: | Training in testing",
])
def test_an_answered_or_unrecognised_line_is_not_unanswered(text):
    assert not is_unanswered_prompt(text)


# --- #829: the phrase set covers every tracked template revision ---

def test_the_committed_phrase_set_is_what_the_generator_produces(tmp_path, monkeypatch):
    """template_boilerplate_phrases.json is generated, never hand-edited:
    regenerating it from key_files/ must reproduce the committed file."""
    import importlib.util
    import json
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "gen_template_boilerplate", root / "scripts" / "gen_template_boilerplate.py")
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    out = tmp_path / "phrases.json"
    monkeypatch.setattr(gen, "OUTPUT_PATH", out)
    gen.main()
    committed = root / "src" / "unified_pipeline" / "core" / "template_boilerplate_phrases.json"
    assert json.loads(out.read_text()) == json.loads(committed.read_text())


@pytest.mark.parametrize("text", [
    # 2020 revision only: its licensure note (not in the 2022 file at all)
    "Licensure: Every physician appointed to the Hospital staff, except interns, "
    "and aliens in the US via non-immigrant visas, must have a New York State "
    "license or a temporary certificate in lieu of the license.",
    # 2012 revision only
    "(Every doctor appointed to the Hospital staff, except interns and aliens in "
    "the US via non-immigrant visas, must have a New York State license or a "
    "temporary certificate in lieu of the license.)",
])
def test_older_revisions_instructions_are_boilerplate(text):
    assert is_template_instruction(text)


@pytest.mark.parametrize("header", [
    "B. EDUCATIONAL BACKGROUND",               # 2012
    "PROFESSIONAL POSITIONS AND EMPLOYMENT",   # 2012 and 2020
    "LICENSURE, BOARD CERTIFICATION, MALPRACTICE",
])
def test_older_revisions_section_headers_are_never_dropped(header):
    assert not is_template_instruction(header)
    assert not is_near_template_instruction(header)
# --- #829: a line of nothing but template labels (Appendix only) ---

@pytest.mark.parametrize("text", [
    "Signature:",                        # short: below is_template_instruction's floor
    "If no license:",
    "Site/Position |",
    "Research |  |",                     # an unfilled effort-table row
    "Duration of support:\n(mm/yyyy-mm/yyyy) |",   # label split over two lines
    "DEA number: (optional)\t\nNPI number: (optional)\t",
    "Signature:\tIf no license:",        # two labels on one line, tab-separated
    # a section header alone (protected, and in no instruction phrase)
    "CLINICAL PRACTICE, INNOVATION, and LEADERSHIP",
])
def test_a_line_of_only_template_labels(text):
    assert not is_template_instruction(text)  # the gap: too short for the floor
    assert is_template_label_line(text)


@pytest.mark.parametrize("text", [
    "Your role*\toversight",             # one real piece keeps the line
    "Site/Position | Fictional Assistant Director, Imaginary Library",
    "Signature: Jane Q. Fictional",
    "Worked with the fictional outreach team",
    "",
    " |  | ",
])
def test_a_line_with_any_real_piece_is_not_label_only(text):
    assert not is_template_label_line(text)


def test_layer1_integration_filter():
    """Mirror the Layer 1 (stage 2) filter on a synthesized mixed entries list."""
    def layer1(entries):
        return [e for e in entries if not is_template_instruction(e.get("text", ""))]

    positive_entries = [
        {"text": t, "element_type": "table_row", "element_idx_start": i, "hierarchy": ["RESEARCH"]}
        for i, t in enumerate(POSITIVES)
    ]
    negative_entries = [
        {"text": t, "element_type": "table_row", "element_idx_start": 100 + i, "hierarchy": ["EDUCATION"]}
        for i, t in enumerate(NEGATIVES)
    ]
    header_entry = {"text": "EDUCATION", "element_type": "header", "element_idx_start": 5, "hierarchy": []}

    kept = layer1(positive_entries + negative_entries + [header_entry])
    kept_texts = {e["text"] for e in kept}

    for t in POSITIVES:
        assert t not in kept_texts, f"positive should have been dropped: {t!r}"
    for t in NEGATIVES:
        assert t in kept_texts, f"negative should have been kept: {t!r}"
    assert "EDUCATION" in kept_texts
    assert len(kept) == len(NEGATIVES) + 1


def test_layer3_appendix_filter_and_collapse():
    """Layer 3 backstop semantics via filter_template_instructions: boilerplate
    is removed, real content kept, and an all-boilerplate set collapses to []."""
    # Mixed -> only negatives survive.
    survivors = filter_template_instructions(POSITIVES + NEGATIVES)
    assert set(survivors) == set(NEGATIVES)
    # All-boilerplate -> empty (drives the empty-Appendix early-return path).
    assert filter_template_instructions(POSITIVES) == []
    # All-real -> unchanged.
    assert filter_template_instructions(NEGATIVES) == list(NEGATIVES)


def test_entries_without_text_key_do_not_crash():
    def layer1(entries):
        return [e for e in entries if not is_template_instruction(e.get("text", ""))]

    entries = [{"element_type": "break", "element_idx_start": 0}, {"text": "EDUCATION"}]
    kept = layer1(entries)
    # The entry lacking "text" is treated as empty -> kept; header kept too.
    assert len(kept) == 2


# --- Another institution's template scaffolding (#530). Every line below is
# synthetic: it reproduces a SHAPE, and no line is copied from a real CV. ---
FOREIGN_POSITIVES = [
    "C. Sample Appointments (include institution, title and dates of appointment)",
    "a) Sample Honors (please list newest first)",
    "iv. Sample Service (specify committee and role)",
    "3.  Sample Positions (list titles, dates of employment): N/A",
    "1.  Courses Taught (include number of hours):",
    # The template's own line wrapped: the parenthetical never closes.
    "C. Sample Publications (provide complete citation for each item; number",
    "1. Sample Leave: N/A",
    "2. Sample Leave: Not applicable",
    "b. Local: N/A",
    "5, Other Activities: N/A",
    "Sample Support To Be Transferred (if applicable): N/A",
    "NOTE: This section includes talks and panels for which you were invited",
    "NOTE: This category should list only items you presented, please",
    "(include information about outcomes, where applicable): N/A",
    "(please describe your role)",
    "newsletters, blogs, podcasts, etc.): N/A",
    "F. Sample Lectures (provide citation; list in II.B.5\tand posters)",
    # Interior whitespace runs do not count against the length cap.
    "C. Sample" + " " * 150 + "Appointments" + " " * 150 + "(include dates)",
]

FOREIGN_NEGATIVES = [
    # Real headings and entries the shape must not touch.
    "Education",
    "Sample Publications",
    "b. National:",
    "2. Review Panels",
    "Conflicts of interest: None",
    "Grant Number: N/A",
    # Rule 1 needs an outline marker: an unmarked label with a parenthetical is
    # a real entry.
    "Staff Physician (provide inpatient consultation services)",
    "Sample Support (provide the following information for each project)",
    "Sample Books: (Indicate authors or editor.)",
    # A protected WCM header is never matched, even numbered.
    "Postdoctoral Training (include residency/fellowships)",
    "1. Postdoctoral Training (include residency/fellowships)",
    # "None" is a real answer, not a placeholder (rule 2).
    "1. Board Certification: None",
    "1. Sample Conflicts of Interest: none",
    # Anything after the closing parenthesis is faculty text.
    "3. Sample Training (describe your role; provide information) - Major advisor to five students",
    "Sample lecture (include slides) at Example University",
    # "list" as a noun, not a directive.
    "Sample Publications (list available upon request)",
    "Sample Papers (list of selected papers below)",
    "C. Sample Publications (list available upon request)",
    "C. Sample Papers (list of selected papers below)",
    "(list available upon request)",
    # A filled record: digits, or a second colon, in the label.
    "1. Technical Title: Sample Study Name of Funding Agency: Sample Foundation Grant Number: N/A",
    "2019 Sample Award (include in annual report): N/A",
    "1. Sample 2019 Study: N/A",
    # Rule 3 ("...label): N/A") needs the whole line to end in the placeholder,
    # with no digit or colon before the parenthesis (#1911).
    "Sample Society (Fellow): Active",
    "Sample Role (Principal Investigator): N/A, see Research Support",
    "Sample Committee (Chair, 2019): N/A",
    "Sample Board (member): Sample Hospital: N/A",
    # An author's own note addresses no one.
    "NOTE: This section includes only work done at the Example Institute",
    # A table row is left to the WCM detector's per-cell rule.
    "Sample Label | (include dates)",
    "1. Sample Label (include dates | Example Society",
    "",
]


@pytest.mark.parametrize("text", FOREIGN_POSITIVES)
def test_foreign_template_instruction_positives(text):
    assert is_foreign_template_instruction(text), text


@pytest.mark.parametrize("text", FOREIGN_NEGATIVES)
def test_foreign_template_instruction_negatives(text):
    assert not is_foreign_template_instruction(text), text


def test_foreign_template_instruction_length_cap():
    long_line = "C. Sample Publications (provide " + "complete citation; " * 40 + ")"
    assert len(long_line) > 400
    assert not is_foreign_template_instruction(long_line)


def test_template_section_headers_are_normalized_and_cover_the_template():
    from unified_pipeline.core.template_boilerplate import (
        normalize_template_text,
        template_section_headers,
    )
    headers = template_section_headers()
    assert normalize_template_text("1. EMPLOYMENT STATUS:") in headers
    assert normalize_template_text("A heading no template has") not in headers


# --- #1911: phrase-file validation and frozen phrase sets ---

def test_the_shipped_phrase_file_loads():
    """Startup validation in CI: an empty set here means every template line
    reaches the output, with only a log warning at runtime."""
    from unified_pipeline.core import template_boilerplate as tb

    instructions, headers = tb._load_phrases()
    assert len(instructions) > 100 and len(headers) > 10


def test_phrase_sets_are_frozen():
    from unified_pipeline.core import template_boilerplate as tb

    for phrases in (tb._INSTRUCTION_SET, tb._SECTION_HEADER_SET, tb._PROTECTED,
                    tb.template_section_headers()):
        assert isinstance(phrases, frozenset)


@pytest.mark.parametrize("content", [
    '{"instructions": "Duplicate table below as needed", "section_headers": []}',
    '{"instructions": [1, 2], "section_headers": []}',
    '{"instructions": [], "section_headers": {"a": 1}}',
    '["Duplicate table below as needed"]',
    '{"instructions": [',
])
def test_a_malformed_phrase_file_loads_nothing_and_says_so(tmp_path, caplog, content):
    """A string where a list belongs used to load one-character "phrases"."""
    from unified_pipeline.core import template_boilerplate as tb

    path = tmp_path / "phrases.json"
    path.write_text(content, encoding="utf-8")
    with caplog.at_level("WARNING", logger=tb.__name__):
        assert tb._load_phrases(path) == (frozenset(), frozenset())
    assert "phrases unavailable" in caplog.text


def test_a_missing_phrase_file_loads_nothing_and_says_so(tmp_path, caplog):
    from unified_pipeline.core import template_boilerplate as tb

    with caplog.at_level("WARNING", logger=tb.__name__):
        assert tb._load_phrases(tmp_path / "absent.json") == (frozenset(), frozenset())
    assert "phrases unavailable" in caplog.text


def test_null_phrase_lists_load_as_empty(tmp_path, caplog):
    from unified_pipeline.core import template_boilerplate as tb

    path = tmp_path / "phrases.json"
    path.write_text('{"instructions": ["A long enough template instruction"], '
                    '"section_headers": null}', encoding="utf-8")
    with caplog.at_level("WARNING", logger=tb.__name__):
        assert tb._load_phrases(path) == (
            frozenset({"a long enough template instruction"}), frozenset())
    assert caplog.text == ""


@pytest.mark.parametrize(("row", "verdict"), [
    ("no pipe here", None),
    (" | ", None),
    ("Name of Committee | Role (i.e., member, secretary, etc.)", True),
    ("Name of Committee | Role (i.e., member, secretary, etc.) | Chair", False),
    ("M.D. | Harvard | 2001", False),
    # recognized but nothing distinctive: no verdict, later rules decide
    ("Teaching | Books", None),
])
def test_pipe_row_verdict_contract(row, verdict):
    from unified_pipeline.core import template_boilerplate as tb

    assert tb._pipe_row_verdict(row) is verdict


def test_near_match_builds_no_matcher_for_a_phrase_of_the_wrong_length(monkeypatch):
    """#1911: the length bound runs before a SequenceMatcher is built, so a line
    is compared in full only against phrases of a compatible length."""
    from unified_pipeline.core import template_boilerplate as tb

    built = []
    real = tb.difflib.SequenceMatcher

    def counting(*args, **kwargs):
        built.append(args[2])
        return real(*args, **kwargs)

    monkeypatch.setattr(tb.difflib, "SequenceMatcher", counting)
    line = "A faculty member's own sentence about a research program in cardiology"
    assert not is_near_template_instruction(line)
    n = len(tb._normalize(line))
    compatible = [k for k in tb._INSTRUCTION_SET
                  if 2 * min(n, len(k)) / (n + len(k)) >= tb._NEAR_MATCH_MIN_RATIO]
    assert sorted(built) == sorted(compatible)
    assert len(built) < len(tb._INSTRUCTION_SET) // 4


def test_unreadable_phrase_file_logs_the_class_and_keeps_the_text_at_debug(tmp_path, caplog):
    """#639: the fail-safe WARNING names the exception class; the raw text,
    which can quote the file's content, goes to DEBUG only."""
    from unified_pipeline.core.template_boilerplate import _load_phrases

    bad = tmp_path / "phrases.json"
    bad.write_text('{"instructions": "SENTINEL-not-a-list", "section_headers": []}')
    with caplog.at_level(logging.DEBUG, logger="unified_pipeline.core.template_boilerplate"):
        assert _load_phrases(bad) == (frozenset(), frozenset())
    above_debug = [r.getMessage() for r in caplog.records if r.levelno > logging.DEBUG]
    assert any("unavailable" in m and ": ValueError;" in m for m in above_debug)
    assert not any("is not a list of strings" in m for m in above_debug)
    assert any(r.levelno == logging.DEBUG and "is not a list of strings" in r.getMessage()
               for r in caplog.records)


# --- #2068: a template label the source wrapped over two lines -----------------

_AWARD_SOURCE = "award source: (funding agency \u2013 federal, foundation, industry; type of grant)"


@pytest.mark.parametrize("first, second, label, answer", [
    # The label column's line break falls inside the label; the answer sits
    # beside its first line. Another revision's comma for the dash still reads.
    ("Award Source: (funding agency, federal, Larchmont Trust",
     "foundation, industry; type of grant)*", _AWARD_SOURCE, "Larchmont Trust"),
    ("Award Source: (funding agency \u2013 federal,\tLarchmont Trust (pilot).",
     "foundation, industry; type of grant)*", _AWARD_SOURCE, "Larchmont Trust (pilot)."),
    # A table row whose label cell breaks: the answer follows the cell separator.
    ("Award Source: | Larchmont Trust", "(funding agency, type of grant)",
     "award source (funding agency, type of grant)", "Larchmont Trust"),
    # A one-word tail, and no answer written.
    ("Non-financial support (e.g. drugs or services", "provided):",
     "non-financial support (e.g., drugs or services provided)", ""),
    # The hint under a label is the label's own second line.
    ("Duration of support: 2031-2034", "(mm/yyyy-mm/yyyy)",
     "duration of support (mm/yyyy-mm/yyyy)", "2031-2034"),
])
def test_a_wrapped_template_label_is_read_with_its_answer(first, second, label, answer):
    assert wrapped_template_label(first, second) == (label, answer)


@pytest.mark.parametrize("first, second", [
    # The second line holds more than the label's closing words.
    ("Award Source: (funding agency, federal, Larchmont Trust",
     "foundation, industry; type of grant)* and a second funder"),
    # The second line is not the label's tail at all.
    ("Award Source: (funding agency, federal, Larchmont Trust", "Project title: Glade Study"),
    # The first line does not open with the rest of the label.
    ("Funded by a federal agency, Larchmont Trust", "foundation, industry; type of grant)*"),
    # A whole label on one line beside its answer is not wrapped.
    ("Award Source: (funding agency, federal, foundation, industry; type of grant)*", "Larchmont Trust"),
    # The second line ends as the label does but is not its closing words.
    ("Award Source: (funding agency, federal, Larchmont Trust", "a different kind of grant"),
    # A short label is never read as wrapped: "Current Research Funding" is
    # under the floor, and these are two lines of the CV's own.
    ("Current Research projects, 2031", "Funding"),
    # A protected heading is never read as wrapped, however long: this is
    # the CV's own section heading on two lines, and nothing is its answer.
    ("Postdoctoral Training (include Glade Hospital", "residency/fellowships)"),
    ("Peer-reviewed research Glade Study, 2031", "articles"),
    # One opening word is not enough to call what follows it an answer.
    ("Name Rowan Example", "of Principal Investigator:"),
    ("", "foundation, industry; type of grant)*"),
    ("Award Source: (funding agency, federal, Larchmont Trust", ""),
])
def test_lines_that_are_not_one_wrapped_label_are_left_alone(first, second):
    assert wrapped_template_label(first, second) is None


def test_wrapped_labels_are_found_among_an_entry_s_tab_joined_lines():
    text = ("Award Source: (funding agency, federal, Larchmont Trust\t"
            "foundation, industry; type of grant)*\tProject title: Glade Study\t"
            "Non-financial support (e.g. drugs or services\tprovided):")
    assert [(found.label.split(":")[0].split(" (")[0], found.answer)
            for found in wrapped_template_labels(text)] == [
        ("award source", "Larchmont Trust"), ("non-financial support", "")]
    assert wrapped_template_labels("Larchmont Trust\tGlade Study, 2031-2034") == []


def test_of_two_labels_one_line_pair_fits_the_longer_is_read(monkeypatch):
    # Two revisions of one label, the shorter's opening words the start of
    # the longer's (16 such pairs in the tracked phrase list). Read as the
    # shorter, the rest of the longer label would be the "answer".
    import unified_pipeline.core.template_boilerplate as tb
    shorter = "award source (type of grant awarded)"
    longer = "award source funding agency (type of grant awarded)"
    lines = ("Award Source funding agency: Larchmont Trust", "(type of grant awarded)")
    for known in ([shorter, longer], [longer, shorter]):
        monkeypatch.setattr(tb, "_WRAPPABLE_LABELS", tb._wrappable_labels(known))
        assert wrapped_template_label(*lines) == (longer, "Larchmont Trust")


@pytest.mark.parametrize("text, wanted, held", [
    ("Larchmont Trust (R01 ZZ000000)", "r01-zz000000", True),    # words, not punctuation or case
    ("The Larchmont Trust, New York", "Larchmont Trust", True),
    ("Larchmont Trust", "Larchmont Trust", True),
    ("Larchmont Hospital Fund", "PI", False),                    # letters inside a word
    ("Larchmont Trust 20315", "2031", False),                    # digits inside a number
    ("Trust for Larchmont", "Larchmont Trust", False),           # in order
    ("Larchmont Family Trust", "Larchmont Trust", False),        # unbroken
    ("Larchmont", "Larchmont Trust", False),
    ("Larchmont Trust", "", False),
    ("", "Larchmont Trust", False),
    ("Larchmont Trust", " - ", False),                           # no word to hold
])
def test_holds_words_compares_whole_words_in_an_unbroken_run(text, wanted, held):
    assert holds_words(text, wanted) is held
