"""Review-round-1 contract tests for `unified_pipeline/doctor/lints/extraction.py`
(PR #723, review threads 3916403496 and 3916473829).

T1 item 1 ("`lint_dedup_drops` returns strings, not findings"): the return
is one `_finding(...)` call with `suspect[:6]` as its evidence argument, so it
has always returned a one-element `list[dict]` (blamed to 5eb47a4, 2026-07-07,
before the #493 module split); `test_lint_dedup_drops_returns_structured_findings`
below pins the shape so a future edit cannot change it silently.

T1 item 2 / T2 item 1 (`_RENDERED_BUT_NOT_IN_RENDER_ROUTED_CODES` is a second,
hand-maintained routing source of truth): accepted as a real but pre-existing
and already-guarded design tradeoff (extraction.py's own comment discloses
it). Neither existing test in test_taxonomy_code_render_coverage.py iterates
the set's members programmatically against their render hooks --
`test_every_render_exception_code_has_a_documented_render_hook` below does.

Run:
    python3 -m pytest src/unified_pipeline/tests/test_doctor_extraction_lint_contracts.py -q -p no:cacheprovider
"""
import itertools
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.core.template_boilerplate import (  # noqa: E402
    is_near_template_instruction,
    is_template_instruction,
)
from unified_pipeline.core.text_norm import PROSE_MIN_LOWERCASE_WORDS  # noqa: E402
from unified_pipeline.doctor.lints import extraction as extraction_lints  # noqa: E402
from unified_pipeline.doctor.lints.extraction import (  # noqa: E402
    _FUNDING_SECTIONS,
    _MIN_EXACT_LEN,
    APPOINTMENT_TITLE_WARN_CHARS,
    _RENDERED_BUT_NOT_IN_RENDER_ROUTED_CODES,
    CLASSIFIED_UNRENDERED_WARN_ENTRIES,
    CLAUSE_SPAN_OUTSIDE,
    DEDUP_SAFE_CONTAINMENT,
    DEGREE_YEAR_LEAD,
    FIELD_EVIDENCE_MAX_VALUES,
    FIELD_EVIDENCE_VALUE_CHARS,
    FOOTER_MIN_ENTRIES,
    GRANT_FACT_MISSING,
    GRANT_FACT_NOT_IN_SOURCE,
    GRANT_FACT_WRONG_SLOT,
    GRANT_FACTS_MAX_LISTED,
    GRANT_ORPHAN_MIN_WORDS,
    GRANT_SOURCE_MIN_CHARS,
    GRANT_TITLE_MIN_CHARS,
    IMPLAUSIBLE_YEAR_CEILING,
    IMPLAUSIBLE_YEAR_FLOOR,
    INVENTED_RECORD_LICENSURE_CODE,
    INVENTED_RECORD_MIN_VALUES,
    MULTI_RECORD_MIN_NEW,
    MULTI_RECORD_NEW_SHARE,
    OPENING_DATE,
    OPENING_NUMBERED,
    OPENING_OTHER,
    RECORD_CUT_SEVERITY,
    UNDER_EXTRACTION_MAX_PCT,
    UNDER_EXTRACTION_MIN_CHARS,
    UNDER_EXTRACTION_MIN_RECORDS,
    WRONG_SLOT_TOTAL_AS_ANNUAL,
    WRONG_SLOT_YEARLY_AS_TOTAL,
    _alphanumeric_tokens,
    _entry_rendered,
    _entry_status,
    _is_invented_record,
    _list_entry,
    _nonempty_field_values,
    _reads_as_sentence,
    _record_opening,
    _rendered_row_value_sets,
    _shared_entry_pieces,
    _short_end_year,
    journal_name_shapes,
    lint_appointment_title_overlong,
    lint_bucket_status,
    lint_classified_unrendered,
    lint_cross_entry_value,
    lint_dedup_drops,
    lint_dedup_merged,
    lint_footer_in_record,
    lint_grant_boundary,
    lint_grant_bucket,
    lint_implausible_year,
    lint_invented_records,
    lint_journal_name_joined,
    lint_multi_record_coverage,
    lint_offschema_fields,
    lint_orphaned_fragments,
    lint_record_boundary,
    lint_role_consistency,
    lint_grant_facts,
    owner_pi_role_empty_tables,
    lint_span_count,
    lint_record_cut_in_two,
    lint_fanned_mentee_records,
    lint_stage3b_duplicate_drops,
    lint_under_extraction,
    lint_wrong_start_date,
    lint_year_not_in_source,
)
from unified_pipeline.doctor.shared import (  # noqa: E402
    _LINE_SENTINEL,
    SubpointText,
    _haystacks,
    _piece_in_template,
    _template_haystack,
    docx_body_blocks,
)
from unified_pipeline.segmentation_regression import _norm  # noqa: E402
from unified_pipeline.stage3b.io import GROUP_YEAR_KEY  # noqa: E402
from unified_pipeline.stage4.owner_name import (  # noqa: E402
    OWNER_CONTACT_SOURCE_HEADER_FOOTER,
    OWNER_CONTACT_SOURCE_KEY,
)
from unified_pipeline.stage4.schemas import STAGE4_BATCH_SIZE, STAGE4_RECORDS_KEY  # noqa: E402
from unified_pipeline.stage6.sections.research_support import (  # noqa: E402
    ANNUAL_COSTS_LABEL,
    AWARD_SOURCE_LABEL,
    DURATION_LABEL,
    PI_NAME_LABEL,
    PROJECT_TITLE_LABEL,
    TOTAL_AWARD_LABEL,
    TOTAL_REQUESTED_LABEL,
    YOUR_ROLE_LABEL,
)

# ==========================================================================
# D1 (T1.1) -- lint_dedup_drops returns structured findings, not strings.

def test_lint_dedup_drops_returns_structured_findings():
    poorly_covered = {"dedup_decisions": [
        {"code": "N1", "metric": "jaccard",
         "dropped_text": "alpha beta gamma delta", "kept_text": "alpha"},
    ]}
    result = lint_dedup_drops(poorly_covered)
    assert len(result) == 1
    finding = result[0]
    assert isinstance(finding, dict)
    # Shape per doctor/shared.py's _finding().
    assert set(finding.keys()) == {"lint", "severity", "message", "evidence",
                                   "status", "reason"}
    assert finding["lint"] == "dedup_drops"
    assert finding["severity"] == "WARN"
    assert isinstance(finding["message"], str)
    assert isinstance(finding["evidence"], list)
    assert all(isinstance(item, str) for item in finding["evidence"])

    # No suspects at all -> [].
    assert lint_dedup_drops({"dedup_decisions": []}) == []

    # A drop fully covered by the kept entry is not a suspect -> [].
    well_covered = {"dedup_decisions": [
        {"code": "N1", "metric": "jaccard",
         "dropped_text": "alpha beta", "kept_text": "alpha beta"},
    ]}
    assert lint_dedup_drops(well_covered) == []

    # 7 suspects: a WARN lists every one (#666), the message counts all 7.
    seven = {"dedup_decisions": [
        {"code": f"N{i}", "metric": "jaccard",
         "dropped_text": f"alpha{i} beta{i} gamma{i} delta{i}",
         "kept_text": f"alpha{i}"}
        for i in range(7)
    ]}
    result7 = lint_dedup_drops(seven)
    assert len(result7) == 1
    assert len(result7[0]["evidence"]) == 7
    assert "7 dedup drop(s)" in result7[0]["message"]


# ==========================================================================
# D2 (T1.2 / T2.1) -- the render-exception set is a second source of truth
# by design (extraction.py's own comment discloses it); pin every member
# against the render hook it depends on, the way the two existing tests in
# test_taxonomy_code_render_coverage.py pin the set as a whole but do not
# iterate its members individually against generate()'s source.

_EXCEPTION_HOOKS = {
    "E": "self._fill_passthrough_sections(",
    "G": "self._fill_passthrough_sections(",
    "J": "self._fill_passthrough_sections(",
}


def test_every_render_exception_code_has_a_documented_render_hook():
    assert set(_EXCEPTION_HOOKS) == _RENDERED_BUT_NOT_IN_RENDER_ROUTED_CODES, (
        "a code was added to or removed from "
        "_RENDERED_BUT_NOT_IN_RENDER_ROUTED_CODES without updating this "
        "test's hook map -- add its render hook here")
    src = (_SRC / "unified_pipeline" / "stage_6_word_template.py").read_text()
    for code, hook in _EXCEPTION_HOOKS.items():
        assert hook in src, (
            f"{code}'s render hook {hook!r} is gone from generate() -- if "
            f"{code} no longer renders, remove it from "
            "_RENDERED_BUT_NOT_IN_RENDER_ROUTED_CODES so "
            "lint_taxonomy_code_coverage catches the gap")


# ==========================================================================
# D3 (T2.2) / D6 (T2.6, bucket_status half) -- lint_bucket_status verdicts.

_FUNDING_TITLES = dict(_FUNDING_SECTIONS)


def _blocks_under(code, text):
    """One rendered funding subsection: its real header title from
    _FUNDING_SECTIONS, followed by one content paragraph."""
    return [("p", _FUNDING_TITLES[code].title()), ("p", text)]


def test_lint_bucket_status_skips_when_unlocatable_under_any_bucket():
    # Status implies a rebucket (M2A -> M2B), but the entry text is too
    # short to verify under any bucket (all three verdicts None) -> no
    # finding, output is empty so every bucket's haystack is empty too.
    stage4 = {"entries": [
        {"taxonomy_code": "M2A", "element_idx_start": 1,
         "text": "Pending review.",
         "extracted_fields": {"status": "Completed"}},
    ]}
    assert lint_bucket_status(stage4, []) == []


_LOCATABLE_GRANT_TEXT = ("Alpha Grant Foundation Study of Longevity "
                          "Research Program")


def test_lint_bucket_status_warns_when_rendered_under_the_wrong_bucket():
    # Same entry, now locatable: status implies M2B but it actually
    # rendered under M2A -> one WARN naming M2A.
    stage4 = {"entries": [
        {"taxonomy_code": "M2A", "element_idx_start": 5,
         "text": _LOCATABLE_GRANT_TEXT,
         "extracted_fields": {"status": "Completed"}},
    ]}
    findings = lint_bucket_status(stage4, _blocks_under("M2A", _LOCATABLE_GRANT_TEXT))
    assert len(findings) == 1
    message = findings[0]["message"]
    assert "M2B" in message and "M2A" in message
    assert "current research funding" in message


def test_lint_bucket_status_unrecognised_extracted_status_does_not_mask_text():
    # Stage 4's stray value ("Awarded") must not hide the text's "Not funded".
    stage4 = {"entries": [
        {"taxonomy_code": "M2A", "element_idx_start": 7,
         "text": _LOCATABLE_GRANT_TEXT + "\nStatus: Not funded",
         "extracted_fields": {"status": "Awarded"}},
    ]}
    findings = lint_bucket_status(
        stage4, _blocks_under("M2A", _LOCATABLE_GRANT_TEXT))
    assert len(findings) == 1
    assert "M2C" in findings[0]["message"]


def test_lint_bucket_status_silent_when_rebucketed_correctly():
    # Rendered under the bucket the status implies (M2B) -> stage 6 already
    # rebucketed it correctly, no finding.
    stage4 = {"entries": [
        {"taxonomy_code": "M2A", "element_idx_start": 5,
         "text": _LOCATABLE_GRANT_TEXT,
         "extracted_fields": {"status": "Completed"}},
    ]}
    findings = lint_bucket_status(stage4, _blocks_under("M2B", _LOCATABLE_GRANT_TEXT))
    assert findings == []


def test_lint_bucket_status_warns_when_target_unlocatable_but_another_bucket_hits():
    # D6 mixed verdict case: the target bucket (M2B) is unlocatable (None,
    # not False), but the entry IS locatable under a different bucket
    # (M2A) -- must still warn, and must name the bucket it actually found
    # it under, not the unlocatable target.
    text = "Award 12345 total 67890 sum"  # only 2 long-word tokens: unverifiable via the token path
    stage4 = {"entries": [
        {"taxonomy_code": "M2C", "element_idx_start": 9, "text": text,
         "extracted_fields": {"status": "Completed"}},
    ]}
    findings = lint_bucket_status(stage4, _blocks_under("M2A", text))
    assert len(findings) == 1
    assert "M2A" in findings[0]["message"]


# ==========================================================================
# D4 (T2.3) -- _entry_status: what the status label regex actually captures.

@pytest.mark.parametrize("entry,expected", [
    ({"text": "Status: Funded"}, "Funded"),
    ({"text": "status - Not funded"}, "Not funded"),
    # The capture runs to the next '|' or newline, not to the first hyphen.
    ({"text": "Status: Funded - 2020"}, "Funded - 2020"),
    ({"text": "Status: Funded | PI: Smith"}, "Funded"),
    ({"text": "Some header line\nStatus: Pending review\nmore text"},
     "Pending review"),
    # A recognised extracted_fields.status wins over any text label (#720).
    ({"text": "Status: Funded", "extracted_fields": {"status": "Completed"}},
     "Completed"),
    ({"text": "Status: Completed",
      "extracted_fields": {"status": "Under review"}}, "Under review"),
    ({"text": "x", "extracted_fields": {"status": "Not funded"}}, "Not funded"),
    # An unrecognised extracted status falls back to the text label (#720).
    ({"text": "Status: Not funded", "extracted_fields": {"status": "Awarded"}},
     "Not funded"),
    ({"text": "Status: Pending review",
      "extracted_fields": {"status": "zzz"}}, "Pending review"),
    # Unrecognised and no text label: nothing to report.
    ({"text": "no label", "extracted_fields": {"status": "zzz"}}, None),
    ({"text": "Status: Funded", "extracted_fields": {"status": ""}}, "Funded"),
    ({"text": "No label here at all"}, None),
])
def test_entry_status_label_extraction(entry, expected):
    assert _entry_status(entry) == expected


# ==========================================================================
# D5 (T2.5) -- adversarial _entry_rendered cases.

def test_entry_rendered_whitespace_and_punctuation_differences_still_match():
    entry_text = ("A Longitudinal Study of Diabetes Outcomes in Rural "
                  "Populations")
    rendered_blocks = [
        ("p", "A   Longitudinal Study of Diabetes Outcomes, in Rural "
              "Populations!!!"),
    ]
    h = _haystacks(rendered_blocks)
    assert _entry_rendered(entry_text, h.text, h.tokens) is True


def test_entry_rendered_low_overlap_long_entry_is_definitively_false():
    entry_text = ("Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel India "
                  "Juliet")
    unrelated_blocks = [
        ("p", "Kilo Lima Mike November Oscar Papa Quebec Romeo Sierra "
              "Tango"),
    ]
    h = _haystacks(unrelated_blocks)
    assert _entry_rendered(entry_text, h.text, h.tokens) is False


def test_entry_rendered_single_long_word_is_unverifiable():
    entry_text = "Pneumonoultramicroscopicsilicovolcanoconiosis"
    h = _haystacks([("p", "unrelated text here")])
    assert _entry_rendered(entry_text, h.text, h.tokens) is None


_BOILERPLATE_HAYSTACK_BLOCKS = [
    ("p", "Jane Smith, MD is affiliated with the Department of "
          "Medicine at a different institution entirely, working on "
          "unrelated topics."),
]


def test_entry_rendered_shared_institutional_boilerplate_is_not_rendered():
    """#744: 'Department of Medicine' occurs in two entries of the document,
    so its verbatim hit in an unrelated paragraph is not evidence."""
    siblings = [{"text": "Department of Medicine"},
                {"text": "Department of Medicine\nDivision of Cardiology"}]
    shared = _shared_entry_pieces(siblings)
    h = _haystacks(_BOILERPLATE_HAYSTACK_BLOCKS)
    assert _entry_rendered("Department of Medicine", h.text, h.tokens,
                           shared) is False


def test_entry_rendered_unshared_short_piece_still_counts_as_rendered():
    """Control for the above: with no sibling repeating the piece (and the
    piece absent from the template) the verbatim hit still counts."""
    shared = _shared_entry_pieces([{"text": "Department of Medicine"},
                                   {"text": "Division of Cardiology"}])
    h = _haystacks(_BOILERPLATE_HAYSTACK_BLOCKS)
    assert _entry_rendered("Department of Medicine", h.text, h.tokens,
                           shared) is True


def test_entry_rendered_template_scaffolding_piece_is_not_rendered():
    """#744: 'Full Name of Board' is a cell of the pristine WCM template, so
    finding it in the output proves nothing about this entry."""
    h = _haystacks([("p", "Certified by the Full Name of Board of Surgery")])
    assert _entry_rendered("Full Name of Board", h.text, h.tokens) is False


def test_shared_entry_pieces_counts_distinct_entries_not_occurrences():
    """One entry repeating a fragment twice is one entry: not shared."""
    entries = [{"text": "Department of Medicine\nDepartment of Medicine"},
               {"text": "Unrelated Other Entry Text Here"}]
    assert _shared_entry_pieces(entries) == frozenset()


def test_shared_entry_pieces_identical_text_duplicates_are_not_boilerplate():
    """Two entries with identical text are one record listed twice (stage 4
    dedups them), so their common pieces are content, not boilerplate."""
    entries = [{"text": "Ad hoc Reviewer, Journal of Neurosurgery"},
               {"text": "Ad hoc Reviewer, Journal of Neurosurgery"}]
    assert _shared_entry_pieces(entries) == frozenset()


def test_entry_rendered_boilerplate_label_with_short_value_is_unverifiable():
    """A template label plus a value too short to be a piece: the value is
    content _entry_rendered cannot see, so the verdict is None, not False."""
    h = _haystacks([("p", "Office telephone: on file")])
    assert _entry_rendered("Office telephone: | 212 555 0100",
                           h.text, h.tokens) is None


def test_entry_rendered_boilerplate_piece_absent_from_output_stays_unverifiable():
    """The discount only revokes a hit that made the entry look rendered; a
    shared piece the output never contained is no more definitive than before."""
    shared = _shared_entry_pieces([{"text": "Epic Implementation team"},
                                   {"text": "Epic Implementation team\nLead"}])
    h = _haystacks([("p", "Unrelated paragraph about something else")])
    assert _entry_rendered("Epic Implementation team", h.text, h.tokens,
                           shared) is None


def test_entry_rendered_distinctive_piece_absent_beside_boilerplate_hit_is_unverifiable():
    """A boilerplate hit does not make an entry lost when another piece is
    distinctive: that piece is simply absent, which (with too few tokens) is
    the pre-#744 'cannot verify' answer."""
    text = "Department of Medicine\nab cd ef gh ij kl mn op"
    shared = _shared_entry_pieces([{"text": "Department of Medicine"},
                                   {"text": text}])
    h = _haystacks(_BOILERPLATE_HAYSTACK_BLOCKS)
    assert _entry_rendered(text, h.text, h.tokens, shared) is None


def test_entry_rendered_template_piece_matches_inside_a_longer_template_line():
    """The template check is containment: an entry piece is a 40-char prefix
    of a longer template paragraph, not a whole line. The output glues the
    words so only the verbatim piece, never a token, could vouch for it."""
    text = "Percent Effort and Institutional Responsibilities"
    h = _haystacks([("p", "PercentEffortandInstitutionalResponsibilities")])
    assert _entry_rendered(text, h.text, h.tokens) is False


def test_template_piece_must_sit_inside_one_template_line():
    """A piece spanning the end of one template line and the start of the
    next is not scaffolding: 5 farm pieces match only across a boundary."""
    lines = _template_haystack().split(_LINE_SENTINEL)
    spans = [a[-8:] + b[:8] for a, b in zip(lines, lines[1:])
             if len(a) >= 8 and len(b) >= 8]
    spans = [p for p in spans
             if p not in _template_haystack().replace(_LINE_SENTINEL, "|")]
    assert spans
    assert not any(_piece_in_template(p) for p in spans)


def test_lint_bucket_status_does_not_trust_a_shared_boilerplate_hit():
    """#744 at bucket_status: the entry's only piece also opens a sibling
    entry, so its verbatim hit under the target bucket is not evidence."""
    text = "Department of Medicine"
    stage4 = {"entries": [
        {"taxonomy_code": "M2A", "element_idx_start": 5, "text": text,
         "extracted_fields": {"status": "Completed"}},
        {"taxonomy_code": "M2A", "element_idx_start": 6,
         "text": text + "\nDivision of Cardiology"},
    ]}
    findings = lint_bucket_status(stage4, _blocks_under("M2B", text))
    assert len(findings) == 1
    assert "no funding heading at all" in findings[0]["message"]


# ==========================================================================
# D6 (T2.6) -- None/False/True semantics at lint_classified_unrendered.

_UNVERIFIABLE_TEXT = "Pending review."
_UNRENDERED_TEXT = ("Distinguished Career Achievement Award for Excellence "
                    "in Translational Science")
_RENDERED_TEXT = ("Groundbreaking Multicenter Trial of Novel Cardiac "
                  "Regeneration Therapy")
_OUTPUT_BLOCKS = [("p", "SOME HEADER"), ("p", _RENDERED_TEXT)]


def _entries(*texts, code="X"):
    return {"entries": [
        {"text": t, "taxonomy_code": code, "element_type": "paragraph"}
        for t in texts
    ]}


def test_lint_classified_unrendered_silent_when_all_entries_unverifiable():
    findings = lint_classified_unrendered(
        _entries(_UNVERIFIABLE_TEXT), _OUTPUT_BLOCKS)
    assert findings == []


def test_lint_classified_unrendered_warns_on_false_plus_none():
    findings = lint_classified_unrendered(
        _entries(_UNVERIFIABLE_TEXT, _UNRENDERED_TEXT), _OUTPUT_BLOCKS)
    assert len(findings) == 1
    assert "2 classified" in findings[0]["message"]


def test_lint_classified_unrendered_skips_m1_the_research_summary_replaces():
    """YTPMZK: stage 6 renders the research summary in place of M1's own
    text, so M1 never renders verbatim when the summary does -- and goes to
    the Appendix, where it IS seen, when it doesn't. The same unrendered text
    under any other code is still flagged."""
    assert lint_classified_unrendered(_entries(_UNRENDERED_TEXT, code="M1"), _OUTPUT_BLOCKS) == []
    assert len(lint_classified_unrendered(_entries(_UNRENDERED_TEXT, code="M2A"), _OUTPUT_BLOCKS)) == 1


def test_lint_classified_unrendered_does_not_trust_a_shared_boilerplate_hit():
    """#744 at the lint: two 3b entries share the piece 'Department of
    Medicine'; the output holds only that piece, so neither code's entry has
    real evidence and both codes are flagged (pre-fix: [])."""
    stage3b = {"entries": [
        {"text": "Department of Medicine", "taxonomy_code": "C",
         "element_type": "paragraph"},
        {"text": "Department of Medicine\nDivision of Cardiology",
         "taxonomy_code": "D", "element_type": "paragraph"},
    ]}
    findings = lint_classified_unrendered(
        stage3b, [("p", "Department of Medicine")])
    assert sorted(f["message"].split(":")[0] for f in findings[1:]) == [
        "taxonomy code C", "taxonomy code D"]


def test_lint_classified_unrendered_silent_when_any_entry_verified_rendered():
    findings = lint_classified_unrendered(
        _entries(_RENDERED_TEXT, _UNRENDERED_TEXT), _OUTPUT_BLOCKS)
    assert findings == []


# ==========================================================================
# D7 (T2.4) -- exact thresholds.

def test_dedup_safe_containment_exact_boundary():
    assert DEDUP_SAFE_CONTAINMENT == 0.9
    dropped = " ".join(f"tok{i}" for i in range(10))
    kept_90pct = " ".join(f"tok{i}" for i in range(9))   # 9/10 = 0.9
    kept_80pct = " ".join(f"tok{i}" for i in range(8))   # 8/10 = 0.8
    report_90 = {"dedup_decisions": [
        {"code": "A", "metric": "j", "dropped_text": dropped,
         "kept_text": kept_90pct}]}
    report_80 = {"dedup_decisions": [
        {"code": "A", "metric": "j", "dropped_text": dropped,
         "kept_text": kept_80pct}]}
    assert lint_dedup_drops(report_90) == []          # exactly at the safe line
    assert len(lint_dedup_drops(report_80)) == 1       # just below -> suspect


def _distinctive_missing_entry(i):
    return {"text": (f"Distinguished Career Achievement Award Number {i} "
                     "for Excellence in Translational Science Research"),
            "taxonomy_code": "X", "element_type": "paragraph"}


@pytest.mark.parametrize("lost,expected_severity", [
    (CLASSIFIED_UNRENDERED_WARN_ENTRIES - 1, "INFO"),
    (CLASSIFIED_UNRENDERED_WARN_ENTRIES, "WARN"),
    (CLASSIFIED_UNRENDERED_WARN_ENTRIES + 1, "WARN"),
])
def test_classified_unrendered_warn_entries_boundary(lost, expected_severity):
    assert CLASSIFIED_UNRENDERED_WARN_ENTRIES == 2
    stage3b = {"entries": [_distinctive_missing_entry(i) for i in range(lost)]}
    findings = lint_classified_unrendered(stage3b, _OUTPUT_BLOCKS)
    assert len(findings) == 1
    assert findings[0]["severity"] == expected_severity


def test_classified_unrendered_one_run_level_warn_over_per_code_info():
    """#719: several codes lost -> ONE run-level finding carries the magnitude
    severity (entries lost across all codes, #438) and each per-code finding
    is INFO evidence. Pre-fix every per-code finding was stamped WARN, so the
    code that lost one entry read WARN because code A lost three."""
    lost_a = [_distinctive_missing_entry(i) for i in range(3)]
    lost_b = [{**_distinctive_missing_entry(9), "taxonomy_code": "B"}]
    for e in lost_a:
        e["taxonomy_code"] = "A"
    findings = lint_classified_unrendered(
        {"entries": lost_a + lost_b}, _OUTPUT_BLOCKS)
    run_level, *per_code = findings
    assert run_level["lint"] == "classified_unrendered"
    assert run_level["severity"] == "WARN"
    assert run_level["message"] == ("4 classified entries across 2 taxonomy "
                                    "codes appear nowhere in the output document")
    assert run_level["evidence"] == ["taxonomy code A", "taxonomy code B"]
    assert [f["message"].split(":")[0] for f in per_code] == [
        "taxonomy code A", "taxonomy code B"]
    assert [f["severity"] for f in per_code] == ["INFO", "INFO"]


def test_classified_unrendered_run_level_finding_tracks_the_magnitude(monkeypatch):
    """#719: the run-level finding's severity is the #438 magnitude, not a
    fixed WARN -- below the entries-lost threshold it is INFO too. The
    threshold is raised because two lost codes already meet the real one."""
    import unified_pipeline.doctor.lints.extraction as extraction
    monkeypatch.setattr(extraction, "CLASSIFIED_UNRENDERED_WARN_ENTRIES", 3)
    stage3b = {"entries": [{**_distinctive_missing_entry(i), "taxonomy_code": c}
                           for i, c in enumerate("AB")]}
    findings = lint_classified_unrendered(stage3b, _OUTPUT_BLOCKS)
    assert [f["severity"] for f in findings] == ["INFO", "INFO", "INFO"]


_UNDER_EXTRACTION_RECORD_LINE = ("{year} Distinguished award for excellence "
                                 "in service to community broadly and "
                                 "repeatedly.")


def _padded_under_extraction_text(n_records, target_len):
    lines = [_UNDER_EXTRACTION_RECORD_LINE.format(year=2000 + i)
             for i in range(n_records)]
    text = "\n".join(lines)
    assert len(text) <= target_len, "record lines alone exceed target_len"
    pad = target_len - len(text)
    if pad > 0:
        text = text + "\n" + ("z" * (pad - 1))
    assert len(text) == target_len
    return text


def _under_extraction_entry(pct, total_len, n_records):
    return {"element_type": "paragraph", "element_idx_start": 1,
            "extraction_coverage": {"extraction_coverage_percent": pct},
            "text": _padded_under_extraction_text(n_records, total_len)}


def test_under_extraction_max_pct_boundary():
    assert UNDER_EXTRACTION_MAX_PCT == 40.0
    below = _under_extraction_entry(UNDER_EXTRACTION_MAX_PCT - 0.01,
                                    UNDER_EXTRACTION_MIN_CHARS + 50, 3)
    at = _under_extraction_entry(UNDER_EXTRACTION_MAX_PCT,
                                 UNDER_EXTRACTION_MIN_CHARS + 50, 3)
    assert len(lint_under_extraction({"entries": [below]})) == 1
    assert lint_under_extraction({"entries": [at]}) == []  # >= threshold is excluded


def test_under_extraction_min_chars_boundary():
    assert UNDER_EXTRACTION_MIN_CHARS == 800
    at = _under_extraction_entry(30.0, UNDER_EXTRACTION_MIN_CHARS, 3)
    above = _under_extraction_entry(30.0, UNDER_EXTRACTION_MIN_CHARS + 1, 3)
    assert lint_under_extraction({"entries": [at]}) == []  # <= threshold is excluded
    assert len(lint_under_extraction({"entries": [above]})) == 1


def test_under_extraction_min_records_boundary():
    assert UNDER_EXTRACTION_MIN_RECORDS == 2
    below = _under_extraction_entry(30.0, UNDER_EXTRACTION_MIN_CHARS + 50,
                                    UNDER_EXTRACTION_MIN_RECORDS - 1)
    at = _under_extraction_entry(30.0, UNDER_EXTRACTION_MIN_CHARS + 50,
                                 UNDER_EXTRACTION_MIN_RECORDS)
    assert lint_under_extraction({"entries": [below]}) == []  # < threshold is excluded
    assert len(lint_under_extraction({"entries": [at]})) == 1


def test_under_extraction_leaves_out_lines_a_sub_point_delivers():
    # #1205: the record lines a tracked-deleted sub-point offers are delivered
    # for review. Without them the entry is under the size bar, so it is not
    # flagged; a sub-point holding other text changes nothing.
    from unified_pipeline.doctor.shared import subpoint_text

    entry = _under_extraction_entry(30.0, UNDER_EXTRACTION_MIN_CHARS + 50, 3)
    lines = [line for line in entry["text"].split("\n") if line.strip()]
    assert lint_under_extraction({"entries": [entry]}, subpoint_text(lines)) == []
    other = subpoint_text(["Unrelated committee service for the example society board"])
    assert len(lint_under_extraction({"entries": [entry]}, other)) == 1
    assert len(lint_under_extraction({"entries": [entry]}, None)) == 1


def test_under_extraction_leaves_out_only_its_own_sub_points_lines():
    # #1205: once the render records whose each sub-point is, the same lines
    # offered under another entry are not this entry's, so it is flagged.
    from unified_pipeline.doctor.shared import subpoint_text
    from unified_pipeline.stage6.supplementary import SubpointPlacement

    entry = _under_extraction_entry(30.0, UNDER_EXTRACTION_MIN_CHARS + 50, 3)
    lines = tuple(line for line in entry["text"].split("\n") if line.strip())
    own = subpoint_text(list(lines), (SubpointPlacement(1, "D1", lines),))
    assert lint_under_extraction({"entries": [entry]}, own) == []
    another = subpoint_text(list(lines), (SubpointPlacement(2, "D1", lines),))
    assert len(lint_under_extraction({"entries": [entry]}, another)) == 1



def _stage4_records_entry(code, field):
    """An entry whose two stage-4 records carry its whole text; its own
    field (the last record, as stage 4 leaves it) carries one line."""
    text = _padded_under_extraction_text(4, UNDER_EXTRACTION_MIN_CHARS + 50)
    lines = text.split("\n")
    records = [{field: "\n".join(lines[:2])}, {field: "\n".join(lines[2:])}]
    return {"element_type": "paragraph", "element_idx_start": 1, "taxonomy_code": code,
            "text": text, "extracted_fields": {**records[-1], STAGE4_RECORDS_KEY: records},
            "extraction_coverage": {"extraction_coverage_percent": 100.0}}


def test_under_extraction_ignores_stage4_records_no_renderer_writes():
    """#1299: T has no fan-out renderer, so its stage-4 records never
    render and must not count toward coverage."""
    entry = _stage4_records_entry("T", "title")
    entry["extracted_fields"] = {"title": "zz", STAGE4_RECORDS_KEY:
                                 entry["extracted_fields"][STAGE4_RECORDS_KEY]}
    assert len(lint_under_extraction({"entries": [entry]})) == 1


def test_under_extraction_credits_stage4_records_that_fan_out():
    assert lint_under_extraction({"entries": [_stage4_records_entry("H", "award_name")]}) == []


_OVERLAP_WORDS = [''.join(c) for c in itertools.islice(
    itertools.product('abcdefghijklmnopqrstuvwxyz', repeat=5), 100)]
_OVERLAP_ENTRY_TEXT = " ".join(_OVERLAP_WORDS)


def _overlap_haystack(matched_n):
    # Reversed order so the entry's own leading squashed piece (its first
    # ~8 words) never appears as a literal substring here -- this isolates
    # the token-overlap path from verbatim containment.
    matched = list(reversed(_OVERLAP_WORDS[:matched_n]))
    return _haystacks([("p", "SOME HEADER"),
                       ("p", " ".join(matched) + " filler filler filler")])


def test_entry_rendered_token_overlap_exact_boundary():
    from unified_pipeline.doctor.shared import RENDER_TOKEN_OVERLAP
    assert RENDER_TOKEN_OVERLAP == 0.7
    at_boundary = _overlap_haystack(70)     # 70/100 = 0.70
    just_below = _overlap_haystack(69)      # 69/100 = 0.69
    assert _entry_rendered(_OVERLAP_ENTRY_TEXT, at_boundary.text,
                           at_boundary.tokens) is True
    assert _entry_rendered(_OVERLAP_ENTRY_TEXT, just_below.text,
                           just_below.tokens) is False


# ==========================================================================
# D8 (T2.7) -- dedup tokenization: repetition, Unicode, digits, punctuation.

def test_alphanumeric_tokens_repeated_tokens_keep_multiplicity():
    # #718: the token view is a multiset, so a dropped entry that repeats a
    # token is NOT fully covered by a kept entry that says it once.
    dropped = {"code": "A", "metric": "j",
              "dropped_text": "grant grant grant", "kept_text": "grant"}
    result = lint_dedup_drops({"dedup_decisions": [dropped]})
    assert len(result) == 1
    assert "33% covered" in result[0]["evidence"][0]
    assert _alphanumeric_tokens("grant grant grant") == Counter({"grant": 3})
    assert _alphanumeric_tokens("grant") == Counter({"grant": 1})


def test_lint_dedup_drops_repeated_tokens_fully_present_still_safe():
    # The true-duplicate case is unchanged: same multiset -> 100%.
    same = {"code": "A", "metric": "j",
            "dropped_text": "grant grant funded", "kept_text": "funded grant grant x"}
    assert lint_dedup_drops({"dedup_decisions": [same]}) == []


# #666: a fully-covered drop whose extracted name differs from the kept entry's
# and is on the page as no cell of its own.

def _named_decision(dropped_name, kept_name):
    return {"code": "Q4D", "metric": "containment=1.00",
            "dropped_text": dropped_name, "kept_text": kept_name,
            "dropped_fields": {"journal_name": dropped_name},
            "kept_fields": {"journal_name": kept_name}}


def _committee_decision(dropped_name, kept_name, metric="containment=1.00"):
    return {"code": "P", "metric": metric,
            "dropped_text": dropped_name, "kept_text": kept_name,
            "dropped_fields": {"committee_name": dropped_name},
            "kept_fields": {"committee_name": kept_name}}


def test_dedup_drops_info_when_dropped_name_absent_from_page():
    """A name the kept one extends at its end may be the same body
    reworded, so it stays INFO."""
    report = {"dedup_decisions": [_committee_decision(
        "Example Committee", "Example Committee, Example Chapter")]}
    blocks = [("p", "Member"), ("table", "Example Committee, Example Chapter\nMember")]
    result = lint_dedup_drops(report, blocks)
    assert len(result) == 1
    assert result[0]["severity"] == "INFO" and result[0]["lint"] == "dedup_drops"
    assert result[0]["evidence"][0].startswith("P (")


def test_dedup_drops_warns_on_another_journal_absent_from_page():
    """A journal list's entry is a bare name: a shorter name is another
    journal (YUYVIG WPJHYT-03), also when the dropped entry filled no field."""
    blocks = [("p", "Reviewer"), ("table", "European Example Optics\nJournal Reviewer")]
    named = _named_decision("Example Optics", "European Example Optics")
    unnamed = dict(named, dropped_fields={})
    for decision in (named, unnamed):
        result = lint_dedup_drops({"dedup_decisions": [decision]}, blocks)
        assert [f["severity"] for f in result] == ["WARN"]
        assert "journal_name names another record" in result[0]["evidence"][0]
    # a fragment sharing no word with the kept journal names no journal
    fragment = dict(unnamed, dropped_text="Reviewer",
                    kept_text="European Example Optics. Reviewer.")
    assert lint_dedup_drops({"dedup_decisions": [fragment]}, blocks[1:]) == []
    # nor does a leading article: it stays the INFO a reworded name gets
    article = _named_decision("Example Optics", "The Example Optics")
    result = lint_dedup_drops({"dedup_decisions": [article]}, blocks)
    assert [f["severity"] for f in result] == ["INFO"]
    # a blank extracted name is no name either, so it names no other journal
    blank = dict(fragment, dropped_fields={"journal_name": " "})
    assert "WARN" not in [f["severity"] for f in
                          lint_dedup_drops({"dedup_decisions": [blank]}, blocks[1:])]


def test_dedup_drops_quiet_on_a_name_of_filler_words_only():
    """A dropped name with no word but filler gives the insertion test
    nothing to place; it must not raise (run_doctor would drop the lint)."""
    decision = _drop("2031 Example Committee", "2031 Example Committee", code="P",
                     metric="containment=1.00", dropped_fields={"committee_name": "of the"},
                     kept_fields={"committee_name": "Example Committee"})
    result = lint_dedup_drops({"dedup_decisions": [decision]}, [("p", "x")])
    assert "WARN" not in [f["severity"] for f in result]


def test_dedup_drops_quiet_when_dropped_name_is_its_own_cell():
    report = {"dedup_decisions": [_named_decision("Example Optics", "European Example Optics")]}
    blocks = [("table", "European Example Optics\nExample Optics")]
    assert lint_dedup_drops(report, blocks) == []


def test_dedup_drops_quiet_when_names_match_after_normalisation():
    report = {"dedup_decisions": [_named_decision("Example Optics", "example  optics.")]}
    assert lint_dedup_drops(report, [("p", "unrelated")]) == []


def test_dedup_drops_info_needs_rendered_blocks_and_fields():
    report = {"dedup_decisions": [_named_decision("Example Optics", "European Example Optics")]}
    assert lint_dedup_drops(report) == []
    legacy = {"dedup_decisions": [{"code": "Q4D", "metric": "m",
                                   "dropped_text": "Example Optics",
                                   "kept_text": "European Example Optics"}]}
    assert lint_dedup_drops(legacy, [("p", "unrelated")]) == []


def test_dedup_drops_info_uses_institution_for_appointments():
    decision = {"code": "D2", "metric": "jaccard=0.82",
                "dropped_text": "Example Hospital Example Title 2001",
                "kept_text": "Example Hospital Center Example Title 2001",
                "dropped_fields": {"institution": "Example Hospital"},
                "kept_fields": {"institution": "Example Hospital Center"}}
    result = lint_dedup_drops({"dedup_decisions": [decision]},
                              [("table", "Example Hospital Center\nExample Title")])
    assert [f["severity"] for f in result] == ["INFO"]


def test_dedup_drops_quiet_when_only_the_dropped_entry_fills_a_name():
    decision = _named_decision("Example Optics", "European Example Optics")
    decision["kept_fields"] = {}
    assert lint_dedup_drops({"dedup_decisions": [decision]}, [("p", "x")]) == []


def test_dedup_drops_info_evidence_is_capped():
    report = {"dedup_decisions": [
        _committee_decision(f"Example Committee {n}", f"Example Committee {n} Letters")
        for n in range(extraction_lints.DEDUP_EVIDENCE_LIMIT + 3)]}
    result = lint_dedup_drops(report, [("p", "x")])
    assert len(result[0]["evidence"]) == extraction_lints.DEDUP_EVIDENCE_LIMIT
    assert str(extraction_lints.DEDUP_EVIDENCE_LIMIT + 3) in result[0]["message"]


def test_dedup_drops_reports_warn_and_info_together():
    poorly = {"code": "N1", "metric": "jaccard",
              "dropped_text": "alpha beta gamma delta", "kept_text": "alpha"}
    report = {"dedup_decisions": [poorly, _committee_decision(
        "Example Committee", "Example Committee, Example Chapter")]}
    result = lint_dedup_drops(report, [("p", "x")])
    assert [f["severity"] for f in result] == ["WARN", "INFO"]


# #666 (EBYSBC E4): a drop that names another occasion -- a month, a day, a
# part or a numeral the kept entry lacks -- is another record even when its
# words are all in the kept text. Synthetic dates and titles.

def _drop(dropped, kept, code="K4", metric="jaccard=0.95", **extra):
    return {"code": code, "metric": metric, "dropped_text": dropped,
            "kept_text": kept, **extra}


@pytest.mark.parametrize("dropped, kept", [
    # the same lecture in another month: every dropped word is in the kept text
    ("3/2031 Example grand rounds talk", "9/2031 Example grand rounds talk, 3 hours"),
    # another day of the same month, a two-digit year
    ("5/9/31 Example teaching session", "5/16/31 Example teaching session 9"),
])
def test_dedup_drops_warns_on_a_date_the_kept_entry_lacks(dropped, kept):
    result = lint_dedup_drops({"dedup_decisions": [_drop(dropped, kept)]})
    assert [f["severity"] for f in result] == ["WARN"]
    assert "a date the kept entry does not carry" in result[0]["evidence"][0]


def test_dedup_drops_quiet_when_the_kept_entry_carries_the_date():
    decision = _drop("3/2031 Example grand rounds talk",
                     "3/2031 Example grand rounds talk, Example Hospital")
    assert lint_dedup_drops({"dedup_decisions": [decision]}) == []


@pytest.mark.parametrize("dropped, kept, reason", [
    ("Example Series Part I, noon talk", "Example Series Part II, noon talk", "part 1"),
    ("Example Program II", "Example Program III", "numeral II"),
    ("Example Course I\tExample Society", "Example Course II\tExample Society", "numeral I"),
    # OIEPQD YYVITM 425: a date, not a segment end, follows the lone "I"
    ("Example Course I November 2031", "Example Course II November 2031", "numeral I"),
    ("Example trial, Phase II", "Example trial, Phase III", "phase 2"),
    # IZJADE 942's shape: another lettered committee of one council
    ("Member, Committee Q, Example Council", "Member, Committee R, Example Council", "letter Q"),
    ("Example Course I and II", "Example Course II", "numeral I"),
])
def test_occasion_apart_reads_parts_and_numerals(dropped, kept, reason):
    assert extraction_lints._occasion_apart(dropped, kept) == f"{reason} the kept entry lacks"


@pytest.mark.parametrize("dropped, kept, reason", [
    # LTTYWI-02's shapes: another class, and the award year only a class label carries
    ("Example teaching award 2029", "Example teaching award (Class of 2031) 2029",
     "class of 2031 on one entry only"),
    ("Example teaching award (Class of 2031) 2031", "Example teaching award (Class of 2031) 2029",
     "a year the kept entry carries only as a class"),
    # HXBPCT-01's shape: renewed and current, beside the term that ended that year
    ("2031 \u2013 Example board certification", "2021 \u2013 2031 Example board certification",
     "a range open from 2031 where the kept one ends"),
])
def test_occasion_apart_reads_classes_and_reopened_ranges(dropped, kept, reason):
    assert extraction_lints._occasion_apart(dropped, kept) == reason


@pytest.mark.parametrize("dropped, kept", [
    ("Example award (Class of 2031) 2029", "Example award, Class of 2031, 2029"),
    ("2031-present Example board certification", "2031 - present Example board"
     " certification, Example Board"),
    ("2021 - 2031 Example role", "2021-2031 Example role, Example Hospital"),
    # the kept range is reopened in the same year it ends, as the dropped one is
    ("2031 - Example board certification", "Example board certification 2021 - 2031 - present"),
    # the kept text states the year on its own too: a dash after it is a separator
    ("2031 - Example lecture, Example Symposium", "Example Survey 1990- 2031. "
     "Example lecture, Example Symposium, 2031."),
])
def test_occasion_apart_quiet_on_one_class_and_one_open_range(dropped, kept):
    assert extraction_lints._occasion_apart(dropped, kept) is None


@pytest.mark.parametrize("dropped, kept", [
    ("I taught an example course", "Taught an example course"),     # a pronoun
    ("Doe V, Roe X. Example paper", "Doe V. Example paper"),       # initials
    ("Example Series Part I", "Example Series Parts I and II"),     # a listing covers it
    ("Member, Committee Q, Example Council",
     "Member, Committee R and Committee Q, Example Council"),      # so does a lettered one
    ("Member, Committee Q, Example Council", "Member, Committee, Example Council"),
])
def test_occasion_apart_ignores_pronouns_initials_and_listed_parts(dropped, kept):
    assert extraction_lints._occasion_apart(dropped, kept) is None


def test_dedup_drops_occasion_test_also_checks_record_rule_drops():
    """A record-rule drop skips the word-coverage test (its texts share few
    words by construction) but not the occasion test."""
    decision = _drop("Example Series Part I", "Example Series Part II overview",
                     metric="record=example_rule")
    result = lint_dedup_drops({"dedup_decisions": [decision]})
    assert [f["severity"] for f in result] == ["WARN"]
    assert "record=example_rule, part 1" in result[0]["evidence"][0]


def test_dedup_drops_info_on_a_rank_word_even_when_the_name_renders():
    """SEKQUI-01's shape: the dropped rank renders elsewhere (another row), so
    the cell test alone stays quiet; the rank word tells the records apart."""
    decision = _drop("Assistant Professor, Example Dept", "Clinical Assistant Professor, "
                     "Example Dept, 2001", code="D1", metric="containment=1.00",
                     dropped_fields={"title": "Assistant Professor"},
                     kept_fields={"title": "Clinical Assistant Professor"})
    blocks = [("table", "Assistant Professor\nClinical Assistant Professor")]
    result = lint_dedup_drops({"dedup_decisions": [decision]}, blocks)
    assert [f["severity"] for f in result] == ["INFO"]
    assert lint_dedup_drops({"dedup_decisions": [decision]}) == result


@pytest.mark.parametrize("key, dropped_name, kept_name", [
    # OKRTPJ-01: one rank, another department
    ("title", "Assistant Professor, Department of Example",
     "Assistant Professor, Department of Sample"),
    # IZABPD-06: another award of one body and year
    ("award_name", "Example Ministry Scholarship", "Gold Medal (Example Exams)"),
    # BLBVPD-04: a word inside the name, a narrower body
    ("committee_name", "Example Chairs Committee", "Example Chairs Operations Committee"),
])
def test_dedup_drops_warns_when_names_name_two_records(key, dropped_name, kept_name):
    decision = _drop(f"2031 {dropped_name}", f"2031 {dropped_name} {kept_name}",
                     code="P", metric="containment=1.00",
                     dropped_fields={key: dropped_name}, kept_fields={key: kept_name})
    result = lint_dedup_drops({"dedup_decisions": [decision]}, [("p", "x")])
    assert [f["severity"] for f in result] == ["WARN"]
    assert f"{key} names another record" in result[0]["evidence"][0]
    # the same name on the page as an item of its own was not lost
    assert lint_dedup_drops({"dedup_decisions": [decision]}, [("p", dropped_name)]) == []


@pytest.mark.parametrize("dropped_name, kept_name, metric", [
    ("Example Program Steering Committee", "Steering Committee of the Example Program",
     "jaccard=0.88"),                                                   # reordered
    ("Example Neuroscience Program Committee", "Example Neuroscience Program (ENP) Committee",
     "jaccard=0.89"),                                                   # an acronym
    ("Example Equity - Workplace Committee", "Example Equity Committees: Workplace Committee",
     "jaccard=0.91"),                                                   # a plural
    ("Associate Professor of Example", "Associate Prof., Department of Example",
     "record=undated_appointment"),                                     # a record rule's rewording
    ("Example Society of Medicine", "Example Society of Medicine (ESM), formerly Example "
     "Society of Sample Medicine", "containment=1.00"),                 # a former name after it
    ("Associate Prof. of Example", "Associate Professor, Department of Example",
     "record=undated_appointment"),                                     # the dropped name abbreviates
])
def test_dedup_drops_not_warn_on_a_reworded_name(dropped_name, kept_name, metric):
    decision = _committee_decision(dropped_name, kept_name, metric)
    result = lint_dedup_drops({"dedup_decisions": [decision]}, [("p", "x")])
    assert "WARN" not in [f["severity"] for f in result]


def _talk(idx, location):
    return {"element_idx_start": idx, "taxonomy_code": "S8", "text": f"{idx}. Example talk",
            "extracted_fields": {"title": "Example talk", "year": "2031",
                                 "location": location,
                                 "formatted_citation": f"Example talk. Example Society; 2031; {location}."}}


def test_dedup_drops_warns_on_one_talk_given_in_two_places():
    """LTTYWI-01: a citation drop matched on title and year; stage 5d shows
    the copies were given in different places, and names each."""
    decision = _drop("Example talk. 2031", "Example talk. 2031", code="S8",
                     metric="citation_title_journal_year")
    apart = {"entries": [_talk(12, "Example City"), _talk(14, "Sample City")]}
    result = lint_dedup_drops({"dedup_decisions": [decision]}, None, apart)
    assert [f["severity"] for f in result] == ["WARN"]
    assert result[0]["evidence"][0].startswith("entry 12, 14: S8 (")
    same = {"entries": [_talk(12, "Example City"), _talk(14, "Example City")]}
    assert lint_dedup_drops({"dedup_decisions": [decision]}, None, same) == []
    # a dropped text one entry carries names that entry, not every copy
    own = {"entries": [_talk(12, "Example City"),
                       dict(_talk(14, "Sample City"), text="Example talk. 2031")]}
    result = lint_dedup_drops({"dedup_decisions": [decision]}, None, own)
    assert result[0]["evidence"][0].startswith("entry 14: S8 (")
    # only a citation drop is read as a delivery: a text match is a text match
    worded = dict(decision, metric="jaccard=0.95")
    assert lint_dedup_drops({"dedup_decisions": [worded]}, None, apart) == []


def test_dedup_drops_evidence_names_the_dropped_entry_from_stage_5d():
    decision = _drop("3/2031 Example grand rounds talk", "9/2031 Example grand rounds talk, 3")
    stage_5d = {"entries": [
        {"element_idx_start": 12, "taxonomy_code": "K4",
         "text": "3/2031  Example grand rounds talk", "extracted_fields": {}},
        {"element_idx_start": 14, "taxonomy_code": "K4",
         "text": "9/2031 Example grand rounds talk, 3", "extracted_fields": {}}]}
    result = lint_dedup_drops({"dedup_decisions": [decision]}, None, stage_5d)
    assert result[0]["evidence"][0].startswith("entry 12: K4 (")


def test_dedup_drops_evidence_names_the_entry_by_its_formatted_citation():
    """A citation's dropped text is its stage-5d formatted_citation, not its
    raw text."""
    decision = _drop("3/2031 Example grand rounds talk", "9/2031 Example grand rounds talk, 3")
    stage_5d = {"entries": [
        {"element_idx_start": 12, "taxonomy_code": "K4", "text": "raw source line 12",
         "extracted_fields": {"formatted_citation": "3/2031 Example grand rounds talk"}}]}
    result = lint_dedup_drops({"dedup_decisions": [decision]}, None, stage_5d)
    assert result[0]["evidence"][0].startswith("entry 12: K4 (")


def test_dedup_drops_evidence_names_no_entry_when_two_carry_the_text():
    decision = _drop("3/2031 Example grand rounds talk", "9/2031 Example grand rounds talk, 3")
    twin = {"taxonomy_code": "K4", "text": "3/2031 Example grand rounds talk",
            "extracted_fields": {}}
    stage_5d = {"entries": [dict(twin, element_idx_start=12),
                            dict(twin, element_idx_start=20)]}
    result = lint_dedup_drops({"dedup_decisions": [decision]}, None, stage_5d)
    assert result[0]["evidence"][0].startswith("K4 (")


# dedup_merged (#666): the drops lint_dedup_drops gives no finding, listed.

_MERGED_CARD = {"code": "B2", "metric": "jaccard=0.88",
                "dropped_text": "Example Life Support (ELS) 2031-present",
                "kept_text": "Example Life Support (ELS) Instructor 2031-present"}


def test_dedup_merged_lists_a_drop_worded_differently():
    """A certification dropped beside its instructor card (REIUOE-01) reads
    as a duplicate to lint_dedup_drops, and is listed here at INFO."""
    assert lint_dedup_drops({"dedup_decisions": [_MERGED_CARD]}) == []
    [finding] = lint_dedup_merged({"dedup_decisions": [_MERGED_CARD]})
    assert (finding["lint"], finding["severity"]) == ("dedup_merged", "INFO")
    assert finding["message"].startswith("1 dedup drop(s) merged")
    assert finding["evidence"] == [
        "B2 (jaccard=0.88): dropped 'Example Life Support (ELS) 2031-present' vs kept "
        "'Example Life Support (ELS) Instructor 2031-present'"]


@pytest.mark.parametrize("decision", [
    # The kept entry's own words over again.
    dict(_MERGED_CARD, kept_text=_MERGED_CARD["dropped_text"]),
    # Appendix page furniture, worded differently.
    {"code": "T", "metric": "containment=1.00", "dropped_text": "PAGE 2 of 9",
     "kept_text": "Example Name PAGE 2 of 9"},
    # Under DEDUP_LISTED_MIN_WORDS words.
    {"code": "I", "metric": "containment=1.00", "dropped_text": "Example Society",
     "kept_text": "2031 Example Society"},
])
def test_dedup_merged_leaves_out_a_drop_no_reader_needs(decision):
    assert lint_dedup_merged({"dedup_decisions": [decision]}) == []


def test_dedup_merged_counts_words_not_distinct_words():
    """Three words is a record's worth, a repeated word included."""
    drop = {"code": "I", "metric": "containment=1.00", "dropped_text": "Example Example Society",
            "kept_text": "2031 Example Example Society"}
    assert len(lint_dedup_merged({"dedup_decisions": [drop]})) == 1


def test_dedup_merged_never_lists_a_drop_dedup_drops_reports():
    """A poorly covered drop is lint_dedup_drops' WARN, and only that."""
    loss = {"code": "Q4D", "metric": "containment=0.75",
            "dropped_text": "Example Diagnosis Journal (2031-Present)",
            "kept_text": "Example Medicine Journal (2031-Present)"}
    assert [f["severity"] for f in lint_dedup_drops({"dedup_decisions": [loss]})] == ["WARN"]
    assert lint_dedup_merged({"dedup_decisions": [loss]}) == []


def test_dedup_merged_lists_every_drop():
    """Not cut at DEDUP_EVIDENCE_LIMIT: the review copy notes each."""
    drops = [{"code": "R", "metric": "containment=1.00",
              "dropped_text": f"Example Lecture {i}, Example City",
              "kept_text": f"2031 Example Lecture {i}, Example City"} for i in range(8)]
    [finding] = lint_dedup_merged({"dedup_decisions": drops})
    assert len(finding["evidence"]) == 8


# stage3b_duplicate_drops (#2154): stage-3b duplicate marks set apart from
# their kept copy under one heading, listed.

_COURSES = ["TEACHING"]


def _classified(idx, code, text, hierarchy=_COURSES, duplicate=False):
    """One stage-3b entry, marked `is_duplicate` as detect_duplicates writes it."""
    entry = {"element_idx_start": idx, "element_idx_end": idx, "taxonomy_code": code,
             "text": text, "hierarchy": list(hierarchy)}
    return {**entry, "is_duplicate": True} if duplicate else entry


_COURSE = "Example Squid Optics Seminar (2031 - 2033, 12 sessions a year)"
_SECOND_PROGRAMME = _classified(13, "D1", "Example Doctoral Track, Example University")


def _duplicate_drops(*entries):
    return lint_stage3b_duplicate_drops({"entries": list(entries)})


def test_stage3b_duplicate_drops_lists_a_course_under_a_second_programme_line():
    """Two programmes list one course; the second programme's line is no
    heading level, so both copies share a hierarchy and stage 3b drops the
    second (#2154). Listed at INFO, led by the dropped entry's index."""
    [finding] = _duplicate_drops(
        _classified(10, "K1", _COURSE), _classified(11, "K1", "Example Kelp Ecology Course (2031, 8 sessions)"),
        _SECOND_PROGRAMME, _classified(14, "K1", _COURSE, duplicate=True))
    assert (finding["lint"], finding["severity"]) == ("stage3b_duplicate_drops", "INFO")
    assert finding["message"].startswith("1 duplicate(s) dropped before extraction, set apart")
    assert finding["evidence"] == [
        f"entry 14: K1 (same text as entry 10, entry 13, D1, between): "
        f"dropped '{_COURSE}' vs kept '{_COURSE}'"]


def test_stage3b_duplicate_drops_lists_every_mark_against_its_nearest_kept_copy():
    """Each year line opens a group; the third group's copy is compared with
    the kept one, not with the second group's dropped copy."""
    member = "Member, Example Kelp Panel"
    [finding] = _duplicate_drops(
        _classified(20, "O", "2031-32 Convenor, Example Tide Panel"), _classified(21, "P", member),
        _classified(22, "O", "2032-33 Convenor, Example Tide Panel"),
        _classified(23, "P", member, duplicate=True),
        _classified(24, "O", "2033-34 Convenor, Example Tide Panel"),
        _classified(25, "P", member, duplicate=True))
    assert [line.split(": dropped")[0] for line in finding["evidence"]] == [
        "entry 23: P (same text as entry 21, entry 22, O, between)",
        "entry 25: P (same text as entry 21, entry 22, O, between)"]


def test_stage3b_duplicate_drops_lists_a_row_of_another_table():
    """A field row of a second record's table, with nothing between."""
    part = "Example Part: | Example Investigator"
    [finding] = _duplicate_drops(
        _classified("30.2", "M2A", part, ["GRANTS"]),
        _classified("32.2", "M2A", part, ["GRANTS"], duplicate=True))
    assert finding["evidence"][0].startswith(
        "entry 32.2: M2A (same text as entry 30.2, in another table): dropped ")


def test_stage3b_duplicate_drops_compares_a_mark_with_the_nearest_kept_copy_not_the_first():
    """Two kept copies: the one beside the mark is its twin, so the programme
    line before that one sets nothing apart."""
    assert _duplicate_drops(
        _classified(10, "K1", _COURSE), _SECOND_PROGRAMME, _classified(14, "K1", _COURSE),
        _classified(15, "K1", _COURSE, duplicate=True)) == []


def test_stage3b_duplicate_drops_lists_a_mark_cut_from_before_its_kept_copy():
    """Separate positions either way round: the marked copy's element index
    may be the lower one."""
    [finding] = _duplicate_drops(
        _classified(20, "K1", _COURSE), _SECOND_PROGRAMME, _classified(14, "K1", _COURSE, duplicate=True))
    assert finding["evidence"][0].startswith(
        "entry 14: K1 (same text as entry 20, entry 13, D1, between): dropped ")


def test_stage3b_duplicate_drops_cuts_both_quotes_at_the_dedup_length():
    course = _COURSE + ", example session" * 20
    cut = course[:extraction_lints.DEDUP_TEXT_CHARS]
    assert len(course) > len(cut) == 300
    [finding] = _duplicate_drops(
        _classified(10, "K1", course), _SECOND_PROGRAMME, _classified(14, "K1", course, duplicate=True))
    assert finding["evidence"] == [
        f"entry 14: K1 (same text as entry 10, entry 13, D1, between): dropped '{cut}' vs kept '{cut}'"]


def _spanning(idx, end, code, text, duplicate=False):
    """A stage-3b entry cut from several source elements."""
    return {**_classified(idx, code, text, duplicate=duplicate), "element_idx_end": end}


def test_stage3b_duplicate_drops_names_each_entry_by_its_first_element():
    """Entries cut from several elements are named by their start index, the
    one doctor_vs_autopsy credits."""
    [finding] = _duplicate_drops(
        _spanning(10, 12, "K1", _COURSE), _spanning(13, 14, "D1", "Example Doctoral Track, Example University"),
        _spanning(20, 22, "K1", _COURSE, duplicate=True))
    assert finding["evidence"][0].startswith(
        "entry 20: K1 (same text as entry 10, entry 13, D1, between): dropped ")


def test_stage3b_duplicate_drops_quotes_each_copy_as_written():
    """Copies equal under duplicate_key but written differently: each is
    quoted verbatim, the dropped one first."""
    written_again = _COURSE.upper().replace(" ", "  ", 1)
    [finding] = _duplicate_drops(
        _classified(10, "K1", _COURSE), _SECOND_PROGRAMME,
        _classified(14, "K1", written_again, duplicate=True))
    assert finding["evidence"] == [
        f"entry 14: K1 (same text as entry 10, entry 13, D1, between): "
        f"dropped '{written_again}' vs kept '{_COURSE}'"]


@pytest.mark.parametrize("entries", [
    # A continuation heading printed again as a line under itself.
    [_classified(10, "K1", "Teaching (continued)", ["TEACHING (CONTINUED)"]),
     _classified(13, "D1", "Example Doctoral Track, Example University", ["TEACHING (CONTINUED)"]),
     _classified(14, "K1", "TEACHING (CONTINUED)", ["TEACHING (CONTINUED)"], duplicate=True)],
    # An exact repeat, nothing between.
    [_classified(10, "K1", _COURSE), _classified(11, "K1", _COURSE, duplicate=True)],
    # A kept copy of another code, nothing between: the copy is not what stands between.
    [_classified(10, "K2", _COURSE), _classified(11, "K1", _COURSE, duplicate=True)],
    # A kept copy with no source position to compare.
    [_classified(None, "K1", _COURSE), _SECOND_PROGRAMME, _classified(14, "K1", _COURSE, duplicate=True)],
    # A whole element and a table row, nothing between: not two tables.
    [_classified(30, "M2A", "Example Part: | Example Investigator", ["GRANTS"]),
     _classified("32.2", "M2A", "Example Part: | Example Investigator", ["GRANTS"], duplicate=True)],
    [_classified("30.2", "M2A", "Example Part: | Example Investigator", ["GRANTS"]),
     _classified(32, "M2A", "Example Part: | Example Investigator", ["GRANTS"], duplicate=True)],
    # Only entries of its own code between.
    [_classified(10, "K1", _COURSE), _classified(11, "K1", "Example Kelp Ecology Course (2031, 8 sessions)"),
     _classified(12, "K1", _COURSE, duplicate=True)],
    # What stands between is itself a dropped copy: the tail of a block written twice.
    [_classified(9, "S8", "Example A. Example poster. Example Meeting, Example City, 2031."),
     _classified(10, "K1", _COURSE),
     _classified(11, "S8", "Example A. Example poster. Example Meeting, Example City, 2031.", duplicate=True),
     _classified(12, "K1", _COURSE, duplicate=True)],
    # A citation is one work wherever it is listed.
    [_classified(10, "S1", "Example A, Sample B. Example findings. Example Journal. 2031;1:2-3."),
     _SECOND_PROGRAMME,
     _classified(14, "S1", "Example A, Sample B. Example findings. Example Journal. 2031;1:2-3.",
                 duplicate=True)],
    # An Appendix-coded line.
    [_classified(10, "T", _COURSE), _SECOND_PROGRAMME, _classified(14, "T", _COURSE, duplicate=True)],
    # The same fact under another heading renders once (#1435).
    [_classified(10, "K1", _COURSE), _SECOND_PROGRAMME,
     _classified(14, "K1", _COURSE, ["OTHER TEACHING"], duplicate=True)],
    # A place line a CV repeats as a sub-heading.
    [_classified(10, "D3", "Example University, Example College"), _SECOND_PROGRAMME,
     _classified(14, "D3", "Example University, Example College", duplicate=True)],
    # One source element emitted twice upstream.
    [_classified(10, "K1", _COURSE), _SECOND_PROGRAMME, _classified(10, "K1", _COURSE, duplicate=True)],
    # A heading printed again as a page-continuation line.
    [_classified(10, "K1", "Teaching (continued)"), _SECOND_PROGRAMME,
     _classified(14, "K1", "TEACHING (CONTINUED)", duplicate=True)],
    # Two rows of one table.
    [_classified("30.2", "M2A", "Example Part: | Example Investigator"),
     _classified("30.9", "M2A", "Example Part: | Example Investigator", duplicate=True)],
    # A heading printed again as it stands.
    [_classified(10, "K1", "Teaching"), _SECOND_PROGRAMME,
     _classified(14, "K1", "TEACHING", duplicate=True)],
    # A mark with no kept copy before it.
    [_SECOND_PROGRAMME, _classified(14, "K1", _COURSE, duplicate=True)],
    # A second copy stage 3b kept.
    [_classified(10, "K1", _COURSE), _SECOND_PROGRAMME, _classified(14, "K1", _COURSE)],
    # A mark with no source position to compare.
    [_classified(10, "K1", _COURSE), _SECOND_PROGRAMME, _classified(None, "K1", _COURSE, duplicate=True)],
    # A mark with no code, and one with no text after a kept entry with none.
    [_classified(9, "K1", None), _classified(10, "K1", _COURSE), _SECOND_PROGRAMME,
     _classified(14, None, _COURSE, duplicate=True), _classified(15, "K1", None, duplicate=True)],
    # A list holding a non-entry.
    [_classified(10, "K1", _COURSE), _SECOND_PROGRAMME, _classified(14, "K1", _COURSE, duplicate=True),
     "not an entry"],
])
def test_stage3b_duplicate_drops_stays_silent(entries):
    assert _duplicate_drops(*entries) == []


def test_dedup_drops_record_rule_drop_skips_the_coverage_warn_not_the_name_info():
    """A stage-6 record-rule drop matched on fields: its low text coverage
    is not evidence, but a dropped name absent from the page still is."""
    header = {"code": "D1", "metric": "record=undated_appointment",
              "dropped_text": "Title: Associate Professor",
              "kept_text": "2031-present Associate Prof., Dept. of Widgets"}
    assert lint_dedup_drops({"dedup_decisions": [header]}, [("p", "x")]) == []
    named = dict(header, dropped_fields={"title": "Associate Professor"},
                 kept_fields={"title": "Associate Prof."})
    result = lint_dedup_drops({"dedup_decisions": [named]}, [("p", "Associate Prof.")])
    assert [f["severity"] for f in result] == ["INFO"]
    text_drop = dict(header, metric="containment=0.80")
    assert [f["severity"] for f in lint_dedup_drops({"dedup_decisions": [text_drop]})] == ["WARN"]


def test_alphanumeric_tokens_unicode_diaeresis_folds_to_one_token():
    # #541: _norm folds combining marks and _DEDUP_TOKEN_RE is Unicode-aware,
    # so "müller" is one token (it used to split into "m" + "ller").
    assert _alphanumeric_tokens("Müller") == Counter({"muller": 1})


def test_alphanumeric_tokens_digits_are_tokens_punctuation_is_not():
    assert _alphanumeric_tokens("Grant 2020") == Counter({"grant": 1, "2020": 1})
    assert _alphanumeric_tokens("grant, funded!") == Counter({"grant": 1, "funded": 1})


# ==========================================================================
# D9 -- lint_invented_records (#829): a record built from the WCM template's
# own labels rather than real content, reaching the delivered document.
#
# "Full Name of Board" / "Certificate #" / "Dates of Certification" are the
# WCM board-certification template's own column labels, already committed in
# `template_boilerplate_phrases.json` -- template scaffolding text, not a
# verbatim line from any real CV. Same for the licensure paragraph below,
# which is the tracked template's own instruction wording with one word
# swapped ("ABC" for the real template's own hospital name) so the near-match
# path is exercised without reproducing any real CV's text.

_BOARD_LABEL = "Full Name of Board"
_CERT_NUMBER_LABEL = "Certificate #"
_CERT_DATE_LABEL = "Dates of Certification"

_HEADER_ROW = [_BOARD_LABEL, f"{_CERT_NUMBER_LABEL} \n(indicate if board eligible)",
              f"{_CERT_DATE_LABEL} \n(yyyy–yyyy)"]
_INVENTED_CERT_ROW = [_BOARD_LABEL, _CERT_NUMBER_LABEL, ""]
_REAL_CERT_ROW = ["American Board of Internal Medicine", "123456", "2015"]

_NEAR_MATCH_LICENSURE_TEXT = (
    "(Every doctor appointed to the ABC Hospital staff, except interns and "
    "aliens in the US via non-immigrant visas, must have a New York State "
    "license or a temporary certificate in lieu of the license.)")


def _invented_cert_entry(element_idx_start=1):
    return {"taxonomy_code": "F2", "element_type": "table_row",
            "element_idx_start": element_idx_start,
            "text": f"{_BOARD_LABEL} | {_CERT_NUMBER_LABEL} | {_CERT_DATE_LABEL}",
            "extracted_fields": {
                "certifying_board": _BOARD_LABEL,
                "certificate_number": _CERT_NUMBER_LABEL,
                "year_certified": None, "recertification_date": None}}


def _real_cert_entry(element_idx_start=1):
    return {"taxonomy_code": "F2", "element_type": "table_row",
            "element_idx_start": element_idx_start,
            "text": "American Board of Internal Medicine | 123456 | 2015",
            "extracted_fields": {
                "certifying_board": "American Board of Internal Medicine",
                "certificate_number": "123456",
                "year_certified": "2015", "recertification_date": None}}


def _invented_licensure_entry(element_idx_start=1, element_type="break",
                              text=_NEAR_MATCH_LICENSURE_TEXT):
    return {"taxonomy_code": "F1", "element_type": element_type,
            "element_idx_start": element_idx_start, "text": text,
            "extracted_fields": {"state_country": "New York State",
                                 "license_number": None, "issue_date": None,
                                 "expiration_date": None}}


def test_invented_record_min_values_is_2_and_licensure_code_is_f1():
    assert INVENTED_RECORD_MIN_VALUES == 2
    assert INVENTED_RECORD_LICENSURE_CODE == "F1"
    assert _MIN_EXACT_LEN == 25


# -- _nonempty_field_values ------------------------------------------------

def test_nonempty_field_values_flattens_lists_and_drops_blanks_and_dicts():
    fields = {
        "single": "Alpha",
        "blank": "",
        "whitespace_only": "   ",
        "absent": None,
        "listed": ["Beta", "", None, "Gamma"],
        "nested": {"unexpected": "should not be flattened"},
    }
    assert _nonempty_field_values(fields) == ["Alpha", "Beta", "Gamma"]
    assert _nonempty_field_values({}) == []


# -- _is_invented_record ----------------------------------------------------

def test_is_invented_record_true_on_the_board_certification_header_row():
    assert _is_invented_record(_invented_cert_entry()["extracted_fields"])


def test_is_invented_record_false_on_real_board_certification_values():
    assert not _is_invented_record(_real_cert_entry()["extracted_fields"])


def test_is_invented_record_false_below_the_min_values_floor():
    # One matched label alone, however distinctive, is not enough evidence
    # (the G/Institutional-Affiliation shape: a single unfilled prompt label
    # legitimately echoes back with a blank companion cell).
    assert not _is_invented_record({"affiliation_type": _BOARD_LABEL})
    # Isolate the count guard from the length guard: "Board / Organization
    # Name" alone is exactly 25 chars (== _MIN_EXACT_LEN), long enough on
    # its own to pass the length floor, so this fails ONLY on value count.
    long_single_label = "Board / Organization Name"
    assert len(long_single_label) == _MIN_EXACT_LEN
    assert not _is_invented_record({"granting_body": long_single_label})


def test_is_invented_record_false_below_the_combined_length_floor():
    # "Total"/"100%" are themselves registered template phrases (the blank
    # %-effort table's own worked example), and a real, fully-filled J table
    # legitimately ends in a "Total | 100%" row -- 2 matched values, but only
    # 9 combined chars, well under _MIN_EXACT_LEN (25).
    assert not _is_invented_record({"activity": "Total", "percent_effort": "100%"})


def test_is_invented_record_true_at_the_exact_combined_length_floor():
    # "Organization" (12 chars) and "Bibliography" (12 chars) are each their
    # own registered template label -- raw lengths sum to 24, and the "|"
    # the code joins them with brings the combined length to exactly 25
    # (== _MIN_EXACT_LEN), the boundary the `<` comparison must accept.
    # A `<` -> `<=` mutant on the length check, or a join separator swapped
    # from "|" to "" (which drops this to 24), each flip this to False.
    a, b = "Organization", "Bibliography"
    assert len(a) + len(b) == 24
    assert len(f"{a}|{b}") == _MIN_EXACT_LEN
    assert _is_invented_record({"field_one": a, "field_two": b})


def test_is_invented_record_false_one_char_below_the_combined_length_floor():
    # Same two-label shape, one char short of the floor: "Organization"
    # (12) and "Institution" (11) join to exactly 24 chars, isolating the
    # `<` boundary from the other side.
    a, b = "Organization", "Institution"
    assert len(f"{a}|{b}") == _MIN_EXACT_LEN - 1
    assert not _is_invented_record({"field_one": a, "field_two": b})


def test_is_invented_record_false_on_a_mixed_real_and_label_record():
    # Isolates the `all(...)` guard itself (not just the two floors above):
    # one real value plus one template label clears both the value-count
    # floor (2) and the combined-length floor (>= 25, here 49) but must
    # stay False -- `any(...)` in place of `all(...)` would wrongly call
    # this fabricated, and nothing else in this file rebuilds a
    # certifying_board/certificate_number pair with one side real (#829).
    mixed = {"certifying_board": "American Board of Internal Medicine",
             "certificate_number": _CERT_NUMBER_LABEL}
    assert len(mixed) >= INVENTED_RECORD_MIN_VALUES
    assert len("|".join(mixed.values())) >= _MIN_EXACT_LEN
    assert not _is_invented_record(mixed)


def test_is_invented_record_false_with_no_values_at_all():
    assert not _is_invented_record({"a": None, "b": ""})


# -- _rendered_row_value_sets ------------------------------------------------

def test_rendered_row_value_sets_distinguishes_header_from_data_row():
    rows = _rendered_row_value_sets([[_HEADER_ROW, _INVENTED_CERT_ROW]])
    invented_key = frozenset({_BOARD_LABEL.lower(), _CERT_NUMBER_LABEL.lower()})
    header_key = frozenset(_norm(v) for v in _HEADER_ROW)
    assert invented_key in rows
    assert header_key in rows
    # The header row's 3rd cell carries a parenthetical the data row's
    # matching cell does not -- they must not collide into one set.
    assert invented_key != header_key


def test_rendered_row_value_sets_ignores_empty_cells_and_empty_tables():
    assert _rendered_row_value_sets([]) == set()
    assert _rendered_row_value_sets([[["", "", ""]]]) == set()
    assert _rendered_row_value_sets([[["Alpha", "", "Beta"]]]) == {
        frozenset({"alpha", "beta"})}


# -- lint_invented_records: part (a), the rendered-header-record shape -----

def test_lint_invented_records_warns_on_a_rendered_header_record():
    stage4 = {"entries": [_invented_cert_entry(element_idx_start=7)]}
    table_rows = [[_HEADER_ROW, _INVENTED_CERT_ROW]]
    findings = lint_invented_records(stage4, table_rows)
    assert len(findings) == 1
    finding = findings[0]
    assert set(finding.keys()) == {"lint", "severity", "message", "evidence",
                                   "status", "reason"}
    assert finding["lint"] == "invented_records"
    assert finding["severity"] == "WARN"
    assert "F2" in finding["message"] and "7" in finding["message"]
    assert "#829" in finding["message"]
    # The evidence is the populated field values, not just the finding's
    # key set -- an `[]` in place of the list comprehension would still
    # pass every assertion above (#829's own contract test only checks
    # keys), silently dropping what a reviewer sees. The two None-valued
    # fields (`year_certified`, `recertification_date`) contribute nothing.
    assert finding["evidence"] == [
        "certifying_board: Full Name of Board",
        "certificate_number: Certificate #",
    ]


def test_lint_invented_records_silent_when_the_header_record_never_rendered():
    # Stage 4 still fabricates the entry, but stage 6 correctly suppressed
    # it (#959's own fix, for this one section) -- only the real header row
    # made it into the document, no second data row.
    stage4 = {"entries": [_invented_cert_entry()]}
    table_rows = [[_HEADER_ROW]]
    assert lint_invented_records(stage4, table_rows) == []


def test_lint_invented_records_silent_on_real_certification_content():
    stage4 = {"entries": [_real_cert_entry()]}
    table_rows = [[_HEADER_ROW, _REAL_CERT_ROW]]
    assert lint_invented_records(stage4, table_rows) == []


def test_lint_invented_records_skips_taxonomy_code_t():
    entry = _invented_cert_entry()
    entry["taxonomy_code"] = "T"
    assert lint_invented_records({"entries": [entry]}, [[_HEADER_ROW, _INVENTED_CERT_ROW]]) == []


def test_lint_invented_records_handles_extracted_fields_none_without_raising():
    # Stage 4 can write extracted_fields: null for an entry field extraction
    # skipped outright (not just individual field values of None, the shape
    # test_lint_invented_records_silent_on_single_label_affiliation_prompt
    # covers below). `lint_invented_records`'s own read is
    # `e.get("extracted_fields") or {}`, not `e.get("extracted_fields", {})`
    # -- the latter returns None (the key IS present) rather than {} when the
    # value itself is None, and passing that None into `_is_invented_record`
    # would raise AttributeError on `.values()`, which `_run_lint` in
    # run_doctor.py turns into a doctor ERROR finding instead of the correct
    # silent skip.
    entry = {"taxonomy_code": "F2", "element_type": "table_row",
            "element_idx_start": 5, "text": "unextracted row",
            "extracted_fields": None}
    assert lint_invented_records({"entries": [entry]}, []) == []


def test_lint_invented_records_silent_on_single_label_affiliation_prompt():
    # The G/Institutional-Affiliation shape: one unfilled prompt label
    # rendered with a blank companion cell is the template's own intentional
    # "show the prompt, blank if unfilled" convention, not a fabricated
    # multi-field record.
    entry = {"taxonomy_code": "G", "element_type": "break",
            "element_idx_start": 3, "text": f"{_BOARD_LABEL}:",
            "extracted_fields": {"organization": None,
                                 "affiliation_type": _BOARD_LABEL}}
    table_rows = [[[_BOARD_LABEL, ""]]]
    assert lint_invented_records({"entries": [entry]}, table_rows) == []


def test_lint_invented_records_silent_on_a_real_percent_effort_total_row():
    entry = {"taxonomy_code": "J", "element_type": "table_row",
            "element_idx_start": 4, "text": "Total | 100%",
            "extracted_fields": {"activity": "Total", "percent_effort": "100%"}}
    table_rows = [[["Activity", "% Effort"], ["Total", "100%"]]]
    assert lint_invented_records({"entries": [entry]}, table_rows) == []


# -- lint_invented_records: part (b), the F1 invented-licence shape --------

def test_lint_invented_records_warns_on_an_f1_entry_matching_a_known_instruction_exactly():
    known_instruction = ("Licensure: Every physician appointed to the "
                         "Hospital staff, except interns, and aliens in "
                         "the US via non-immigrant visas, must have a New "
                         "York State license or a temporary certificate in "
                         "lieu of the license.")
    entry = _invented_licensure_entry(text=known_instruction)
    findings = lint_invented_records({"entries": [entry]}, [])
    assert len(findings) == 1
    assert findings[0]["lint"] == "invented_records"
    assert findings[0]["severity"] == "WARN"
    assert "F1" in findings[0]["message"] and "#829" in findings[0]["message"]
    # The evidence is the source text itself (truncated), not just the
    # message -- an `[]` in place of `[text[:120]]` would still pass every
    # assertion above. `known_instruction` is 207 chars, so this also pins
    # the truncation, not just that evidence is non-empty.
    assert findings[0]["evidence"] == [known_instruction[:120]]


def test_lint_invented_records_warns_on_an_f1_entry_with_foreign_template_instruction_text():
    # #530: another institution's instruction line (invented text) is False
    # under both WCM-only helpers, so only the foreign detector claims it.
    text = "D. Sample Licensure (list state, license number and dates of issue)"
    assert not is_template_instruction(text)
    assert not is_near_template_instruction(text)
    findings = lint_invented_records({"entries": [_invented_licensure_entry(text=text)]}, [])
    assert len(findings) == 1
    assert findings[0]["lint"] == "invented_records"
    assert "F1" in findings[0]["message"]
    assert findings[0]["evidence"] == [text]


def test_lint_invented_records_warns_on_an_f1_entry_matching_via_the_pipe_split_path_only():
    # A table-row-shaped F1 text ("... | ") reaches `is_template_instruction`
    # via its pipe-split rule (b), not the whole-string exact match in rule
    # (a) -- the trailing "|" survives normalization, so the joined string
    # never equals the known instruction verbatim. `is_near_template_instruction`
    # refuses any text containing "|" outright, so this exercises the exact
    # branch (`is_template_instruction(...)`) with the near-match branch
    # provably False, isolating the `or` in `lint_invented_records` from the
    # near-match test above (#829).
    known_instruction = ("Licensure: Every physician appointed to the "
                         "Hospital staff, except interns, and aliens in "
                         "the US via non-immigrant visas, must have a New "
                         "York State license or a temporary certificate in "
                         "lieu of the license.")
    text = f"{known_instruction} | "
    assert is_template_instruction(text)
    assert not is_near_template_instruction(text)
    entry = _invented_licensure_entry(text=text)
    findings = lint_invented_records({"entries": [entry]}, [])
    assert len(findings) == 1
    assert findings[0]["lint"] == "invented_records"
    assert "F1" in findings[0]["message"]


def test_lint_invented_records_warns_on_an_f1_entry_near_matching_a_known_instruction():
    entry = _invented_licensure_entry()  # the "ABC Hospital" near-variant
    findings = lint_invented_records({"entries": [entry]}, [])
    assert len(findings) == 1
    assert findings[0]["lint"] == "invented_records"


def test_lint_invented_records_fires_on_f1_regardless_of_element_type():
    # A5IZ6Q's own invented licence was extracted as element_type "break" --
    # pin that this lint does not filter it out (#829).
    for element_type in ("break", "header", "paragraph", "table_row"):
        entry = _invented_licensure_entry(element_type=element_type)
        assert len(lint_invented_records({"entries": [entry]}, [])) == 1, element_type


def test_lint_invented_records_ignores_the_same_text_under_a_different_code():
    entry = _invented_licensure_entry()
    entry["taxonomy_code"] = "F2"
    assert lint_invented_records({"entries": [entry]}, []) == []


def test_lint_invented_records_silent_on_real_f1_content():
    entry = {"taxonomy_code": "F1", "element_type": "table_row",
            "element_idx_start": 2,
            "text": "New York | 123456 | 06/01/2010",
            "extracted_fields": {"state_country": "New York",
                                 "license_number": "123456",
                                 "issue_date": "06/01/2010",
                                 "expiration_date": None}}
    assert lint_invented_records({"entries": [entry]}, []) == []


def test_lint_invented_records_reports_both_shapes_in_one_run():
    stage4 = {"entries": [_invented_cert_entry(element_idx_start=1),
                          _invented_licensure_entry(element_idx_start=2)]}
    table_rows = [[_HEADER_ROW, _INVENTED_CERT_ROW]]
    findings = lint_invented_records(stage4, table_rows)
    assert len(findings) == 2
    assert any("F2" in f["message"] for f in findings)
    assert any("F1" in f["message"] for f in findings)


# ==========================================================================
# #729 -- lint_wrong_start_date.

def _dated_entry(text, start, end=None, code="D1", idx=7):
    return {"taxonomy_code": code, "element_idx_start": idx, "text": text,
            "extracted_fields": {"start_date": start, "end_date": end}}


def test_wrong_start_date_fires_on_the_fsmb_shape_as_warn():
    findings = lint_wrong_start_date(
        {"entries": [_dated_entry("Example Board | 2025-2026", "2026")]})
    assert len(findings) == 1
    assert findings[0]["lint"] == "wrong_start_date"
    assert findings[0]["severity"] == "WARN"
    assert "2025-2026" in findings[0]["message"]
    assert "2026-Present" in findings[0]["message"]
    assert "7" in findings[0]["message"]


def test_wrong_start_date_is_info_when_start_is_not_the_range_end():
    findings = lint_wrong_start_date(
        {"entries": [_dated_entry("Example Board | 2018-2020", "Sep 2018")]})
    assert [f["severity"] for f in findings] == ["INFO"]


@pytest.mark.parametrize("entry", [
    _dated_entry("Example Board | 2025-2026", "2026", end="2026"),  # end set
    _dated_entry("Example Board | 2025-Present", "2026"),           # no closed range
    _dated_entry("Example Board | 2025-2026 present", "2026"),       # ongoing marker
    _dated_entry("Board | 2020-2021 | 2025-2026", "2026"),          # two ranges
    _dated_entry("Course 5130-1020", "2026"),                        # implausible range
    _dated_entry("Example Board | 2025-2026", "2026", code="S1"),    # no date schema
])
def test_wrong_start_date_silent_when_a_condition_fails(entry):
    assert lint_wrong_start_date({"entries": [entry]}) == []


@pytest.mark.parametrize("text, fires", [
    # The range sits in the program name; the record's own date is one month.
    ("Example Fund Program (2011-2012)\nRole: Principal Investigator - 12/2011", False),
    # The source leaves the start year open, so stage 6 writes '-Present'.
    ("Example Fund Program (2011-2012)\nRole: Principal Investigator - 12/2011-", True),
])
def test_wrong_start_date_on_a_grant_asks_the_grant_renderer(text, fires):
    """RCBKFG FLYBMX 157/174/175: stage 6 renders a grant's start alone
    unless its source leaves that year open, so a grant fires only where
    `format_date_range` with the entry's text writes '-Present'."""
    entry = _dated_entry(text, "2011-12", code="M2B", idx=157)
    assert bool(lint_wrong_start_date({"entries": [entry]})) is fires


def test_wrong_start_date_leaves_the_extracted_value_alone():
    entry = _dated_entry("Example Board | 2025-2026", "2026")
    lint_wrong_start_date({"entries": [entry]})
    assert entry["extracted_fields"] == {"start_date": "2026", "end_date": None}


def test_dedup_and_render_tokens_are_unicode_aware():
    """#541: accented Latin stays whole, Cyrillic/Greek produce tokens,
    ASCII is unchanged. Invented names."""
    from unified_pipeline.doctor.shared import _long_word_tokens
    assert _alphanumeric_tokens("Zoë Brändström") == Counter(
        {"zoe": 1, "brandstrom": 1})
    assert _alphanumeric_tokens("report_2019") == Counter(
        {"report": 1, "2019": 1})
    assert _alphanumeric_tokens("Иван Петров") == Counter(
        {"иван": 1, "петров": 1})
    assert _long_word_tokens("Zoë Brändström") == {"brandstrom"}
    assert _long_word_tokens("Ελένη Παπαδοπούλου") == {"ελενη", "παπαδοπουλου"}
    assert _long_word_tokens("Alpha beta gamma12") == {"alpha", "gamma"}
    assert _long_word_tokens("hello_world") == {"hello", "world"}
    # #722: CJK never forms a token (excluded, not measured).
    assert _long_word_tokens("東京大学医学部教授 한국어로된논문제목") == set()
    assert _long_word_tokens("東京大学医学部 Blorvane") == {"blorvane"}


# ==========================================================================
# lint_offschema_fields: a value under a key no renderer reads. Every value
# below is invented.

def _fields_entry(code, fields, text="Example entry", idx=11):
    return {"taxonomy_code": code, "element_idx_start": idx, "text": text,
            "extracted_fields": fields}


def _offschema(*entries):
    return lint_offschema_fields({"entries": list(entries)})


# One non-date schema value per code, so the entry renders from its fields
# rather than falling back to its raw text (the lint skips that case).
_ANCHOR = {"R": {"title": "Talk one"}, "I": {"organization": "Society A"},
           "D1": {"title": "Lecturer"}, "P": {"institution": "Example College"},
           "N3B": {"mentee_name": "A. Mentee"}, "B1": {"degree": "BA"},
           "K1": {"course_title": "Course"}, "S1": {"title": "Paper"},
           "S8": {"title": "Paper"}, "R1": {"title": "Talk"}, "M2C": {"title": "Grant"},
           "H": {"award_name": "Prize"}, "A": {"name": "Owner"},
           "T": {"description": "x"}, "G": {"organization": "Example Org"}}


def _anchored(code, fields, **kwargs):
    return _fields_entry(code, {**_ANCHOR[code], **fields}, **kwargs)


def test_offschema_record_dict_sharing_a_schema_key_is_warn():
    findings = _offschema(_anchored("R", {
        "title": "Talk one",
        "additional_entry": {"title": "Talk two", "location": "Springfield"}}))
    assert len(findings) == 1
    assert findings[0]["lint"] == "offschema_fields"
    assert findings[0]["severity"] == "WARN"
    assert "`additional_entry`" in findings[0]["message"]
    assert "1 R entry" in findings[0]["message"]
    assert "1 whole record under it" in findings[0]["message"]
    assert findings[0]["evidence"] == [
        'entry 11: {"title": "Talk two", "location": "Springfield"}']


def test_offschema_dict_sharing_no_schema_key_is_info():
    findings = _offschema(_anchored("R", {"extra": {"colour": "blue"}}))
    assert [f["severity"] for f in findings] == ["INFO"]


def test_offschema_numbered_schema_field_is_warn():
    findings = _offschema(_anchored(
        "I", {"organization": "Society A", "organization_2": "Society B"}))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "`organization_2`" in findings[0]["message"]


def test_offschema_numbered_key_off_the_schema_is_info():
    findings = _offschema(_anchored("I", {"widget_2": "Society B"}))
    assert [f["severity"] for f in findings] == ["INFO"]


def test_offschema_single_record_list_is_warn():
    findings = _offschema(_anchored("D1", {"appointments": [
        {"title": "Lecturer", "institution": "Example College"}]}))
    assert [f["severity"] for f in findings] == ["WARN"]


def test_offschema_list_of_strings_is_info():
    findings = _offschema(_anchored("D1", {"keywords": ["one", "two"]}))
    assert [f["severity"] for f in findings] == ["INFO"]


_DUTY_VALUE = "Coordinates the example curriculum committee and supervises graduate trainees"


def test_offschema_value_a_sub_point_offers_is_info_with_a_note():
    # #1205: a value the page lacks is a loss (WARN); offered under its record
    # as a tracked-deleted sub-point it is INFO, and the message says so.
    from unified_pipeline.doctor.shared import subpoint_text

    entry = _anchored("D1", {"duties": _DUTY_VALUE}, text=f"Lecturer\t{_DUTY_VALUE}")
    blocks = [("table", "Lecturer | Example College")]
    lost = lint_offschema_fields({"entries": [entry]}, blocks)
    assert [f["severity"] for f in lost] == ["WARN"]
    assert "nowhere in the document" in lost[0]["message"]
    offered = lint_offschema_fields({"entries": [entry]}, blocks, subpoint_text([_DUTY_VALUE]))
    assert [f["severity"] for f in offered] == ["INFO"]
    assert "1 of them offered as a tracked-deleted sub-point" in offered[0]["message"]
    other = lint_offschema_fields({"entries": [entry]}, blocks,
                                  subpoint_text(["Unrelated committee service for the example society"]))
    assert [f["severity"] for f in other] == ["WARN"]


def test_offschema_value_only_another_entrys_sub_point_offers_is_a_loss():
    # #1205: with the render's placements, the value counts as offered only
    # under its own entry's sub-point (entry 11), not another entry's.
    from unified_pipeline.doctor.shared import subpoint_text
    from unified_pipeline.stage6.supplementary import SubpointPlacement

    entry = _anchored("D1", {"duties": _DUTY_VALUE}, text=f"Lecturer\t{_DUTY_VALUE}")
    blocks = [("table", "Lecturer | Example College")]
    for idx, severity in ((11, "INFO"), (12, "WARN")):
        subpoints = subpoint_text([_DUTY_VALUE], (SubpointPlacement(idx, "D1", (_DUTY_VALUE,)),))
        found = lint_offschema_fields({"entries": [entry]}, blocks, subpoints)
        assert [f["severity"] for f in found] == [severity]


def test_offschema_scalar_is_info_and_names_the_fact():
    findings = _offschema(_anchored("B1", {"degree": "BA", "honors": "with distinction"}))
    assert [f["severity"] for f in findings] == ["INFO"]
    assert "each holds one fact" in findings[0]["message"]
    assert "missing from the output" in findings[0]["message"]
    assert findings[0]["evidence"] == ["entry 11: with distinction"]


def test_offschema_a_record_list_fan_out_splits_is_not_reported():
    """Stage 6 renders each record of this list as its own child entry."""
    entry = _anchored("P", {"committees": [
        {"committee_name": "Alpha Board", "role": "Chair"},
        {"committee_name": "Beta Panel", "role": "Member"}]},
        text="Alpha Board Chair\tBeta Panel Member")
    assert _offschema(entry) == []


def test_offschema_a_record_list_fan_out_declines_is_warn():
    """Same list, but the text holds a token no rendered field carries, so
    fan-out keeps the entry whole and the list is never read."""
    entry = _anchored("P", {"committees": [
        {"committee_name": "Alpha Board", "role": "Chair"},
        {"committee_name": "Beta Panel", "role": "Member"}]},
        text="Alpha Board Chair\tBeta Panel Member Gamma")
    assert [f["severity"] for f in _offschema(entry)] == ["WARN"]


def test_offschema_stage4_records_fan_out_splits_is_not_reported():
    """Stage 4 keeps every record the LLM returned under `stage4_records`, and
    stage 6 hands that key to fan-out, which renders each as its own row."""
    entry = _anchored("I", {"organization": "Society B", STAGE4_RECORDS_KEY: [
        {"organization": "Society A", "membership_type": "Member"},
        {"organization": "Society B", "membership_type": "Fellow"}]},
        text="Societies: Society A Member\tSociety B Fellow")
    # "Societies" is held by no field, so the generic list rule would decline;
    # only the stage-4 records path splits this entry.
    assert _offschema(entry) == []


def test_offschema_stage4_records_whose_rows_repeat_is_not_reported():
    """#1445: records that print one identical row (two dates of one talk in
    a year-only column) fan out into the last record alone; the list still
    rendered, so it is not an unread key."""
    talk = {"title": "Talk one", "location": "Springfield", "event_name": "Example Series"}
    entry = _anchored("R", {**talk, "date": "2011-09", STAGE4_RECORDS_KEY: [
        {**talk, "date": "2011-03"}, {**talk, "date": "2011-09"}]},
        text="Talk one. Example Series; March 2011 and September 2011; Springfield.")
    assert _offschema(entry) == []


def test_offschema_stage4_records_fan_out_declines_is_warn():
    """A record with no value its section writes makes fan-out decline the
    whole list, so the records are never read."""
    entry = _anchored("I", {"organization": "Society B", STAGE4_RECORDS_KEY: [
        {"notes": "Founding member"},
        {"organization": "Society B", "membership_type": "Fellow"}]},
        text="Founding member\tSociety B Fellow")
    findings = _offschema(entry)
    assert [f["severity"] for f in findings] == ["WARN"]
    assert f"`{STAGE4_RECORDS_KEY}`" in findings[0]["message"]


@pytest.mark.parametrize("entry", [
    _anchored("I", {"organization": "Society A"}),             # built-in schema key
    _anchored("R", {"scope": "National"}),                     # config-only, extract false
    _anchored("N3B", {"thesis_title": "Example thesis"}),     # built-in only
    _anchored("R", {"pmid": "123"}),                           # stage-4 identifiers
    _anchored("R", {"pmcid": "PMC1"}),
    _anchored("R", {"doi": "10.1/x"}),
    _anchored("R1", {"extra": "x"}),                           # no schema at all
    _anchored("M2C", {"percent_effort": "5%"}),                # stage-4 effort
    _anchored("H", {"date_range": "2001-2003"}),               # date-named
    _anchored("H", {"start_date_1": "2001"}),                  # numbered date
    _anchored("B1", {"dates_attended": {"start_date": "1990"}}),
    _anchored("I", {"extra": ""}),                             # blank values
    _anchored("I", {"extra": None}),
    _anchored("I", {"extra": []}),
    _anchored("I", {"extra": {}}),
    _anchored("A", {"school": "Example School"}),              # personal data
    _anchored("T", {"extra": "x"}),                            # text-rendered
    _anchored("G", {"extra": "x"}),
    _anchored("S1", {"other_id": "x"}),                        # publication (5d)
    _anchored("S1", {"notes": "x"}),
    _anchored("K1", {"description": "x"}),                     # teaching (5c)
    _fields_entry("I", {"extra": "x"}),                            # renders its text:
    _fields_entry("I", {"start_date": "2001", "extra": "x"}),      # a one-fact value
    _fields_entry("I", {"organization": "", "end_date": "2001", "extra": "x"}),  # skipped
    _anchored("S8", {"journal_or_source": "x"}),
    _fields_entry("I", "not an object"),                           # malformed fields
    _fields_entry("I", None),
])
def test_offschema_silent_when_a_renderer_or_a_rule_accounts_for_the_key(entry):
    assert _offschema(entry) == []


@pytest.mark.parametrize("fields", [
    {"start_date": "2001", "appointments": [
        {"title": "Lecturer", "institution": "Example College"}]},  # list of objects
    {"start_date": "2001", "organization_2": "Society B"},           # numbered field
    {"end_date": "2001", "extra": {"organization": "Society B"}},    # schema-key object
])
def test_offschema_record_on_an_entry_rendering_its_text_is_warn(fields):
    """The raw text an entry with only dates falls back to does not carry a
    whole record, so the one-fact skip never covers a record-shaped value."""
    findings = _offschema(_fields_entry("I", fields))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "1 whole record under it" in findings[0]["message"]


def test_offschema_entry_rendering_its_text_reports_its_record_but_not_its_fact():
    findings = _offschema(_fields_entry("D1", {
        "start_date": "2001", "note": "visiting",
        "appointments": [{"title": "Lecturer"}, {"title": "Reader"}]}))
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "appointments")]


def test_field_lint_constants_are_pinned():
    assert FIELD_EVIDENCE_VALUE_CHARS == 100
    assert FIELD_EVIDENCE_MAX_VALUES == 3
    assert DEGREE_YEAR_LEAD == 10


def test_offschema_a_key_merely_containing_date_is_not_a_date_key():
    findings = _offschema(_anchored("I", {"candidate": "x", "update": "y"}))
    assert [f["message"].split("`")[1] for f in findings] == ["candidate", "update"]


def test_offschema_list_mixing_objects_and_strings_is_info():
    findings = _offschema(_anchored("D1", {"appointments": [
        {"title": "Lecturer"}, "Reader"]}))
    assert [f["severity"] for f in findings] == ["INFO"]


def test_offschema_config_comment_entries_and_null_fields_are_tolerated(
        monkeypatch, tmp_path):
    config = tmp_path / "schemas.json"
    config.write_text(json.dumps({"schemas": {
        "__NOTE_example": "a comment string, not a schema",
        "I": {"fields": {"region": {"extract": False}}},
        "R": {"fields": None}}}))
    monkeypatch.setattr(extraction_lints, "FIELD_SCHEMA_CONFIG_PATH", config)
    assert _offschema(_anchored("I", {"region": "North"})) == []
    # `scope` is declared only by the real config file, not the built-ins.
    assert len(_offschema(_anchored("R", {"scope": "National"}))) == 1


def test_offschema_a_rendered_field_outside_both_schemas_is_not_reported(monkeypatch):
    """`fan_out._RENDERED_FIELDS` is the third source of 'something reads
    this key'; no code needs it today, so plant one."""
    monkeypatch.setattr(extraction_lints, "_RENDERED_FIELDS",
                        {"I": frozenset({"chapter"})})
    assert _offschema(_anchored("I", {"chapter": "Local"})) == []
    assert len(_offschema(_anchored("I", {"region": "Local"}))) == 1


def test_offschema_n2_award_phrase_fields_are_read_by_the_n2_table():
    """#1710: N2's table prints M2's `pi_name`, `total_funding` and `notes`
    (`fan_out._RENDERED_FIELDS['N2']`), so they are no longer reported. M2's
    other names for a PI or an amount, which it does not read, still are."""
    entry = _fields_entry("N2", {"grant_title": "Invented Program", "pi_name": "Riley Fictional",
                                 "total_funding": "60000", "notes": "Invented remark",
                                 "pi": "Casey Madeup", "amount": "5000"})
    assert sorted(f["message"].split("`")[1] for f in _offschema(entry)) == ["amount", "pi"]


def test_offschema_one_finding_per_code_and_key_sorted_with_capped_evidence():
    entries = [_anchored("N3B", {"outcome": f"result {i}"}, idx=i)
               for i in range(FIELD_EVIDENCE_MAX_VALUES + 2)]
    entries.append(_anchored("B1", {"honors": "cum laude"}, idx=90))
    entries.append(_anchored("B1", {"honors": "magna"}, idx=91))
    findings = _offschema(*entries)
    assert [f["message"].split(":")[0] for f in findings] == [
        "2 B1 entries", f"{FIELD_EVIDENCE_MAX_VALUES + 2} N3B entries"]
    assert len(findings[1]["evidence"]) == FIELD_EVIDENCE_MAX_VALUES
    assert findings[1]["evidence"][0] == "entry 0: result 0"


def test_offschema_warn_when_any_value_of_the_key_is_a_record():
    findings = _offschema(
        _anchored("R", {"additional_entry": "free text"}, idx=1),
        _anchored("R", {"additional_entry": {"title": "Talk"}}, idx=2),
        _anchored("R", {"additional_entry": {"title": "Talk 2"}}, idx=3))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "2 whole records under it" in findings[0]["message"]


def test_offschema_evidence_value_is_truncated():
    long_value = "x" * (FIELD_EVIDENCE_VALUE_CHARS + 50)
    findings = _offschema(_anchored("I", {"extra": long_value}))
    assert findings[0]["evidence"] == [
        "entry 11: " + "x" * FIELD_EVIDENCE_VALUE_CHARS]


def test_offschema_reads_the_config_file_and_fails_closed_without_it(monkeypatch, tmp_path):
    monkeypatch.setattr(extraction_lints, "FIELD_SCHEMA_CONFIG_PATH",
                        tmp_path / "absent.json")
    with pytest.raises(FileNotFoundError):
        _offschema(_anchored("I", {"organization": "Society A"}))


def test_offschema_leaves_the_entry_alone():
    entry = _anchored("P", {"committees": [
        {"committee_name": "Alpha Board", "role": "Chair"},
        {"committee_name": "Beta Panel", "role": "Member"}]},
        text="Alpha Board Chair\tBeta Panel Member")
    before = json.dumps(entry, sort_keys=True)
    _offschema(entry)
    assert json.dumps(entry, sort_keys=True) == before


def test_offschema_record_list_counts_each_record():
    """#1245: a list of three appointments is three records lost, not one."""
    findings = _offschema(
        _anchored("D1", {"appointments": [
            {"title": "Lecturer"}, {"title": "Reader"}, {"title": "Fellow"}]}, idx=1),
        _anchored("D1", {"appointments": [{"title": "Tutor"}]}, idx=2))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["message"].startswith("2 D1 entries: `appointments`")
    assert "4 whole records under it" in findings[0]["message"]


# --------------------------------------------------------------------------
# lint_offschema_fields graded against the rendered document (#1245). Blocks
# are the `read_docx_blocks` shape: ("p", text) or ("table", its lines joined
# by newlines). Every name and value is invented.

def _graded(blocks, *entries):
    return lint_offschema_fields({"entries": list(entries)}, blocks)


def _row(*cells):
    """One table row as `_table_lines` writes it: each cell, then the row
    joined across its cells."""
    return [*cells, " | ".join(cells)]


def _table(*rows):
    return ("table", "\n".join(line for row in rows for line in row))


def _offschema_degree(**extra):
    return _fields_entry("B1", {"degree": "BA", "institution": "Example College",
                                **extra}, text="BA, Example College, Townsville, Exland")


def test_offschema_value_its_own_row_shows_is_not_reported():
    """Stage 5b writes a B1 `location` into the institution cell, re-punctuated."""
    entry = _offschema_degree(location="Townsville, Exland")
    blocks = [_table(_row("BA", "Example College, Townsville City, Exland", "2001"))]
    assert _graded(blocks, entry) == []
    # Without the document the value is reported, as before #1245.
    assert [f["severity"] for f in _offschema(entry)] == ["INFO"]


def test_offschema_value_the_document_lacks_and_the_text_states_is_warn():
    entry = _fields_entry("B1", {"degree": "BA", "institution": "Example College",
                                 "honors": "with distinction"},
                          text="BA, Example College, with distinction")
    findings = _graded([_table(_row("BA", "Example College", "2001"))], entry)
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "1 of them nowhere in the document" in findings[0]["message"]
    assert findings[0]["evidence"] == ["entry 11: with distinction"]


def test_offschema_a_number_no_line_shows_is_reported():
    """A value with no string in it is matched as written, not waved
    through as shown."""
    entry = _fields_entry("M2C", {"title": "Example Grant", "share": 0.25},
                          text="Example Grant, share 0.25")
    findings = _graded([_table(_row("Title:", "Example Grant"))], entry)
    assert [f["severity"] for f in findings] == ["WARN"]


def test_offschema_a_whole_record_is_reported_even_where_its_row_shows_it():
    """A record under an off-schema key is not graded: a second talk fused
    onto the first one's row is still a record stage 6 never wrote as one
    (#1187), so it stays WARN."""
    entry = _anchored("R", {"event_name": "Example Meeting", "additional_entry": {
        "title": "Talk two", "event_name": "Example Meeting"}})
    blocks = [_table(_row("Talk one; Talk two", "Example Meeting", "2010"))]
    findings = _graded(blocks, entry)
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "1 whole record under it" in findings[0]["message"]


def test_offschema_value_the_text_never_states_stays_info():
    """The model's own remark on an entry is not content the CV lost."""
    entry = _fields_entry("N3B", {"mentee_name": "Ann Pupil",
                                  "note": "no further detail was given"},
                          text="Ann Pupil, summer student")
    findings = _graded([_table(_row("Name:", "Ann Pupil"))], entry)
    assert [f["severity"] for f in findings] == ["INFO"]
    assert "1 of them nowhere in the document" in findings[0]["message"]


def test_offschema_value_the_text_states_in_other_words_is_warn():
    """Stage 4 rewrites a date inside a value ("05/2015" as "May 2015"):
    most of its words in the entry's text still state it."""
    entry = _fields_entry("F2", {"certifying_board": "Example Board",
                                 "notes": "Board recertified May 2015"},
                          text="Example Board; Board recertified 05/2015")
    findings = _graded([_table(_row("Example Board", "2010"))], entry)
    assert [f["severity"] for f in findings] == ["WARN"]


def test_offschema_list_value_is_a_loss_only_when_the_text_states_every_item():
    """One item the entry's text never states (the model's own) keeps the
    whole value INFO."""
    entry = _fields_entry("N3B", {"mentee_name": "Ann Pupil",
                                  "awards": ["Gold Ribbon", "likely a school prize"]},
                          text="Ann Pupil; Gold Ribbon")
    findings = _graded([_table(_row("Name:", "Ann Pupil"))], entry)
    assert [f["severity"] for f in findings] == ["INFO"]


def test_offschema_value_shown_only_with_another_record_is_info():
    lost = _fields_entry("N3B", {"mentee_name": "Ann Pupil", "advisor": "Bea Guide"},
                         text="Ann Pupil, advised by Bea Guide", idx=1)
    other = _fields_entry("N3B", {"mentee_name": "Cy Pupil",
                                  "site_position": "Lab of Bea Guide"}, idx=2)
    blocks = [_table(_row("Name:", "Ann Pupil")),
              _table(_row("Name:", "Cy Pupil"), _row("Site/Position:", "Lab of Bea Guide"))]
    findings = _graded(blocks, lost, other)
    assert [f["severity"] for f in findings] == ["INFO"]
    assert "the document shows it, but not with its record" in findings[0]["message"]


def test_offschema_a_form_table_is_one_record():
    """A "Label: | value" table is one record's form: a value in one of its
    rows is shown with the name in another. A table of records is not."""
    entry = _fields_entry("N3B", {"mentee_name": "Ann Pupil",
                                  "awards": "Gold Ribbon, Science Fair"},
                          text="Ann Pupil; Gold Ribbon, Science Fair")
    form = _table(_row("Name:", "Ann Pupil"),
                  _row("Project/Accomplishments:", "Awards: Gold Ribbon, Science Fair"))
    assert _graded([form], entry) == []
    listing = _table(_row("Ann Pupil", "2001"),
                     _row("Bo Pupil", "Gold Ribbon, Science Fair"))
    assert [f["severity"] for f in _graded([listing], entry)] == ["INFO"]


def test_offschema_a_form_table_matches_inside_one_row_only():
    """Read across rows, "Delta Group" ending one and "Award detail:"
    opening the next would carry an anchor neither row holds."""
    entry = _fields_entry("I", {"organization": "Delta Group Award",
                                "standing": "charter member"},
                          text="Delta Group Award, charter member")
    form = _table(_row("Body:", "Delta Group"), _row("Award detail:", "charter member"))
    findings = _graded([form], entry)
    assert [f["severity"] for f in findings] == ["INFO"]


def test_offschema_a_form_table_shows_a_value_only_within_one_row():
    """A form table is one unit, not one bag of words: a value whose words
    are spread over its rows is not shown in it."""
    entry = _fields_entry("N3B", {"mentee_name": "Ann Pupil", "awards": "Gold Ribbon"},
                          text="Ann Pupil; Gold Ribbon")
    form = _table(_row("Name:", "Ann Pupil"), _row("Project:", "Gold study"),
                  _row("Award source:", "Ribbon Fund"))
    findings = _graded([form], entry)
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "1 of them nowhere in the document" in findings[0]["message"]


def test_offschema_an_anchor_inside_a_sibling_value_finds_no_row():
    """A value inside another record's longer value cannot say which row is
    this record's: the sibling's row shows the institution this one lost."""
    lost = _fields_entry("N3A", {"site_position": "Doctoral Program",
                                 "institution": "Lakeside University"}, idx=1)
    sibling = _fields_entry("N3A", {
        "site_position": "MD, Doctoral Program - Lakeside University"}, idx=2)
    blocks = [_table(_row("Site/Position:", "MD, Doctoral Program - Lakeside University")),
              _table(_row("Site/Position:", "Doctoral Program"))]
    findings = _graded(blocks, lost, sibling)
    assert [(f["severity"], f["evidence"]) for f in findings] == [
        ("INFO", ["entry 1: Lakeside University"])]


def test_offschema_nested_anchor_values_count_once():
    """A level inside the program name is the same evidence, not a second."""
    lost = _fields_entry("N3A", {"mentee_level": "MSc", "site_position": "MSc Program",
                                 "institution": "Lakeside University"}, idx=1)
    sibling = _fields_entry("N3A", {
        "site_position": "BSc, MSc Program - Lakeside University"}, idx=2)
    blocks = [_table(_row("Site/Position:", "BSc, MSc Program - Lakeside University"))]
    findings = _graded(blocks, lost, sibling)
    assert [f["severity"] for f in findings] == ["INFO"]


def test_offschema_values_shared_with_other_records_find_their_row_together():
    """Degree and institution each sit in another record too, but together
    only on the degree's own row."""
    degree = _fields_entry("B1", {"degree": "PhD", "institution": "Northfield University",
                                  "location": "Northfield, Exland"}, idx=1)
    award = _fields_entry("H", {"award_name": "Scholarship (PhD)",
                                "granting_body": "Northfield University, Exland"}, idx=2)
    blocks = [_table(_row("PhD", "Northfield University, Northfield, Exland", "1991"),
                     _row("MA", "Southfield University, Southfield, Exland", "1986")),
              _table(_row("Scholarship (PhD)", "Northfield University, Exland", "1986"))]
    assert _graded(blocks, degree, award) == []


def test_offschema_a_row_carrying_one_shared_value_is_not_the_records():
    """Without a distinctive value, a row is the record's only when it
    carries a majority of the record's values: the medal's row names the
    same university, and the honor on it is the medal's."""
    degree = _fields_entry("B1", {"degree": "PhD", "institution": "Northfield University",
                                  "honors": "with distinction"},
                           text="PhD, Northfield University, with distinction", idx=1)
    medal = _fields_entry("H", {"award_name": "Northfield University Medal",
                                "granting_body": "Northfield University"}, idx=2)
    blocks = [_table(_row("PhD", "Northfield University", "1991")),
              _table(_row("Northfield University Medal, with distinction",
                          "Northfield University", "1990"))]
    findings = _graded(blocks, degree, medal)
    assert [(f["severity"], f["evidence"]) for f in findings] == [
        ("INFO", ["entry 1: with distinction"])]
    assert "the document shows it, but not with its record" in findings[0]["message"]


def test_offschema_template_wording_never_marks_a_records_row():
    """A value that is the template's own wording ("Mentor") is on the
    template's lines whatever record they belong to, so it cannot say which
    row is this record's, even when no other record holds it."""
    entry = _fields_entry("N2", {"role": "Mentor", "sponsor": "Example Foundation"},
                          text="Mentor, Example Foundation")
    other = _table(_row("Program:", "Example Foundation Scholars"),
                   _row("Mentor:", "Dee Guide"))
    findings = _graded([other], entry)
    assert [f["severity"] for f in findings] == ["INFO"]
    assert "the document shows it, but not with its record" in findings[0]["message"]


def test_offschema_a_date_under_a_non_date_key_never_marks_a_records_row():
    """`expected_completion` is not date-named, but "May 2024" is a date:
    another record's row that shows it is not this record's row."""
    lost = _fields_entry("N3A", {"mentee_name": "Ann Pupil", "expected_completion": "May 2024",
                                 "advisor": "Bea Guide"},
                         text="Ann Pupil, advised by Bea Guide", idx=1)
    other = _fields_entry("N3A", {"mentee_name": "Cy Pupil", "start_date": "05/2024",
                                  "site_position": "Lab of Bea Guide"}, idx=2)
    blocks = [_table(_row("Ann Pupil", "Doctoral student")),
              _table(_row("Cy Pupil", "May 2024", "Lab of Bea Guide"))]
    findings = _graded(blocks, lost, other)
    assert [(f["severity"], f["evidence"]) for f in findings] == [
        ("INFO", ["entry 1: Bea Guide"])]


def _honor(**dates):
    return _fields_entry("H", {"award_name": "Silver Lamp Award",
                               "granting_body": "Example Society", **dates},
                         text="Silver Lamp Award, Example Society, 2004-2007")


def test_offschema_single_date_code_range_its_row_lacks_is_warn():
    """H declares `date` alone; a range under start/end renders nowhere."""
    findings = _graded([_table(_row("Silver Lamp Award", "Example Society"))],
                       _honor(start_date="2004", end_date="2007"))
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "end_date"), ("WARN", "start_date")]
    assert "1 of them not on its record's line" in findings[0]["message"]


def test_offschema_single_date_code_range_its_row_shows_is_not_reported():
    shown = _table(_row("Silver Lamp Award", "Example Society", "2004-2007"))
    assert _graded([shown], _honor(start_date="2004", end_date="2007")) == []
    start_only = _table(_row("Silver Lamp Award", "Example Society", "2004"))
    findings = _graded([start_only], _honor(start_date="2004", end_date="2007"))
    assert [f["message"].split("`")[1] for f in findings] == ["end_date"]


def test_offschema_date_with_no_four_digit_year_is_not_reported():
    row = _row("Silver Lamp Award", "Example Society")
    assert _graded([_table(row)], _honor(end_date="present")) == []


def test_offschema_date_whose_record_has_no_row_is_not_reported():
    """Its year on some other line would be a coincidence, not its record."""
    row = _row("Bronze Bowl", "Other Society", "2004-2007")
    assert _graded([_table(row)], _honor(start_date="2004", end_date="2007")) == []


def test_offschema_date_is_judged_on_its_own_row_not_on_another_records():
    """The record's own row lacks the range; another record's row carrying
    the same years does not show it."""
    blocks = [_table(_row("Silver Lamp Award", "Example Society"),
                     _row("Bronze Bowl", "Other Society", "2004-2007"))]
    findings = _graded(blocks, _honor(start_date="2004", end_date="2007"))
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "end_date"), ("WARN", "start_date")]


def test_offschema_date_key_renaming_a_schema_date_is_not_reported():
    """D1 declares start and end dates; its `date` is a rename a renderer
    may read, so the lint stays out of it even with the document."""
    entry = _fields_entry("D1", {"title": "Lecturer", "institution": "Example College",
                                 "date": "2001"})
    assert _graded([_table(_row("Lecturer", "Example College"))], entry) == []


def test_offschema_a_list_of_periods_on_any_code_is_judged():
    """A second term under `additional_dates` is not a rename of start/end."""
    entry = _fields_entry("O", {
        "leadership_role": "Chair", "institution": "Example College",
        "start_date": "2019", "end_date": "2020",
        "additional_dates": [{"start_date": "2022", "end_date": "2023"}]})
    findings = _graded([_table(_row("Chair", "Example College", "2019-2020"))], entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "additional_dates")]
    assert "each holds one fact" in findings[0]["message"]


def test_offschema_a_further_span_pair_is_judged_as_a_date_on_its_row():
    """EBYSBC E22 (HZGJFM-03): `additional_period_start` is the year of a
    second term. With its row missing the year it is a lost date (WARN, on
    the record's line), not a fact shown elsewhere (INFO); once the row
    carries the span it is not reported."""
    entry = _fields_entry("P", {
        "committee_name": "Example Panel", "role": "Member",
        "start_date": "1990", "end_date": "1993",
        "additional_period_start": "2001", "additional_period_end": "present"})
    lost = [_table(_row("Example Panel", "Member", "1990-1993")),
            ("paragraph", "Elsewhere: 2001")]
    findings = _graded(lost, entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "additional_period_start")]
    assert "its span did not reach the record's date cell" in findings[0]["message"]
    assert "1 of them not on its record's line" in findings[0]["message"]
    shown = [_table(_row("Example Panel", "Member", "1990-1993, 2001-Present"))]
    assert _graded(shown, entry) == []


def test_offschema_a_further_span_is_not_reported_without_a_document():
    """EBYSBC E22: like any date, a further span is judged only against the
    rendered document. Without one, `additional_period_start` (a key the
    date-name pattern does not match) and `additional_periods` are left out
    rather than reported as unread facts."""
    entry = _anchored("P", {
        "start_date": "1990", "end_date": "1993",
        "additional_period_start": "2001", "additional_period_end": "2004",
        "additional_periods": [{"start_date": "2008", "end_date": "2009"}]})
    assert _offschema(entry) == []


def test_offschema_a_list_of_further_periods_is_dates_not_whole_records():
    """`additional_periods` holds `{start_date, end_date}` objects: spans of
    the record, graded on its row, never counted as records of their own."""
    entry = _fields_entry("O", {
        "leadership_role": "Chair", "institution": "Example College",
        "start_date": "2019", "end_date": "2020",
        "additional_periods": [{"start_date": "2022", "end_date": "2023"}]})
    findings = _graded([_table(_row("Chair", "Example College", "2019-2020"))], entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "additional_periods")]
    assert "whole record" not in findings[0]["message"]
    shown = _table(_row("Chair", "Example College", "2019-2020, 2022-2023"))
    assert _graded([shown], entry) == []


def test_offschema_a_span_key_on_a_code_no_date_cell_extends_is_unread():
    """EBYSBC E22: only the O/P/Q1/Q2/D/K date cells read the span keys. On
    H, which renders no further span, `additional_dates` is a key no
    renderer reads, and the message says so."""
    entry = _fields_entry("H", {
        "award_name": "Example Prize", "granting_body": "Example Society",
        "date": "2001", "additional_dates": "2004"})
    findings = _graded([_table(_row("Example Prize", "Example Society", "2001"))], entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "additional_dates")]
    assert "no renderer reads it" in findings[0]["message"]
    assert "date cell" not in findings[0]["message"]


def test_offschema_a_talks_further_dates_are_judged_as_its_date_cells_span():
    """#1245 (X6 VPMMFM 531): the R date cell now reads the span keys, so a
    talk date under `additional_dates` that its row lacks is a span that did
    not reach the date cell, not a key no renderer reads."""
    entry = _fields_entry("R", {
        "title": "Example Talk", "event_name": "Example Symposium",
        "date": "2001", "additional_dates": "2004"})
    findings = _graded([_table(_row("Example Talk", "Example Symposium", "2001"))], entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "additional_dates")]
    assert "its span did not reach the record's date cell" in findings[0]["message"]


def test_offschema_listed_years_the_row_joins_into_ranges_are_shown():
    """#1245 (BMHBJZ 211): stage 6 joins a record's consecutive listed years,
    so '2006', '2007' and '2008' print '2006-2008'; 2007 is shown inside the
    range, not lost. A range over a year the record does not list is an
    envelope, and still leaves its inner years unshown."""
    entry = _fields_entry("Q2", {
        "activity": "Abstract Reviewer", "organization": "Example Association",
        "start_date": "2003", "end_date": "2008",
        "additional_dates": ["2003", "2004", "2006", "2007", "2008"]})
    joined = [_table(_row("Abstract Reviewer", "Example Association", "2003-2004, 2006-2008"))]
    assert _graded(joined, entry) == []
    gap = _fields_entry("Q2", {
        "activity": "Abstract Reviewer", "organization": "Example Association",
        "start_date": "2003", "end_date": "2006", "additional_dates": ["2003", "2004", "2006"]})
    envelope = [_table(_row("Abstract Reviewer", "Example Association", "2003-2006"))]
    assert [(f["severity"], f["message"].split("`")[1]) for f in _graded(envelope, gap)] == [
        ("WARN", "additional_dates")]
    past_the_end = _fields_entry("Q2", {
        "activity": "Abstract Reviewer", "organization": "Example Association",
        "start_date": "2003", "end_date": "2006",
        "additional_dates": ["2003", "2004", "2005"]})
    assert [(f["severity"], f["message"].split("`")[1])
            for f in _graded(envelope, past_the_end)] == [("WARN", "additional_dates")]


def test_offschema_a_string_of_ranges_is_judged_as_a_further_span():
    """RCBKFG (#1245, UYFRTL 33): `additional_date_ranges` is a string, so
    as a date-named key outside `EXTRA_SPAN_KEYS` it was never a candidate.
    Its terms missing from the row are now a lost date; once the row
    carries them it is not reported."""
    entry = _fields_entry("O", {
        "leadership_role": "Chair", "institution": "Example College",
        "start_date": "1981", "end_date": "2011",
        "additional_date_ranges": "1981-1985; 1988-1994; 2003-2011"})
    findings = _graded([_table(_row("Chair", "Example College", "1981-2011"))], entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "additional_date_ranges")]
    assert "its span did not reach the record's date cell" in findings[0]["message"]
    shown = _table(_row("Chair", "Example College", "1981-1985, 1988-1994, 2003-2011"))
    assert _graded([shown], entry) == []


def test_offschema_row_found_when_its_name_is_split_across_cells():
    """The honors renderer moves an award name's tail into its own cell, and
    the document writes a typographic apostrophe stage 4 wrote plainly."""
    entry = _fields_entry("H", {"award_name": "Reader's Choice Prize, First Edition",
                                "date": "1995", "end_date": "1998"})
    row = _row("Reader’s Choice Prize", "First Edition", "1995")
    findings = _graded([_table(row)], entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "end_date")]


def _owner(**extra):
    return _fields_entry("A", {"name": "Pat Owner", **extra}, idx=3)


_PERSONAL_TABLE = _table(_row("Office address:", "1 Example Way"),
                         _row("Work email:", "pat@example.org"))


def test_offschema_personal_data_value_shown_anywhere_is_not_reported():
    assert _graded([_PERSONAL_TABLE], _owner(institutional_email="pat@example.org")) == []


def test_offschema_personal_data_list_value_shown_anywhere_is_not_reported():
    """Every line is a Personal Data value's own, so a list of numbers the
    document shows is shown, though no row names the owner."""
    table = _table(_row("Office telephone:", "555-0100"))
    assert _graded([table], _owner(office_phones=["555-0100"])) == []


def test_offschema_personal_data_value_is_never_quoted():
    findings = _graded([_PERSONAL_TABLE], _owner(office_phone="555-0100", fax="555-0199"))
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("INFO", "fax"), ("WARN", "office_phone")]
    assert all(f["evidence"] == ["entry 3: (Personal Data value, not quoted)"]
               for f in findings)
    assert "555" not in json.dumps(findings)


def test_offschema_personal_data_entry_with_no_schema_value_is_still_judged():
    """Personal Data is a fixed table, not a raw-text fallback: an A entry
    whose every value is off its schema has lost them all."""
    entry = _fields_entry("A", {"office_phone": "555-0100"}, idx=3)
    findings = _graded([_PERSONAL_TABLE], entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "office_phone")]


@pytest.mark.parametrize("withheld", [
    {"place_of_birth": "Exampletown"}, {"spouse_name": "Lee Owner"},
    {"marital_status": "married"}, {"home_address": "2 Example Lane"},
])
def test_offschema_personal_data_the_policy_withholds_is_not_reported(withheld):
    assert _graded([_PERSONAL_TABLE], _owner(**withheld)) == []


def test_offschema_owner_contact_on_another_record_is_shown_by_personal_data():
    """A page header's email fused into a record is the owner's own,
    rendered in Personal Data -- not a fact the record lost."""
    role = _fields_entry("O", {"leadership_role": "Chair", "institution": "Example College",
                               "work_email": "pat@example.org"},
                         text="Chair, Example College\tEmail: pat@example.org", idx=5)
    blocks = [_PERSONAL_TABLE, _table(_row("Chair", "Example College", "2018"))]
    assert _graded(blocks, _owner(email="pat@example.org"), role) == []
    # The same address held by no Personal Data entry is only shown elsewhere.
    assert [f["severity"] for f in _graded(blocks, _owner(), role)] == ["INFO"]


def test_offschema_date_list_is_shown_only_when_its_row_shows_every_year():
    """An H `dates` of two years whose row shows one of them has lost the
    other: one year on the row is not the value shown."""
    entry = _fields_entry("H", {"award_name": "Silver Lamp Award",
                                "granting_body": "Example Society",
                                "dates": ["2019", "2021"]},
                          text="Silver Lamp Award, Example Society, 2019, 2021")
    one_year = _table(_row("Silver Lamp Award", "Example Society", "2021"))
    findings = _graded([one_year], entry)
    assert [(f["severity"], f["message"].split("`")[1]) for f in findings] == [
        ("WARN", "dates")]
    both = _table(_row("Silver Lamp Award", "Example Society", "2019, 2021"))
    assert _graded([both], entry) == []


def test_offschema_value_the_text_states_only_in_part_stays_info():
    """Sharing some words with the entry's text (the mentee's name) is not
    stating the value: below `RENDER_TOKEN_OVERLAP` it stays INFO."""
    entry = _fields_entry("N3B", {"mentee_name": "Ann Pupil",
                                  "note": "Ann Pupil later left the program"},
                          text="Ann Pupil, summer student")
    findings = _graded([_table(_row("Name:", "Ann Pupil"))], entry)
    assert [f["severity"] for f in findings] == ["INFO"]
    assert "1 of them nowhere in the document" in findings[0]["message"]


@pytest.mark.parametrize("block", [
    _table(_row("Ann Pupil", "2001"), _row("Awards:", "Gold Ribbon")),
    ("p", "Name: | Ann Pupil\nAwards: | Gold Ribbon"),
], ids=["table-with-an-unlabelled-row", "paragraph"])
def test_offschema_only_a_wholly_labelled_table_is_a_form(block):
    """One labelled row does not make a table one record's form, and a
    paragraph is never one: the value's row is not the name's."""
    entry = _fields_entry("N3B", {"mentee_name": "Ann Pupil", "awards": "Gold Ribbon"},
                          text="Ann Pupil; Gold Ribbon")
    findings = _graded([block], entry)
    assert [f["severity"] for f in findings] == ["INFO"]
    assert "the document shows it, but not with its record" in findings[0]["message"]


def test_offschema_date_key_on_a_code_declaring_no_date_is_not_reported():
    """Personal Data declares no date at all: a date key there is not the
    single-date shape `_is_offschema_date` admits."""
    assert _graded([_PERSONAL_TABLE], _owner(start_date="2004")) == []


def test_offschema_a_date_value_never_marks_a_records_row():
    """A date-named key's value, even one with words in it, is not an anchor:
    the row it sits on need not be the record's."""
    entry = _fields_entry("H", {"award_name": "Silver Lamp Award",
                                "date": "Founders Day 2004",
                                "citation": "for long service"},
                          text="Silver Lamp Award, Founders Day 2004, for long service")
    blocks = [_table(_row("Silver Lamp Award", "Example Society")),
              _table(_row("Founders Day 2004", "for long service"))]
    findings = _graded(blocks, entry)
    assert [f["severity"] for f in findings] == ["INFO"]


def _degree_beside_an_award(degree, institution="Lakeside College", **extra):
    degree_entry = _fields_entry("B1", {"degree": degree, "institution": institution,
                                        "honors": "with honors", **extra},
                                 text=f"{degree}, Lakeside College, with honors", idx=1)
    award = _fields_entry("H", {"award_name": "Lakeside Prize",
                                "granting_body": "Lakeside College"}, idx=2)
    return degree_entry, award


@pytest.mark.parametrize("degree, other_row", [
    ("MS Ed", ("Lakeside College", "Rams Edge", "with honors")),
    ("MS Ed", ("Lakeside College", "Ed Hall", "with honors")),
    ("MPhil", ("MPhil prize", "with honors")),
], ids=["short-anchor-inside-a-word", "short-anchor-one-word-of-two",
        "short-anchor-alone"])
def test_offschema_a_short_anchor_marks_a_row_only_as_all_its_words(degree, other_row):
    """A short anchor ("MS Ed") is carried only as whole words, all of them,
    and is never distinctive alone: a row with "Rams Edge", "Ed Hall" or
    another "MPhil" is not the degree's row."""
    blocks = [_table(_row(degree, "Lakeside College", "2001")), _table(_row(*other_row))]
    findings = _graded(blocks, *_degree_beside_an_award(degree))
    assert [(f["severity"], f["evidence"]) for f in findings] == [
        ("INFO", ["entry 1: with honors"])]


def test_offschema_an_anchor_only_its_object_holds_is_not_distinctive():
    """An institution written as an object is not among the record's own
    string values, so another record holding it makes it shared."""
    blocks = [_table(_row("BA", "Lakeside College", "2001")),
              _table(_row("Lakeside Prize", "Lakeside College, with honors"))]
    findings = _graded(blocks, *_degree_beside_an_award(
        "BA", institution={"name": "Lakeside College"}))
    assert [f["severity"] for f in findings] == ["INFO"]


def test_offschema_an_anchor_under_two_keys_still_counts_once():
    """The same value under two keys is one anchor, not none."""
    degree = _fields_entry("B1", {"degree": "PhD", "discipline": "PhD",
                                  "institution": "Northfield University",
                                  "honors": "with distinction"}, idx=1)
    medal = _fields_entry("H", {"award_name": "Northfield Medal",
                                "granting_body": "Northfield University"}, idx=2)
    blocks = [_table(_row("PhD", "Northfield University, with distinction", "1991")),
              _table(_row("Northfield Medal", "Northfield University"))]
    assert _graded(blocks, degree, medal) == []


def test_offschema_a_row_carrying_most_shared_anchors_is_the_records():
    """Two of three shared anchors is a majority: the row is the record's."""
    degree = _fields_entry("B1", {"degree": "PhD", "institution": "Northfield University",
                                  "advisor": "Bea Guide", "honors": "with distinction"},
                           idx=1)
    medal = _fields_entry("H", {"award_name": "Northfield Medal",
                                "granting_body": "Northfield University",
                                "description": "nominated by Bea Guide"}, idx=2)
    blocks = [_table(_row("PhD", "Northfield University, with distinction", "1991")),
              _table(_row("Northfield Medal", "Northfield University"))]
    assert _graded(blocks, degree, medal) == []


def test_offschema_list_value_is_shown_only_when_its_row_shows_every_item():
    entry = _fields_entry("N3B", {"mentee_name": "Ann Pupil",
                                  "awards": ["Gold Ribbon", "Blue Medal"]},
                          text="Ann Pupil; Gold Ribbon; Blue Medal")
    findings = _graded([_table(_row("Ann Pupil", "Gold Ribbon"))], entry)
    assert [f["severity"] for f in findings] == ["WARN"]


def test_offschema_a_string_with_no_words_is_never_stated_by_the_text():
    """A value with no letters or digits in one of its strings is never
    WARN: the entry's text cannot be said to state it."""
    entry = _fields_entry("N3B", {"mentee_name": "Ann Pupil",
                                  "awards": ["Gold Ribbon", "\u2014"]},
                          text="Ann Pupil; Gold Ribbon")
    findings = _graded([_table(_row("Ann Pupil", "2001"))], entry)
    assert [f["severity"] for f in findings] == ["INFO"]


def test_offschema_a_rendered_field_is_an_anchor(monkeypatch):
    """A key only `fan_out._RENDERED_FIELDS` names still writes the
    record's row, so it finds that row."""
    monkeypatch.setattr(extraction_lints, "_RENDERED_FIELDS",
                        {"I": frozenset({"chapter"})})
    entry = _fields_entry("I", {"chapter": "Delta Chapter Lodge",
                                "standing": "charter member"},
                          text="Delta Chapter Lodge, charter member")
    assert _graded([_table(_row("Delta Chapter Lodge", "charter member"))], entry) == []


def test_offschema_constants_are_pinned():
    assert extraction_lints.PERSONAL_DATA_ROW_WORDS == frozenset(
        {"address", "phone", "telephone"})
    assert extraction_lints._SINGLE_DATE_KEY == "date"


# ==========================================================================
# lint_implausible_year: a two-digit year given the wrong century.

def _implausible(*entries):
    return lint_implausible_year({"entries": list(entries)})


def test_implausible_year_fires_on_a_two_digit_year_given_the_wrong_century():
    findings = _implausible(_fields_entry(
        "R", {"date": "1902-11"}, text="Invited talk, Example City 11/02", idx=40))
    assert len(findings) == 1
    assert findings[0]["lint"] == "implausible_year"
    assert findings[0]["severity"] == "WARN"
    assert "entry 40 (R): date=1902" in findings[0]["message"]
    assert f"before {IMPLAUSIBLE_YEAR_FLOOR}" in findings[0]["message"]
    assert findings[0]["evidence"] == ["Invited talk, Example City 11/02"]


def test_implausible_year_floor_is_1930_and_exclusive():
    assert IMPLAUSIBLE_YEAR_FLOOR == 1930
    fires = _implausible(_fields_entry("D1", {"start_date": "1929"}, text="7/29"))
    silent = _implausible(_fields_entry("D1", {"start_date": "1930"}, text="7/30"))
    assert len(fires) == 1 and silent == []


def test_implausible_year_lists_every_bad_field_of_one_entry_in_one_finding():
    findings = _implausible(_fields_entry(
        "P", {"start_date": "1902", "end_date": "1904", "year": "2012"},
        text="Committee 9/02-4/04, renewed 2012"))
    assert len(findings) == 1
    assert "start_date=1902, end_date=1904 --" in findings[0]["message"]
    assert "year=" not in findings[0]["message"]


@pytest.mark.parametrize("entry", [
    _fields_entry("H", {"date": "1925"}, text="Society prize, 1925"),       # in the text
    _fields_entry("H", {"date": "1925"}, text="Prize 192529"),              # fused range
    _fields_entry("H", {"title": "1902"}, text="11/02"),                    # not a date key
    _fields_entry("H", {"candidate": "1902"}, text="11/02"),
    _fields_entry("H", {"date": "19021"}, text=""),                         # not four digits
    _fields_entry("H", {"date": "21902"}, text=""),
    _fields_entry("A", {"date_of_birth": "1902"}, text="11/02"),           # personal data
    _fields_entry("H", {"date": "2002-11"}, text="11/02"),                 # right century
    _fields_entry("H", {"date": True}, text=""),                           # not a year
    _fields_entry("H", "not an object", text=""),
])
def test_implausible_year_silent(entry):
    assert _implausible(entry) == []


@pytest.mark.parametrize("value", [
    {"start_date": "1905"},   # nested object
    ["1905"],                 # list
    1905,                     # integer
])
def test_implausible_year_reads_nested_and_integer_values(value):
    assert len(_implausible(_fields_entry("B1", {"dates_attended": value}, text="'05"))) == 1


# #1585 (NECRGC YIXQFB 2642): stage 4 read "3-16" as 1916-03, but stage 6
# prints the duration "03/16-07/21", so the wrong century never reaches the
# page; 2743 printed "1909-1908" and is true.
_WRONG_CENTURY_GRANT = _fields_entry("M2B", {"start_date": "1916-03-01"},
                                     text="Example grant 3-16 to 7-21", idx=2642)


def test_implausible_year_silent_when_the_render_never_prints_the_year():
    blocks = [("table", "Project title:\nExample grant\nDuration of support:\n03/16-07/21")]
    assert lint_implausible_year({"entries": [_WRONG_CENTURY_GRANT]}, None, blocks) == []


def test_implausible_year_fires_when_the_render_prints_the_year():
    blocks = [("table", "Project title:\nExample grant\nDuration of support:\n1916-2021")]
    findings = lint_implausible_year({"entries": [_WRONG_CENTURY_GRANT]}, None, blocks)
    assert len(findings) == 1 and "start_date=1916" in findings[0]["message"]


def test_implausible_year_without_a_render_judges_stage_4_alone():
    assert len(lint_implausible_year({"entries": [_WRONG_CENTURY_GRANT]})) == 1


def _degree(year, text=None, code="B1"):
    return _fields_entry(code, {"degree": "MD", "year": year},
                         text=f"MD, Example University {year}" if text is None else text)


def test_implausible_year_floor_rises_to_ten_years_before_the_earliest_degree():
    floor = 1990 - DEGREE_YEAR_LEAD
    old = _fields_entry("H", {"date": str(floor - 1)}, text="Example prize")
    edge = _fields_entry("H", {"date": str(floor)}, text="Example prize")
    findings = _implausible(_degree("1995"), _degree("1990"), old, edge)
    assert len(findings) == 1
    assert f"date={floor - 1}" in findings[0]["message"]
    assert f"earliest degree year, 1990" in findings[0]["message"]


@pytest.mark.parametrize("degree", [
    _degree("1990", text="MD, Example University"),       # degree year not written
    _degree("1990", code="B2"),                           # not an academic degree
    _degree("1925"),                                      # degree itself pre-floor
])
def test_implausible_year_degree_floor_needs_a_written_plausible_b1_year(degree):
    later = _fields_entry("H", {"date": "1975"}, text="Prize '75")
    assert _implausible(degree, later) == []


def test_implausible_year_text_match_is_bounded_on_the_left():
    """1902 inside a longer number is not the year written."""
    findings = _implausible(_fields_entry("R", {"date": "1902"}, text="No. 21902, 11/02"))
    assert len(findings) == 1


def test_implausible_year_evidence_is_the_truncated_entry_text():
    text = "11/02 " + "y" * (FIELD_EVIDENCE_VALUE_CHARS + 20)
    findings = _implausible(_fields_entry("R", {"date": "1902"}, text=text))
    assert findings[0]["evidence"] == [text[:FIELD_EVIDENCE_VALUE_CHARS]]


def test_implausible_year_degree_floor_applies_only_above_the_fixed_floor():
    """A degree exactly DEGREE_YEAR_LEAD years above the fixed floor sets no
    floor of its own: the fixed floor and its reason stand."""
    findings = _implausible(
        _degree(str(IMPLAUSIBLE_YEAR_FLOOR + DEGREE_YEAR_LEAD)),
        _fields_entry("H", {"date": "1929"}, text="'29"))
    assert len(findings) == 1
    assert "no two-digit year resolves below it" in findings[0]["message"]


def test_implausible_year_a_pre_floor_degree_year_does_not_mask_a_later_one():
    """A degree year that is itself a wrong century is not the earliest
    degree: the next written B1 year sets the floor."""
    findings = _implausible(_degree("1925"), _degree("1990"),
                            _fields_entry("H", {"date": "1975"}, text="Example prize"))
    assert len(findings) == 1
    assert "earliest degree year, 1990" in findings[0]["message"]


def test_implausible_year_degree_floor_never_drops_below_the_fixed_floor():
    findings = _implausible(_degree("1935"),
                            _fields_entry("H", {"date": "1929"}, text="'29"))
    assert len(findings) == 1
    assert f"before {IMPLAUSIBLE_YEAR_FLOOR}" in findings[0]["message"]


def test_implausible_year_a_two_digit_year_in_its_pivot_century_is_stated():
    """s7ab QZWBKQ's shape: a CV writing every date as m/yy. "9/68" read as
    1968 is the right century, and a B1 "5/72" sets the degree floor (a
    Ph.D. year written in four digits used to set it alone, decades late)."""
    findings = _implausible(
        _fields_entry("B1", {"dates_attended": {"start_date": "1968-09", "end_date": "1972-05"}},
                      text="9/68-5/72 Example College; B.A."),
        _fields_entry("B1", {"dates_attended": {"start_date": "1995-08", "end_date": "1999-05"}},
                      text="8/1995-5/1999 Example Institute; Ph.D."),
        _fields_entry("C", {"start_date": "1978", "end_date": "1979"},
                      text="7/78-6/79 Internship, Example Hospital"))
    assert findings == []


def test_implausible_year_degree_floor_reads_a_two_digit_degree_year():
    """The B.A. "9/68" sets the floor (1958), not the four-digit Ph.D. year
    alone (1990): an undated 1975 is above the floor, so it is no wrong
    century -- year_not_in_source reports it instead."""
    entries = [
        _fields_entry("B1", {"dates_attended": {"start_date": "1968-09", "end_date": "1972-05"}},
                      text="9/68-5/72 Example College; B.A."),
        _fields_entry("B1", {"year": "2000"}, text="Ph.D., Example Institute, 2000"),
        _fields_entry("H", {"date": "1975"}, text="Example prize", idx=60)]
    assert _implausible(*entries) == []
    assert len(lint_year_not_in_source({"entries": entries})) == 1


def test_implausible_year_a_range_shorthand_end_is_written():
    """"1975-79" writes 1979, below a 1990 degree's floor: not a wrong
    century."""
    findings = _implausible(_degree("1990"), _fields_entry(
        "P", {"start_date": "1975", "end_date": "1979"}, text="Example committee 1975-79"))
    assert findings == []


def test_implausible_year_judges_the_date_a_formatter_rendered():
    """EBYSBC MIFYLG 234's shape: stage 4 wrote 1900 for a written-out date;
    5c's text, which stage 6 renders instead of the field, has the text's
    year. Judged only when the formatter's text drops the stage-4 year."""
    entry = _fields_entry("K4", {"date": "1900-03-03"},
                          text="12. Example lecture to fellows, March 3, 2014.", idx=34)
    entry["element_idx_end"] = 35

    def stage5d(formatted):
        return {"entries": [{"element_idx_start": 34, "element_idx_end": 35,
                             "extracted_fields": {"formatted_text": formatted}}]}
    assert len(lint_implausible_year({"entries": [entry]})) == 1
    assert lint_implausible_year({"entries": [entry]},
                                 stage5d("**2014-03-03** - Example lecture")) == []
    assert len(lint_implausible_year({"entries": [entry]},
                                     stage5d("**1900-03-03** - Example lecture"))) == 1
    # A span two 5d entries share says nothing about which one this is.
    shared = stage5d("**2014-03-03** - Example lecture")
    shared["entries"] *= 2
    assert len(lint_implausible_year({"entries": [entry]}, shared)) == 1


def test_implausible_year_ceiling_is_info_for_a_source_typo_warn_otherwise():
    """EBYSBC VNUAHA 175's shape: the source itself mistypes the end year.
    Stage 4 copied it faithfully; a reviewer should still see it."""
    assert IMPLAUSIBLE_YEAR_CEILING == 2100
    typo = _implausible(_fields_entry("P", {"start_date": "2013", "end_date": "7013"},
                                      text="Example committee, 2013-7013", idx=175))
    assert len(typo) == 1 and typo[0]["severity"] == "INFO"
    assert "entry 175 (P): end_date=7013 -- after 2100" in typo[0]["message"]
    made_up = _implausible(_fields_entry("P", {"end_date": "2201"},
                                         text="Example committee, 2010-2012"))
    assert len(made_up) == 1 and made_up[0]["severity"] == "WARN"
    assert _implausible(_fields_entry("P", {"end_date": "2100"}, text="until 2100")) == []


def test_implausible_year_leaves_the_value_alone():
    entry = _fields_entry("R", {"date": "1902-11"}, text="11/02")
    _implausible(entry)
    assert entry["extracted_fields"] == {"date": "1902-11"}


# ==========================================================================
# lint_multi_record_coverage: an entry holding several records that stage 4
# returned as one (#1243). Every name, place and value below is invented.

_TWO_ROLES = ("Lecturer, Northfield University School of Medicine, 2001-2005 "
              "Visiting Instructor of Pathology, Lakeside Hospital Institute, 2006-2008")
_FIRST_ROLE = {"title": "Lecturer", "institution": "Northfield University School of Medicine",
               "start_date": "2001", "end_date": "2005"}
_FIRST_ROLE_ROW = "Lecturer | Northfield University School of Medicine | 2001-2005"


def _multi_record(text, fields, code="D1", lines=(_FIRST_ROLE_ROW,)):
    entry = {"taxonomy_code": code, "element_idx_start": 7, "text": text,
             "extracted_fields": fields}
    return lint_multi_record_coverage({"entries": [entry]}, [("p", line) for line in lines])


def test_multi_record_second_dated_clause_absent_is_warn():
    findings = _multi_record(_TWO_ROLES, _FIRST_ROLE)
    assert findings == [{
        "lint": "multi_record_coverage", "severity": "WARN",
        "message": "entry 7 (D1): 2 record-shaped clauses, one stage-4 record; "
                   "1 other clause(s) on no line of the output (#1243)",
        "evidence": ["Visiting Instructor of Pathology, Lakeside Hospital Institute, 2006-2008"],
        "status": "ran", "reason": ""}]


def test_multi_record_second_clause_on_a_rendered_line_is_info():
    findings = _multi_record(_TWO_ROLES, _FIRST_ROLE, lines=(
        _FIRST_ROLE_ROW,
        "Visiting Instructor of Pathology | Lakeside Hospital Institute | 2006-2008"))
    assert [f["severity"] for f in findings] == ["INFO"]
    assert findings[0]["message"].endswith("the other clause(s) are in the output (#1243)")
    assert findings[0]["evidence"] == [
        "Visiting Instructor of Pathology, Lakeside Hospital Institute, 2006-2008"]


@pytest.mark.parametrize("lines", [
    # the clause's words on one line, its years on another
    (_FIRST_ROLE_ROW, "Visiting Instructor of Pathology | Lakeside Hospital Institute",
     "Term 2006-2008"),
    # the same, as two rows of one table block
    (_FIRST_ROLE_ROW,
     "Visiting Instructor of Pathology\tLakeside Hospital Institute\nTerm 2006-2008"),
    # a year inside a longer number is not that year
    (_FIRST_ROLE_ROW,
     "Visiting Instructor of Pathology | Lakeside Hospital Institute | 2008 | Room 120064"),
    # a year with a digit before it, or after it, is not that year
    (_FIRST_ROLE_ROW,
     "Visiting Instructor of Pathology | Lakeside Hospital Institute | 2008 | Room 12006"),
    (_FIRST_ROLE_ROW,
     "Visiting Instructor of Pathology | Lakeside Hospital Institute | 2008 | Room 20061"),
])
def test_multi_record_one_line_must_carry_the_clause_words_and_years(lines):
    """The render check reads line by line, a table block's rows included:
    words on one line and years on another are not one rendered record."""
    findings = _multi_record(_TWO_ROLES, _FIRST_ROLE, lines=lines)
    assert [f["severity"] for f in findings] == ["WARN"]


@pytest.mark.parametrize("first, second", [
    ("3/02-11/03", "6/09-8/11"),                     # month and two-digit year
    ("Jul \u201896-Jun \u201897", "Jul \u201997-Jun \u201901"),  # curly apostrophe years
    ("Jul '96-Jun '97", "Jul '97-Jun '01"),           # straight apostrophe years
])
def test_multi_record_reads_two_digit_year_dates(first, second):
    """Some CVs (RCBKFG) write every date in two digits, and the lint
    read no clause. Each two-digit year takes the shared century pivot, so
    the second clause's years match the rendered four-digit ones. No ';'
    joins the two roles, so only the dates can split them."""
    text = (f"Lecturer, Northfield University School of Medicine, {first} "
            f"Visiting Instructor of Pathology, Lakeside Hospital Institute, {second}")
    findings = _multi_record(text, _FIRST_ROLE)
    assert [f["severity"] for f in findings] == ["WARN"]
    end = {"6/09-8/11": "2011"}.get(second, "2001")
    start = {"6/09-8/11": "2009"}.get(second, "1997")
    findings = _multi_record(text, _FIRST_ROLE, lines=(
        _FIRST_ROLE_ROW,
        f"Visiting Instructor of Pathology | Lakeside Hospital Institute | {start}-{end}"))
    assert [f["severity"] for f in findings] == ["INFO"]


@pytest.mark.parametrize("not_a_date", [
    "3/14/06",     # a day of m/d/yy
    "13/05",       # no month 13
    "5/2/08/09",   # a run of slashed numbers
    "Lab'06",      # an apostrophe after a letter
])
def test_multi_record_two_digit_year_needs_a_month_or_an_apostrophe(not_a_date):
    """Read as a date, the token would make a second dated clause. The other
    clause's dates are two-digit too: beside a four-digit year, no two-digit
    date is read at all."""
    text = (f"Lecturer, Northfield University School of Medicine, {not_a_date} "
            "Visiting Instructor of Pathology, Lakeside Hospital Institute, 6/06-8/08")
    assert _multi_record(text, _FIRST_ROLE, lines=()) == []
    dated = text.replace(not_a_date, "3/02")
    assert [f["severity"] for f in _multi_record(dated, _FIRST_ROLE, lines=())] == ["WARN"]


@pytest.mark.parametrize("note", [
    "no-cost extension through 06/09",   # 126-run corpus 2068 537
    "Degree conferred 6/83",             # web187 16
    "set in the aftermath of 9/11",      # web200 153
    "Example Society Fellow '09",
])
def test_multi_record_reads_no_two_digit_date_beside_a_four_digit_year(note):
    """An entry that writes a four-digit year dates its records that way; a
    two-digit date in it is a note on the record, not a second record."""
    text = f"Visiting Instructor of Pathology, Lakeside Hospital Institute, 2006-2008, {note}"
    assert _multi_record(text, _FIRST_ROLE, lines=()) == []


def test_multi_record_through_joins_two_years_into_one_date():
    text = ("Lecturer, Northfield University School of Medicine, 2001 through 2005\t"
            "Visiting Instructor of Pathology, Lakeside Hospital Institute, 2006-2008")
    findings = _multi_record(text, {
        "title": "Visiting Instructor of Pathology", "institution": "Lakeside Hospital Institute",
        "start_date": "2006", "end_date": "2008"}, lines=(
        "Visiting Instructor of Pathology | Lakeside Hospital Institute | 2006-2008",))
    assert findings[0]["message"].startswith("entry 7 (D1): 2 record-shaped clauses")
    assert findings[0]["evidence"] == [
        "Lecturer, Northfield University School of Medicine, 2001 through 2005"]


@pytest.mark.parametrize("prefix", ["", "June ", "July ", "The "])
def test_multi_record_a_part_opening_with_a_date_gives_each_date_the_words_after_it(prefix):
    """A month or a filler word before the first year still opens the part
    with a date."""
    text = f"{prefix}2013 Example Workshop, Lakeport; June 2014 Sample Seminar, Riverton"
    findings = _multi_record(text, {
        "title": "Example Workshop", "location": "Lakeport", "date": "2013"},
        code="R", lines=())
    assert findings[0]["evidence"] == ["2014 Sample Seminar, Riverton"]


@pytest.mark.parametrize("closing", [")", ".)", " )", ", 2)"])
def test_multi_record_a_year_that_closes_an_aside_leaves_it(closing):
    """'(Poster Prize 2012.)': the words after the closing parenthesis are
    outside the aside, so they are a clause of their own."""
    text = (f"2011 Example Workshop, Lakeport (Poster Prize 2012{closing} "
            "Sample Seminar on Wound Care, Riverton")
    findings = _multi_record(text, {
        "title": "Example Workshop", "location": "Lakeport", "date": "2011"},
        code="R", lines=())
    assert [f["severity"] for f in findings] == ["WARN"]


@pytest.mark.parametrize("separator", ["\n", "\t", " | "])
def test_multi_record_each_strongly_separated_part_reads_its_own_layout(separator):
    """A line, cell or pipe-joined cell ends a part: a part that opens with a
    date gives it the words after it even when the part before it put its
    date last."""
    text = f"Example Workshop, Lakeport, 2005{separator}2006 Sample Seminar, Riverton"
    findings = _multi_record(text, {
        "title": "Example Workshop", "location": "Lakeport", "date": "2005"},
        code="R", lines=())
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["evidence"] == ["2006 Sample Seminar, Riverton"]


def test_multi_record_a_three_letter_word_before_the_first_date_is_a_payload():
    """'Art Lab, <years>; <committee>, <years>' puts each date after its
    record: a three-letter name before the first date is words, not a date
    prefix."""
    text = "Art Lab, 2001-2003; Sample Seminar Committee, Riverton, 2004-2006"
    findings = _multi_record(text, {
        "committee_name": "Art Lab", "start_date": "2001", "end_date": "2003"},
        code="P", lines=())
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["evidence"] == ["Sample Seminar Committee, Riverton, 2004-2006"]


def test_multi_record_an_open_parenthesis_after_a_late_date_is_no_aside():
    """Only a part that opens with a date reads a parenthesis left open after
    a later date as that clause's aside; a part that puts its dates last
    keeps the clause before the date."""
    text = ("Lecturer (Northfield University School of Medicine, 2001-2005), "
            "Visiting Instructor of Pathology (Lakeside Hospital Institute, 2006-2008; adjunct)")
    findings = _multi_record(text, _FIRST_ROLE, lines=())
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "2 record-shaped clauses" in findings[0]["message"]


def test_multi_record_the_record_s_own_clause_is_never_reported():
    """The clause the record stands for is skipped even when it carries
    words the record lacks."""
    findings = _multi_record(_TWO_ROLES, {
        "title": "Lecturer", "institution": "Northfield", "start_date": "2001",
        "end_date": "2005"}, lines=())
    assert "1 other clause(s)" in findings[0]["message"]
    assert findings[0]["evidence"] == [
        "Visiting Instructor of Pathology, Lakeside Hospital Institute, 2006-2008"]


@pytest.mark.parametrize("talk", [
    "2014 Lecture on wound healing outcomes",
    # a date word is not a lowercase word
    "2014 Seminar on wound healing outcomes, ongoing",
])
def test_multi_record_a_short_lowercase_clause_is_not_prose(talk):
    """Three lowercase 4+-letter words, and short words like 'on', are below
    PROSE_MIN_LOWERCASE_WORDS: a talk title in sentence case is a
    record."""
    text = f"2013 Example Workshop, Lakeport\t{talk}"
    findings = _multi_record(text, {
        "title": "Example Workshop", "location": "Lakeport", "date": "2013"},
        code="R", lines=())
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["evidence"] == [talk]


def test_multi_record_the_first_clause_is_never_an_aside():
    """An aside qualifies the clause before it; the first clause has none."""
    text = "(2010 Example Workshop, Lakeport) 2011 Sample Seminar, Riverton"
    findings = _multi_record(text, {
        "title": "Sample Seminar", "location": "Riverton", "date": "2011"},
        code="R", lines=())
    assert findings[0]["evidence"] == ["2010 Example Workshop, Lakeport"]


def test_multi_record_a_sentence_case_title_in_a_capitalised_clause_is_not_prose():
    """Four lowercase words are not a sentence when capitalised ones
    outnumber them."""
    text = ("2013 Example Workshop, Lakeport\t"
            "2014 Northfield Surgical Society Annual Meeting, Riverton: wound repair after burns")
    findings = _multi_record(text, {
        "title": "Example Workshop", "location": "Lakeport", "date": "2013"},
        code="R", lines=())
    assert [f["severity"] for f in findings] == ["WARN"]


def test_multi_record_clause_verdict_comes_before_the_fused_values():
    """An entry with two dated clauses and two mentees gets the clause
    finding, which names what is missing."""
    text = ("2015-2017 Ada Quill, Resident, Lakeside Hospital\t"
            "2018-2020 Bo Renner, Fellow, Northfield University")
    findings = _multi_record(text, {
        "mentee_name": "Ada Quill and Bo Renner", "site_position": "Lakeside Hospital",
        "start_date": "2015", "end_date": "2017"}, code="N3B", lines=())
    assert len(findings) == 1
    assert findings[0]["message"].startswith("entry 7 (N3B): 2 record-shaped clauses")


def test_multi_record_same_words_beside_other_years_do_not_vouch():
    """The same title held at another time is a different record."""
    findings = _multi_record(_TWO_ROLES, _FIRST_ROLE, lines=(
        _FIRST_ROLE_ROW,
        "Visiting Instructor of Pathology | Lakeside Hospital Institute | 2011-2014"))
    assert [f["severity"] for f in findings] == ["WARN"]


def test_multi_record_the_record_may_stand_for_any_clause():
    """Stage 4 kept the second role; the first is the one left out."""
    findings = _multi_record(_TWO_ROLES, {
        "title": "Visiting Instructor of Pathology", "institution": "Lakeside Hospital Institute",
        "start_date": "2006", "end_date": "2008"}, lines=(
        "Visiting Instructor of Pathology | Lakeside Hospital Institute | 2006-2008",))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["evidence"] == ["Lecturer, Northfield University School of Medicine, 2001-2005"]


def test_multi_record_render_check_looks_for_the_words_the_record_lacks():
    """A line carrying the clause's shared words (its institution) and a
    word or two of its own does not render the left-out role."""
    text = ("Lecturer, Northfield University School of Medicine, 2001-2005\t"
            "Visiting Instructor of Pathology, Northfield University School of Medicine, 2006-2008")
    findings = _multi_record(text, _FIRST_ROLE, lines=(
        _FIRST_ROLE_ROW,
        "Pathology Seminar | Northfield University School of Medicine | 2006-2008"))
    assert [f["severity"] for f in findings] == ["WARN"]


def test_multi_record_dates_with_no_words_between_them_stay_one_clause():
    """'2006; 2008' are two years of one role: both must be on the line."""
    text = ("Lecturer, Northfield University School of Medicine, 2001-2005\t"
            "Visiting Instructor of Pathology, Lakeside Hospital Institute, 2006; 2008")
    findings = _multi_record(text, _FIRST_ROLE, lines=(
        _FIRST_ROLE_ROW, "Visiting Instructor of Pathology | Lakeside Hospital Institute | 2006"))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "2 record-shaped clauses" in findings[0]["message"]


def test_multi_record_and_joins_two_years_into_one_date():
    """'2003 and 2005' is one date of one workshop, not a clause of its own."""
    text = "2003 and 2005 Example Workshop, Lakeport; 2006 Sample Seminar, Riverton"
    findings = _multi_record(text, {
        "title": "Example Workshop", "location": "Lakeport", "date": "2003; 2005"},
        code="R", lines=())
    assert findings[0]["message"].startswith("entry 7 (R): 2 record-shaped clauses")
    assert findings[0]["evidence"] == ["2006 Sample Seminar, Riverton"]


def test_multi_record_two_digit_end_year_stays_in_its_date():
    """'1991-93' is one date: its '93' does not open the next clause."""
    text = ("Junior Delegate, Planning Council, 1991-93; "
            "Senior Delegate, Curriculum Board, 1993-95")
    findings = _multi_record(text, {
        "role": "Junior Delegate", "committee_name": "Planning Council",
        "start_date": "1991", "end_date": "1993"}, code="P", lines=())
    assert findings[0]["evidence"] == ["Senior Delegate, Curriculum Board, 1993-95"]


def test_multi_record_reads_track_changed_insertions():
    """The clause the record left out, rendered as a tracked insertion, is in
    the output: the lint reads the doctor's own docx view, which includes
    `w:ins` text."""
    doc = Document()
    doc.add_paragraph(_FIRST_ROLE_ROW)
    doc.add_paragraph()._p.append(parse_xml(
        f'<w:ins {nsdecls("w")} w:id="1" w:author="a" w:date="2026-10-02T00:00:00Z">'
        '<w:r><w:t>Visiting Instructor of Pathology, Lakeside Hospital Institute, '
        '2006-2008</w:t></w:r></w:ins>'))
    entry = {"taxonomy_code": "D1", "element_idx_start": 7, "text": _TWO_ROLES,
             "extracted_fields": _FIRST_ROLE}
    findings = lint_multi_record_coverage({"entries": [entry]}, docx_body_blocks(doc))
    assert [f["severity"] for f in findings] == ["INFO"]


def test_multi_record_year_led_clauses_take_the_words_after_their_year():
    text = ("2013 Society of Example Medicine, Session chair, Riverton "
            "2013 Academy of Sample Surgery, Grand rounds on wound healing, Lakeport")
    findings = _multi_record(text, {
        "event_name": "Society of Example Medicine", "role": "Session chair",
        "location": "Riverton", "date": "2013"}, code="R", lines=())
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["evidence"] == [
        "2013 Academy of Sample Surgery, Grand rounds on wound healing, Lakeport"]


def test_multi_record_evidence_is_capped_and_truncated():
    talks = " ".join((
        "2013 Alder Grove Workshop, Lakeport", "2013 Birch Hollow Seminar, Riverton",
        "2013 Cedar Ridge Colloquium, Northfield", "2013 Douglas Fjord Lecture, Eastvale",
        "2013 Elmwood Basin Symposium, Westbrook"))
    findings = _multi_record(talks, {
        "title": "Alder Grove Workshop", "location": "Lakeport", "date": "2013"},
        code="R", lines=())
    assert "4 other clause(s)" in findings[0]["message"]
    assert len(findings[0]["evidence"]) == FIELD_EVIDENCE_MAX_VALUES
    long_clause = "2013 " + "Wordy " * 40 + "Symposium"
    findings = _multi_record(f"2015 Short Talk, Lakeport {long_clause}", {
        "title": "Short Talk", "location": "Lakeport", "date": "2015"}, code="R", lines=())
    assert len(findings[0]["evidence"][0]) == FIELD_EVIDENCE_VALUE_CHARS


@pytest.mark.parametrize("separator", ["\t", "; "])
def test_multi_record_undated_title_and_institution_parts(separator):
    """A hospital post with the concurrent faculty rank in the next cell, one
    date range for both (the TAUBPU-01 shape)."""
    text = (f"2009-2013 Attending Surgeon, Lakeside Hospital, Riverton{separator}"
            "Assistant Professor, Northfield University College of Medicine")
    findings = _multi_record(text, {
        "title": "Attending Surgeon", "institution": "Lakeside Hospital, Riverton",
        "start_date": "2009", "end_date": "2013"}, code="D2",
        lines=("Attending Surgeon | Lakeside Hospital, Riverton | 2009-2013",))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["evidence"] == [
        "Assistant Professor, Northfield University College of Medicine"]


@pytest.mark.parametrize("second_part", [
    "Assistant Professor of Surgery",  # a title, no institution
    "Northfield University College of Medicine",  # an institution, no title
    # a PI named in a credit line is not the owner's role
    "Principal Investigator, Northfield University Research Institute",
])
def test_multi_record_an_undated_part_needs_a_title_and_an_institution(second_part):
    text = f"Attending Surgeon, Lakeside Hospital, Riverton\t{second_part}"
    assert _multi_record(text, {
        "title": "Attending Surgeon", "institution": "Lakeside Hospital, Riverton"},
        code="D2", lines=()) == []


def test_multi_record_new_years_count_toward_the_minimum():
    """One new word and one new year: a nationwide term after a regional one."""
    text = ("Society of Example Medicine\tTreasurer (Western Region), 2002-2004\t"
            "Treasurer (Nationwide), 2004-2008")
    findings = _multi_record(text, {
        "role": "Treasurer (Western Region)", "organization": "Society of Example Medicine",
        "start_date": "2002", "end_date": "2004"}, code="Q1", lines=(
        "Treasurer (Western Region) | Society of Example Medicine | 2002-2004",))
    assert [f["severity"] for f in findings] == ["WARN"]


def test_multi_record_a_clause_with_one_new_word_is_checked_by_all_its_words():
    """A line carrying only the clause's one new word, beside its years, does
    not render it: with fewer than MULTI_RECORD_MIN_NEW new words the render
    check looks for all of them."""
    text = ("Society of Example Medicine\tTreasurer (Western Region), 2002-2004\t"
            "Treasurer (Nationwide), 2004-2008")
    findings = _multi_record(text, {
        "role": "Treasurer (Western Region)", "organization": "Society of Example Medicine",
        "start_date": "2002", "end_date": "2004"}, code="Q1", lines=(
        "Treasurer (Western Region) | Society of Example Medicine | 2002-2004",
        "Nationwide Board | 2004-2008"))
    assert [f["severity"] for f in findings] == ["WARN"]


@pytest.mark.parametrize("text, fields", [
    # only new years: the same role held again is not reported
    ("Member, Library Committee, 2014-2015\tMember, Library Committee, 2009-2010",
     {"role": "Member", "committee_name": "Library Committee",
      "start_date": "2014", "end_date": "2015"}),
    # one new word and one new year out of six: below MULTI_RECORD_NEW_SHARE
    ("Imaging Search Committee, Department of Radiology Science, 2012-2013\t"
     "Genetics Search Committee, Department of Radiology Science, 2011",
     {"committee_name": "Imaging Search Committee",
      "institution": "Department of Radiology Science", "start_date": "2012",
      "end_date": "2013"}),
    # the record holds both clauses' words
    ("Member, Society of Example Medicine, 2001-2003; Chair, Society of Example Medicine, "
     "2004-2006", {"role": "Member; Chair", "organization": "Society of Example Medicine",
                   "start_date": "2001", "end_date": "2006"}),
    # several years of one record: dates with no words between them
    ("Visiting Professor, Northfield University, 2013 and 2015, 2017",
     {"title": "Visiting Professor", "institution": "Northfield University",
      "start_date": "2013"}),
    # the same role again: its only new words are date words
    ("Member, Society of Example Medicine, 2001-2005\t"
     "Member, Society of Example Medicine, January 2006 - present",
     {"role": "Member", "committee_name": "Society of Example Medicine",
      "start_date": "2001", "end_date": "2005"}),
    # one new word and no new year: below MULTI_RECORD_MIN_NEW
    ("Member, Society of Example Medicine, 2005\tFellow, 2005",
     {"role": "Member", "committee_name": "Society of Example Medicine", "start_date": "2005"}),
    # a connective is not a distinctive word
    ("Mentor, Northfield University, 2019\tMentor through Lakeside, 2019",
     {"role": "Mentor", "committee_name": "Northfield University", "start_date": "2019"}),
    # an open end ("ongoing", "present") is a date word, not a new word
    ("Treasurer, Example Society, 2001-2005\tTreasurer, 2006 - ongoing",
     {"role": "Treasurer", "organization": "Example Society", "start_date": "2001",
      "end_date": "2005"}),
    ("Treasurer, Example Society, 2001-2005\t2006 - present Treasurer",
     {"role": "Treasurer", "organization": "Example Society", "start_date": "2001",
      "end_date": "2005"}),
    # two new words out of four words and two years: the years count toward
    # MULTI_RECORD_NEW_SHARE's denominator
    ("Member, Library Committee, 2014-2015\tSenior Chair, Library Committee, 2014-2015",
     {"role": "Member", "committee_name": "Library Committee", "start_date": "2014",
      "end_date": "2015"}),
    # a year inside a longer number is no date
    ("Lecturer, Northfield University School of Medicine, 2001-2005, Suite 42019",
     {"title": "Lecturer", "institution": "Northfield University School of Medicine",
      "start_date": "2001", "end_date": "2005"}),
])
def test_multi_record_silent_when_the_other_clause_is_no_new_record(text, fields):
    assert _multi_record(text, fields, code="P", lines=()) == []


@pytest.mark.parametrize("text, fields, code", [
    # an aside that never closes inside its clause
    ("Residency in Family Medicine, Northfield University 2004-2007 "
     "(on the combined track, ended 2008)",
     {"training_type": "Residency", "specialty": "Family Medicine",
      "institution": "Northfield University", "start_date": "2004", "end_date": "2007"}, "C"),
    # an aside holding a parenthesis of its own, which closes first (#1243)
    ("Residency in Family Medicine, Northfield University 2004-2007 "
     "(on the combined track (CT), ended 2008)",
     {"training_type": "Residency", "specialty": "Family Medicine",
      "institution": "Northfield University", "start_date": "2004", "end_date": "2007"}, "C"),
    # an aside an earlier clause opened, after a year-led clause
    ("2010-2013 Bo Renner, Resident, Lakeside Hospital (won the Example Award 2012, "
     "Annual Meeting, Lakeport).",
     {"mentee_name": "Bo Renner", "site_position": "Lakeside Hospital",
      "mentee_level": "Resident", "start_date": "2010", "end_date": "2013"}, "N3B"),
    # a sentence about the record
    ("2014 Example Leadership Award, Lakeside Clinic\tgiven for steady dedication and "
     "service to the clinic and its patients over many years 2001-2014",
     {"award_name": "Example Leadership Award", "granting_body": "Lakeside Clinic",
      "date": "2014"}, "H"),
    # how the owner took part, not another record
    ("Invited Speaker, 2019\tExample Symposium on Wound Healing, Lakeport, 2019",
     {"title": "Wound Healing", "event_name": "Example Symposium on Wound Healing",
      "location": "Lakeport", "date": "2019"}, "R"),
    # an aside that closes with nothing but a year after it
    ("Member, Example Society, 2001-2005 (Section on Rural Practice) 2003",
     {"role": "Member", "organization": "Example Society", "start_date": "2001",
      "end_date": "2005"}, "I"),
    # a bracketed note on the record
    ("2011 Wound Care Update, Example Institute, Lakeport\t"
     "June 2011. [6.5 continuing education credits]",
     {"title": "Wound Care Update", "event_name": "Example Institute",
      "location": "Lakeport", "date": "2011"}, "R"),
    # a part's opening label names a field, not a value
    ("Fellow, Society of Example Medicine, 2010-2014\t"
     "Committees: Society of Example Medicine, 2012",
     {"membership_type": "Fellow", "organization": "Society of Example Medicine",
      "start_date": "2010", "end_date": "2014"}, "I"),
])
def test_multi_record_silent_on_a_clause_that_is_the_records_own_detail(text, fields, code):
    assert _multi_record(text, fields, code=code, lines=()) == []


@pytest.mark.parametrize("code", ["S1", "K1", "T", "A", "J", "N4"])
def test_multi_record_skips_the_codes_offschema_skips(code):
    assert _multi_record(_TWO_ROLES, _FIRST_ROLE, code=code) == []


def test_multi_record_skips_an_entry_stage4_returned_several_records_for():
    """Stage 4 returned two records, so a clause with words of its own is not
    judged, even where the second record holds fewer of the text's words
    than the text."""
    fields = {**_FIRST_ROLE, STAGE4_RECORDS_KEY: [
        {"title": "Visiting Instructor"}, dict(_FIRST_ROLE)]}
    assert _multi_record(_TWO_ROLES, fields) == []


# A committee membership span with an office held inside it; stage 4 kept the
# office. Every name, word and date below is invented.
_MEMBERSHIP_THEN_CHAIR = "Example Admissions Committee, 2011-2016, Chair 2014-15."
_CHAIR_ONLY = {"leadership_role": "Chair", "division_department": "Example Admissions Committee",
               "start_date": "2014", "end_date": "2015"}
_CHAIR_ROW = "Chair | Example Admissions Committee | 2014-2015"


def test_multi_record_membership_span_outside_the_kept_office_is_warn():
    findings = _multi_record(_MEMBERSHIP_THEN_CHAIR, _CHAIR_ONLY, code="O", lines=(_CHAIR_ROW,))
    assert findings == [{
        "lint": "multi_record_coverage", "severity": "WARN",
        "message": "entry 7 (O): 2 record-shaped clauses, one stage-4 record; "
                   f"1 other clause(s) on no line of the output (#1243) [{CLAUSE_SPAN_OUTSIDE}]",
        "evidence": ["Example Admissions Committee, 2011-2016"],
        "status": "ran", "reason": ""}]


def test_multi_record_membership_span_on_a_rendered_line_is_info():
    findings = _multi_record(_MEMBERSHIP_THEN_CHAIR, _CHAIR_ONLY, code="O", lines=(
        _CHAIR_ROW, "Member | Example Admissions Committee | 2011-2016"))
    assert [f["severity"] for f in findings] == ["INFO"]
    assert findings[0]["message"].endswith(
        f"the other clause(s) are in the output (#1243) [{CLAUSE_SPAN_OUTSIDE}]")


def test_multi_record_membership_span_counts_beside_two_officer_clauses():
    """Two memberships and the office of the second: both spans reach
    outside the office's year."""
    text = ("Example Faculty Senate, 1991-1996. Example Library Subcommittee, "
            "1992-1994; President, 1994.")
    findings = _multi_record(text, {
        "leadership_role": "President, Example Library Subcommittee",
        "division_department": "Example Faculty Senate", "start_date": "1994",
        "end_date": "1994"}, code="O", lines=())
    assert findings[0]["message"].startswith(
        "entry 7 (O): 3 record-shaped clauses, one stage-4 record; 2 other clause(s)")


@pytest.mark.parametrize("text, fields", [
    # the clause's year lies inside the record's span
    ("Example Admissions Committee, 2014, Chair 2013-2015.",
     {**_CHAIR_ONLY, "start_date": "2013", "end_date": "2015"}),
    # the record writes no year, so no clause is the one its dates stand for
    (_MEMBERSHIP_THEN_CHAIR, {**_CHAIR_ONLY, "start_date": None, "end_date": None}),
    # a clause with no word of its own is a date, not a membership
    ("Chair, Example Admissions Committee 2014-2015\t2009", _CHAIR_ONLY),
    # an undated part is not the clause the record's dates stand for
    ("Chair, Example Admissions Committee; Member, Example Admissions Committee, 2011-2016",
     {**_CHAIR_ONLY, "role": "Member", "start_date": "2019", "end_date": None}),
    # a sentence about the committee, not a record
    ("Example Committee member since the founding of the group in 2001; Chair 2006-2007",
     {"leadership_role": "Chair", "division_department": "Example Committee",
      "notes": "member since the founding of the group", "start_date": "2006",
      "end_date": "2007"}),
])
def test_multi_record_silent_on_a_span_the_record_has_no_claim_to_lack(text, fields):
    assert _multi_record(text, fields, code="O", lines=()) == []


# An entry stage 4 split into its two offices, leaving out the membership
# span they sit in. Invented text.
_SPLIT_OFFICES_TEXT = ("Example Guild, Example Archives Board,\t"
                       "Fall 2010-2019, Treasurer, fall 2012-14, President, fall 2014-2019")
_SPLIT_OFFICES = {"role": "President", "organization": "Example Guild, Example Archives Board",
                  "start_date": "2014", "end_date": "2019", STAGE4_RECORDS_KEY: [
                      {"role": "Treasurer", "organization": "Example Guild",
                       "start_date": "2012", "end_date": "2014"},
                      {"role": "President", "organization": "Example Archives Board",
                       "start_date": "2014", "end_date": "2019"}]}


def test_multi_record_split_entry_span_outside_every_record_is_warn():
    findings = _multi_record(_SPLIT_OFFICES_TEXT, _SPLIT_OFFICES, code="Q1", lines=(
        "Treasurer | Example Guild | 2012-2014",
        "President | Example Archives Board | 2014-2019"))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["message"] == (
        "entry 7 (Q1): 3 record-shaped clauses, 2 stage-4 records; 1 other clause(s) on "
        f"no line of the output (#1243) [{CLAUSE_SPAN_OUTSIDE}]")


def test_multi_record_split_entry_needs_no_role_the_clause_lacks():
    """On a split entry the records stand for several clauses, so the
    one-record rule that the record's clause name a role the left-out one
    lacks does not apply: each year outside every record's span is lost."""
    text = "Example Society Member 2001-2003\tExample Society Member 2005-2006"
    findings = _multi_record(text, {STAGE4_RECORDS_KEY: [
        {"role": "Member", "organization": "Example Society", "start_date": "2005",
         "end_date": "2006"}]}, code="I", lines=())
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["evidence"] == ["Example Society Member 2001-2003"]


def test_multi_record_split_entry_reads_each_record_s_own_span():
    """A year between two records' spans is covered by neither."""
    text = ("Example Society Member 2001-2002\tExample Society Member 2005-2006\t"
            "Example Society Member 2009-2010")
    findings = _multi_record(text, {STAGE4_RECORDS_KEY: [
        {"role": "Member", "organization": "Example Society", "start_date": "2001",
         "end_date": "2002"},
        {"role": "Member", "organization": "Example Society", "start_date": "2009",
         "end_date": "2010"}]}, code="I", lines=())
    assert findings[0]["evidence"] == ["Example Society Member 2005-2006"]


def test_multi_record_split_entry_records_with_no_year_cover_no_span():
    """Records that write no year give no span to read a clause against."""
    text = "Example Society Member 2001-2003\tExample Society Member 2005-2006"
    assert _multi_record(text, {STAGE4_RECORDS_KEY: [
        {"role": "Member", "organization": "Example Society"},
        {"role": "Member", "organization": "Example Society"}]}, code="I", lines=()) == []


def test_multi_record_the_record_s_dates_stand_for_the_clause_sharing_most_words():
    """Of the clauses whose years the record holds, the office it names (not
    a talk in the same year) is the one its dates stand for, so the
    membership span beside it is left out."""
    text = "Example Admissions Committee, 2011-2016, Chair 2014, Lakeside Gala 2015"
    findings = _multi_record(text, _CHAIR_ONLY, code="O", lines=())
    assert findings[0]["evidence"] == ["Example Admissions Committee, 2011-2016"]


def test_multi_record_split_entry_gets_no_fused_values_verdict():
    """Two licence numbers, each in its own record: the fused-values shapes
    read one record's fields, so a split entry is not theirs to judge."""
    text = "License 1234567, Lakeport; License 7654321, Riverton"
    assert _multi_record(text, {"license_number": "1234567", STAGE4_RECORDS_KEY: [
        {"license_number": "1234567", "state_country": "Lakeport"},
        {"license_number": "7654321", "state_country": "Riverton"}]},
        code="F1", lines=("1234567",)) == []


def test_multi_record_dated_event_beside_a_named_role_is_a_clause():
    """'<committee> member; <named> Symposium in March, 2019': one part names
    a title and an institution, the other is a dated event."""
    text = "Department-level: Example Hiring Committee member; Lakeview Symposium in March, 2019."
    findings = _multi_record(text, {"committee_name": "Example Hiring Committee",
                                    "role": "Member"}, code="P", lines=(
        "Example Hiring Committee | Member",))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert findings[0]["evidence"] == ["Lakeview Symposium in March, 2019"]


@pytest.mark.parametrize("text", [
    # no part names a title and an institution
    "Example Planning Group; Lakeview Teaching Symposium in March, 2019.",
    # one distinctive word beside the year is a note on the record
    "Example Hiring Committee member; elected 2019.",
    # an undated event is no clause
    "Example Hiring Committee member; Lakeview Teaching Symposium.",
    # a dated part sharing a word with the record is the record's own head
    "Example Hiring Committee member; Hiring Teaching Symposium in March, 2019.",
])
def test_multi_record_dated_event_needs_a_named_part_a_year_and_words(text):
    assert _multi_record(text, {"committee_name": "Example Hiring Committee",
                                "role": "Member"}, code="P", lines=()) == []


@pytest.mark.parametrize("code", ["M2A", "M2B", "M2C"])
@pytest.mark.parametrize("text, fields", [
    # a grant's own period beside the owner's role period inside it
    ("Example Sleep Study, Example Foundation, 1990-1996. Field Manager, 1993-1996",
     {"title": "Example Sleep Study", "agency": "Example Foundation", "pi_role": "Field Manager",
      "start_date": "1993", "end_date": "1996"}),
    # an award line beside the grant's credit line
    ("Northfield Bridge Supplement 2011-2012\tLakeside Program Director (PI)",
     {"title": "Scholars Research Program", "pi_role": "Program Director (PI)",
      "start_date": "2011", "end_date": "2012"}),
    # a split grant entry
    (_SPLIT_OFFICES_TEXT, _SPLIT_OFFICES),
])
def test_multi_record_grants_get_neither_the_span_nor_the_event_shape(code, text, fields):
    assert _multi_record(text, fields, code=code, lines=()) == []
    assert [f["severity"] for f in _multi_record(text, fields, code="Q1", lines=())] == ["WARN"]


def test_multi_record_is_silent_on_a_record_list_fan_out_splits():
    """Fan-out splits a list only when its values hold every word of the
    text, so every clause is covered and the lint needs no fan-out skip."""
    entry_fields = {"committee_name": "Alpha Board", "committees": [
        {"committee_name": "Alpha Board", "role": "Chair"},
        {"committee_name": "Beta Panel", "role": "Member"}]}
    text = "Alpha Board Chair 2001-2003\tBeta Panel Member 2004-2006"
    assert _multi_record(text, entry_fields, code="P", lines=()) == []


@pytest.mark.parametrize("names", [
    "Ada Quill; Bo Renner; Cy Tamsin",
    "Ada Quill, Bo Renner and Cy Tamsin",
])
@pytest.mark.parametrize("lines, severity, tail", [
    # every mentee is on a line: fused into the record's row
    (("Ada Quill, Bo Renner, Cy Tamsin | Resident | 2021",),
     "INFO", "each is on a line of the output"),
    # the third mentee is on no line
    (("Ada Quill, Bo Renner | Resident | 2021",), "WARN", "1 on no line of the output"),
])
def test_multi_record_several_mentees_in_one_record(names, lines, severity, tail):
    findings = _multi_record(f"Cohort of 2021: {names}", {
        "mentee_name": names, "start_date": "2021"}, code="N3B", lines=lines)
    assert [f["severity"] for f in findings] == [severity]
    assert findings[0]["message"] == (
        f"entry 7 (N3B): stage 4 returned one record naming 3 mentees; {tail} (#1243)")


def test_multi_record_a_mentee_name_with_no_long_word_counts_as_on_the_output():
    """A name with no 5+-letter word cannot be looked for on a line."""
    findings = _multi_record("Cohort of 2021: Al Fox and Ed Roe", {
        "mentee_name": "Al Fox and Ed Roe", "start_date": "2021"}, code="N3B",
        lines=("Residents | 2021",))
    assert [f["severity"] for f in findings] == ["INFO"]


def test_multi_record_a_mentee_name_that_is_not_a_string_is_skipped():
    assert _multi_record("2021 Ada Quill and Bo Renner", {
        "mentee_name": ["Ada Quill", "Bo Renner"], "start_date": "2021"},
        code="N3B", lines=()) == []


@pytest.mark.parametrize("names", ["Ada Quill", "Quill, Ada", "Ada Quill, PhD"])
def test_multi_record_one_mentee_is_silent(names):
    assert _multi_record(f"2021 {names}", {"mentee_name": names, "start_date": "2021"},
                         code="N3B", lines=()) == []


@pytest.mark.parametrize("lines, severity, tail", [
    # both years on the record's row
    (("Ph.D., Master of Arts | Northfield University | 1999; 1995",),
     "INFO", "each is on a line of the output"),
    # 1995 only on a line that is not the record's
    (("Ph.D., Master of Arts | Northfield University | 1999", "Example Lecture Series, 1995"),
     "WARN", "1 on no line of the output"),
])
def test_multi_record_two_degree_years_in_one_record(lines, severity, tail):
    text = "Doctoral Program: Northfield University\tDegree: Ph.D., 1999; Master of Arts, 1995"
    findings = _multi_record(text, {
        "degree": "Ph.D., Master of Arts", "institution": "Northfield University",
        "year": "1999; 1995"}, code="B1", lines=lines)
    assert [f["severity"] for f in findings] == [severity]
    assert findings[0]["message"] == (
        f"entry 7 (B1): stage 4 returned one record for 2 degree years; {tail} (#1243)")


@pytest.mark.parametrize("code, fields", [
    # one degree year
    ("B1", {"degree": "Ph.D.", "institution": "Northfield University", "year": "1999"}),
    # two years in `year` outside a degree record
    ("H", {"award_name": "Example Teaching Award", "granting_body": "Lakeside Clinic",
           "year": "2001; 2003"}),
])
def test_multi_record_degree_years_need_two_years_in_a_degree_record(code, fields):
    text = "Example Teaching Award, Lakeside Clinic, 2001, 2003" if code == "H" else (
        "Doctor of Philosophy, Northfield University, 1999")
    assert _multi_record(text, fields, code=code, lines=()) == []


_TWO_LICENCES = "Northland, Pharmacist 12-3-45678\nSouthland, Pharmacist 098765"


@pytest.mark.parametrize("fields, lines, severity, lost", [
    ({"state_country": "Northland", "license_number": "12-3-45678"},
     ("Northland | 12-3-45678",), "WARN", 1),
    ({"state_country": "Northland", "license_number": "12-3-45678"},
     ("Northland | 12-3-45678", "Southland | 098765"), "INFO", 0),
    ({"state_country": "Northland; Southland", "license_number": "12-3-45678",
      "notes": "also 098765"}, (), "INFO", 0),
    # a number split over two lines is on neither
    ({"state_country": "Northland", "license_number": "12-3-45678"},
     ("Northland | 12-3-45678", "Suite 09", "8765 Example Road"), "WARN", 1),
    # the same, as rows of one table block
    ({"state_country": "Northland", "license_number": "12-3-45678"},
     ("Northland | 12-3-45678\nSuite 09\n8765 Example Road",), "WARN", 1),
])
def test_multi_record_two_licence_numbers_in_one_record(fields, lines, severity, lost):
    findings = _multi_record(_TWO_LICENCES, fields, code="F1", lines=lines)
    assert [f["severity"] for f in findings] == [severity]
    assert f"for 2 numbers; {lost} in neither the record nor the output" in findings[0]["message"]


@pytest.mark.parametrize("lines, severity, lost", [
    (("Example Valve | 1234567",), "WARN", 1),
    (("Example Valve | 1234567", "Example Valve, second filing | 7654321"), "INFO", 0),
])
def test_multi_record_two_patent_numbers_in_one_record(lines, severity, lost):
    findings = _multi_record("Example Valve 1234567; Example Valve 7654321", {
        "title": "Example Valve", "patent_number": "1234567"}, code="M2D", lines=lines)
    assert [f["severity"] for f in findings] == [severity]
    assert f"for 2 numbers; {lost} in neither the record nor the output" in findings[0]["message"]


@pytest.mark.parametrize("text, fields, code", [
    # one number
    ("Northland, Pharmacist 12-3-45678",
     {"state_country": "Northland", "license_number": "12-3-45678"}, "F1"),
    # one number, filed nowhere: a field loss, not a second record
    ("Northland, Pharmacist 12-3-45678", {"state_country": "Northland"}, "F1"),
    # one number beside years: a year is not an identifier
    ("Northland, Pharmacist 12-3-45678, 2004-2010",
     {"state_country": "Northland", "license_number": "12-3-45678",
      "issue_date": "2004", "expiration_date": "2010"}, "F1"),
    # the number field holds both
    (_TWO_LICENCES, {"state_country": "Northland; Southland",
                     "license_number": "12-3-45678; 098765"}, "F1"),
    # two long numbers on a code with no number field (a grant and its total)
    ("Example Outcomes Study, R01 CA123456, Example Agency, total costs 250000",
     {"grant_number": "R01 CA123456", "title": "Example Outcomes Study",
      "agency": "Example Agency", "total_costs": "250000"}, "M2B"),
])
def test_multi_record_licence_numbers_silent_when_not_several_records(text, fields, code):
    assert _multi_record(text, fields, code=code, lines=()) == []


def test_multi_record_constants_are_pinned():
    assert (MULTI_RECORD_MIN_NEW, MULTI_RECORD_NEW_SHARE,
            PROSE_MIN_LOWERCASE_WORDS) == (2, 0.4, 4)
    # the shape name is a message literal the precision ledger counts by
    assert CLAUSE_SPAN_OUTSIDE == "span_outside_record"

# ==========================================================================
# lint_year_not_in_source: a plausible year the entry's text never states.

def _not_in_source(*entries, stage5d=None):
    return lint_year_not_in_source({"entries": list(entries)}, stage5d)


@pytest.mark.parametrize("code, fields, text, flagged", [
    # EBYSBC HFAJCC 392's shape: an mm/dd/yy start read as another year.
    ("M2A", {"start_date": "1997-04-01", "end_date": "2024-03-31"},
     "Example Agency (PI) 04/01/19 \u2013 03/31/24 Example aims", "start_date=1997"),
    # EBYSBC VVRTUC 43's: the year of the entry before it in the batch.
    ("D1", {"start_date": "1981-03", "end_date": "current"},
     "Example Professor (current) March 2012 -", "start_date=1981"),
    # EBYSBC YYVHNN 480's: "3-24-11-26" is Mar 2024 to Nov 2026; no 2011.
    # The start year is the target. No year is read out of a dash-joined
    # run of numbers, so the right end year, written "26", is listed too.
    ("M2B", {"start_date": "2011-03-24", "end_date": "2026"},
     "Co-I Example contract 10% 3-24-11-26 $1.000", "start_date=2011, end_date=2026"),
])
def test_year_not_in_source_fires_on_a_year_the_text_never_states(code, fields, text, flagged):
    findings = _not_in_source(_fields_entry(code, fields, text=text, idx=43))
    assert len(findings) == 1
    assert findings[0]["lint"] == "year_not_in_source"
    assert findings[0]["severity"] == "WARN"
    assert findings[0]["message"].startswith(f"entry 43 ({code}): {flagged} -- ")
    assert findings[0]["evidence"] == [text[:FIELD_EVIDENCE_VALUE_CHARS]]


@pytest.mark.parametrize("fields, text", [
    ({"start_date": "2005"}, "Example course, 2005"),                 # four digits
    ({"start_date": "1997-04"}, "Example review 04/081997"),          # fused on the left
    ({"end_date": "2024"}, "Example 20232024Total"),                  # fused table cells
    ({"start_date": "1987"}, "Example board l987"),                   # scanned l for 1
    ({"end_date": "2034-05-31"}, "Example grant 6/1/29\u20135/31/34"),  # any century
    ({"start_date": "2006-03-14"}, "Example lecture 3/14/06"),
    ({"start_date": "2008"}, "Example award 0415/08"),
    ({"start_date": "2012-06"}, "Example talk 6//12"),
    ({"start_date": "2004"}, "Example talk, June '04"),
    ({"start_date": "1997", "end_date": "1997"}, "Example award FY97 $1000"),
    ({"date": "2009-05-21"}, "Example interview 5.21.09"),
    ({"start_date": "1964", "end_date": "1966"}, "Example mentee 64-66"),
    ({"start_date": "2011", "end_date": "2012"}, "Example committee 2011-2"),
    ({"start_date": "1985", "end_date": "1989"}, "Example committee 1985-89"),
    ({"start_date": "1993", "end_date": "1994"}, "Example committee 1993-994"),
    ({"start_date": "1998", "end_date": "2002"}, "Example committee 1998-02"),
    ({"start_date": "1986", "end_date": "1988"}, "1986,88 Example reviewer"),
    ({"start_date": "2006"}, "EXM 1234 Example seminar (Fall Sem., 06)"),
    ({"title": "1973"}, "Example title"),                             # not a date key
])
def test_year_not_in_source_silent_when_the_text_states_the_year(fields, text):
    assert _not_in_source(_fields_entry("C", fields, text=text)) == []


@pytest.mark.parametrize("fields, text", [
    # Batch YUYVIG (#1585): XNWSZN's talks and grant periods, m-d-yy with dashes.
    ({"date": "2000-03-30"}, "Example talk, Example City, 3-30-00."),
    ({"date": "1999-05-04"}, "Example talk, 5-4-99"),
    ({"start_date": "1983-03-01", "end_date": "1986-02-28"},
     "Example grant 3-1-83 to 2-28- 86, $1,000"),
    # SIJYJZ, ECXGAT: the later two-digit tails of a list.
    ({"end_date": "2016"}, "Example reviewer 2014,15,16"),
    ({"start_date": "1978"}, "Example award 1975, 76, 78"),
    ({"start_date": "2004"}, "Example committee 98-00,02,04"),
    ({"start_date": "2016"}, "Example course 2005-06, 16- Example Course"),
    # TYGUXX: a month abbreviation and a two-digit year.
    ({"start_date": "1998", "end_date": "1999"}, "Example fellow Oct. 98 - Oct. 99"),
    # SIJYJZ: a two-digit year opening an open range.
    ({"start_date": "2016"}, "Example member 16- present"),
    # VYJMXR 106 (#1342): a list item that leaves its century out, which
    # stage 4's span reader completes and writes to additional_dates.
    ({"start_date": "2001", "end_date": "2006", "additional_dates": ["2009"]},
     "Example committee 2001-06, -09"),
])
def test_year_not_in_source_reads_dashed_dates_list_tails_and_month_years(fields, text):
    assert _not_in_source(_fields_entry("C", fields, text=text)) == []


@pytest.mark.parametrize("fields, text", [
    # A day before a four-digit year is not a year: 2005 is not stated.
    ({"start_date": "2005"}, "Example talk, June 05, 2010"),
    ({"start_date": "2005"}, "Example talk, June 05 2010"),
    # A day whose year the entry lost: "13" is not 2013.
    ({"start_date": "2013-05-13"}, "Example lecture: Example Hall, May 13,"),
    # A dash-joined run of numbers states no m-d-yy year.
    ({"start_date": "2011"}, "Co-I Example contract 3-24-11-26"),
    # A day a word follows, and a number before a dash that opens a title.
    ({"start_date": "2013"}, "Board meeting May 13 at Example Hall"),
    ({"start_date": "2020"}, "Volume 20 - Example Title"),
    ({"start_date": "2012"}, "Chapter 12- Example Title"),
    # A dashed two digits after a span written in full is no elided year.
    ({"end_date": "2009"}, "Example committee 2001-2006, -09"),
    ({"end_date": "2009"}, "Example committee 2001, -09"),
])
def test_year_not_in_source_new_shapes_do_not_vouch_for_a_day_or_a_number_run(fields, text):
    assert len(_not_in_source(_fields_entry("C", fields, text=text))) == 1


@pytest.mark.parametrize("fields, text", [
    # Batch NECRGC (#1585): two runs type a range's dash as a
    # non-breaking hyphen (U+2011); the other source hyphens read the same.
    ({"start_date": "1971", "end_date": "1974"}, "Example board 1971\u201174"),
    ({"start_date": "1983", "end_date": "1988"}, "Example board 1983\u201088"),
    ({"start_date": "1966", "end_date": "1969"}, "Example board 1966\u201269"),
    ({"start_date": "2004", "end_date": "2006"}, "Example board 2004\u201106 and 2009"),
    # Grant periods written "m-yy to m-yy" (#1585, batch NECRGC).
    ({"start_date": "1991-06", "end_date": "1994-05"}, "Example grant 6-91 to 5-94"),
    ({"start_date": "2017-04", "end_date": "2022-08"}, "Example grant 4-17 - 8-22"),
    ({"start_date": "2019-11", "end_date": "2024-02"}, "Example grant 11-19 through 2-24"),
    ({"start_date": "2012-05", "end_date": "2014-09"}, "Example grant 05-12 thru 9-14"),
    ({"start_date": "2012-05", "end_date": "2014-09"}, "Example grant 5-12 thru 09-14"),
    ({"start_date": "2001-10", "end_date": "2003-03"}, "Example grant 10-01 until 3-03"),
    ({"start_date": "2017-04", "end_date": "2022-08"}, "Example grant 4-17 \u2013 8-22"),
    ({"start_date": "2017-04", "end_date": "2022-08"}, "Example grant 4-17 \u2011 8-22"),
    ({"start_date": "2017-04", "end_date": "2022-08"}, "Example grant 4-17 TO 8-22"),
])
def test_year_not_in_source_reads_source_hyphens_and_month_year_ranges(fields, text):
    assert _not_in_source(_fields_entry("C", fields, text=text)) == []


@pytest.mark.parametrize("fields, text", [
    # A day range states no year at all.
    ({"start_date": "2009-03-08"}, "Example course, March 8\u201112, Example Hall"),
    # A dash-joined run, unspaced: no m-yy range.
    ({"end_date": "2022"}, "Example grant 4-17-8-22"),
    # Neither 0 nor 13 is a month.
    ({"end_date": "2022"}, "Example grant 4-17 to 0-22"),
    ({"start_date": "2017", "end_date": "2022"}, "Example grant 0-17 to 8-22"),
    ({"start_date": "2017", "end_date": "2022"}, "Example grant 13-17 to 8-22"),
    # The spaced dash needs space on both sides.
    ({"end_date": "2022"}, "Example grant 4-17- 8-22"),
    # Part of a longer number, on either side.
    ({"end_date": "2022"}, "Example grant 24-17 to 8-22"),
    ({"end_date": "2022"}, "Example grant 4-17 to 8-225"),
    ({"end_date": "2022"}, "Example grant 4-17 to 8-22/4"),
    ({"end_date": "2022"}, "Example grant 4-17 to 8-22-5"),
    # The day of an m-d-yy or a dotted or slashed date is no month.
    ({"end_date": "2022"}, "Example grant 5-3-17 to 8-22"),
    ({"end_date": "2022"}, "Example grant 5/3-17 to 8-22"),
    ({"end_date": "2022"}, "Example grant 5.3-17 to 8-22"),
])
def test_year_not_in_source_month_year_ranges_need_months_and_a_spaced_join(fields, text):
    assert len(_not_in_source(_fields_entry("C", fields, text=text))) == 1


def test_year_not_in_source_skips_personal_data_and_publications():
    """Code A is personal data. A citation's year renders through 5d and
    PubMed; on the farm each publication hit was a split citation or a
    corrected typo, never a wrong year."""
    for code in ("A", "S1", "S8"):
        assert _not_in_source(_fields_entry(code, {"year": "2007"}, text="Example")) == []


def test_year_not_in_source_leaves_the_floor_and_ceiling_to_implausible_year():
    """One defect, one lint: a year below the owner's floor or above the
    ceiling is implausible_year's, so it is not reported twice."""
    below = _fields_entry("R", {"date": "1902-11"}, text="Example talk 11/02")
    above = _fields_entry("R", {"date": "2201"}, text="Example talk")
    assert _not_in_source(below, above) == []
    assert len(_implausible(below, above)) == 2


def test_year_not_in_source_skips_a_year_a_formatter_replaced():
    entry = _fields_entry("K1", {"start_date": "2016"}, text="Example course 2017-2019", idx=8)
    entry["element_idx_end"] = 8
    stage5d = {"entries": [{"element_idx_start": 8, "element_idx_end": 8,
                            "extracted_fields": {"formatted_text": "2017-2019 Example course"}}]}
    assert len(_not_in_source(entry)) == 1
    assert _not_in_source(entry, stage5d=stage5d) == []


def test_year_not_in_source_takes_the_group_year_as_stated():
    """#1435: stage 4 dates a year-group twin from the year its group opens
    with, which the twin's own line does not repeat."""
    twin = _fields_entry("R", {"date": "2019"}, text="Example seminar, Example City")
    assert len(_not_in_source(twin)) == 1
    assert _not_in_source({**twin, GROUP_YEAR_KEY: "2019"}) == []
    assert len(_not_in_source({**twin, GROUP_YEAR_KEY: "2018"})) == 1


def test_year_not_in_source_leaves_the_value_alone():
    entry = _fields_entry("D1", {"start_date": "1981-03"}, text="March 2012 -")
    before = json.dumps(entry, sort_keys=True)
    _not_in_source(entry)
    assert json.dumps(entry, sort_keys=True) == before


# ==========================================================================
# grant_boundary (#1226, EBYSBC E5) -- a grant list cut one line or row off.
# Invented grants; no corpus text.

_GRANT_HEADING = ["Research Support", "Past"]


def _grant(idx, text, heading=_GRANT_HEADING, code="M2B", **fields):
    return {"element_idx_start": idx, "taxonomy_code": code, "hierarchy": list(heading),
            "text": text, "extracted_fields": fields}


def _boundary(*entries):
    return lint_grant_boundary({"entries": list(entries)})


def _flagged(findings):
    return [int(f["message"].split()[1]) for f in findings]


_WHOLE_GRANT = dict(agency="Example Fund", grant_number="R01 XX000001",
                    title="Study of example things", start_date="2001", end_date="2004")


def test_grant_boundary_is_silent_on_whole_records():
    assert _boundary(
        _grant(10, "Agency: Example Fund\tGrant Title: Study one\tPI: A. Person", **_WHOLE_GRANT),
        _grant(12, "Agency: Other Fund\tGrant Title: Study two\tPI: A. Person", **_WHOLE_GRANT),
        _grant(14, "Agency: Third Fund\tGrant Title: Study three\tPI: A. Person", **_WHOLE_GRANT),
    ) == []


def test_grant_boundary_flags_a_record_split_between_two_neighbours():
    findings = _boundary(
        _grant(20, "Agency: Example Fund\tI.D.# Fellowship", agency="Example Fund",
               grant_number="Fellowship"),
        _grant(22, "Title: Study of example things\tP.I.: A. Person\t2001-2004",
               title="Study of example things", pi_name="A. Person", start_date="2001"))
    assert [(f["lint"], f["severity"]) for f in findings] == [("grant_boundary", "WARN")]
    assert findings[0]["message"].startswith("entry 20 (M2B):")
    assert "entry 22" in findings[0]["message"]


def test_grant_boundary_reads_the_split_in_either_order():
    findings = _boundary(
        _grant(30, "Study of example things", title="Study of example things"),
        _grant(31, "Example Fund (R01 XX000001)", agency="Example Fund",
               grant_number="R01 XX000001"))
    assert _flagged(findings) == [30]


def test_grant_boundary_reads_a_number_alone_as_the_source_half():
    findings = _boundary(_grant(32, "R01 XX000001", grant_number="R01 XX000001"),
                         _grant(33, "Study of example things", title="Study of example things"))
    assert _flagged(findings) == [32]


def test_grant_boundary_reads_an_empty_title_as_no_title():
    findings = _boundary(_grant(34, "Example Fund", agency="Example Fund", title=""),
                         _grant(35, "Study of example things", title="Study of example things"))
    assert _flagged(findings) == [34]


def test_grant_boundary_does_not_pair_a_number_with_a_record_naming_its_sponsor():
    """A titled entry that names its own sponsor is a whole record, not the
    title half of the number-only entry before it."""
    assert _boundary(_grant(36, "R01 XX000001", grant_number="R01 XX000001"),
                     _grant(37, "Example Fund\tStudy of example things", agency="Example Fund",
                            title="Study of example things")) == []


def test_grant_boundary_does_not_pair_a_sponsor_line_that_carries_its_title():
    assert _boundary(_grant(38, "Example Fund\tStudy one", agency="Example Fund",
                            title="Study one"),
                     _grant(39, "Study two", title="Study two")) == []


def test_grant_boundary_pairs_a_title_half_that_carries_its_number():
    """The title half is judged by its missing sponsor alone: a title with the
    grant number but no agency still completes the sponsor line before it."""
    findings = _boundary(_grant(40, "Example Fund", agency="Example Fund"),
                         _grant(41, "Study of example things (R01 XX000001)",
                                title="Study of example things", grant_number="R01 XX000001"))
    assert _flagged(findings) == [40]


def test_grant_boundary_reads_an_end_date_alone_as_a_period():
    """A sponsor line with only an end date carries a period, so it is a
    whole record's head, not a source half."""
    assert _boundary(_grant(42, "Example Fund, ending 2004", agency="Example Fund",
                            end_date="2004"),
                     _grant(43, "Study of example things", title="Study of example things")) == []


def test_grant_boundary_does_not_pair_a_sponsor_line_that_carries_its_period():
    """A one-line record with a sponsor and dates but no title (a fellowship)
    next to a titled one with no sponsor is two whole records."""
    assert _boundary(
        _grant(40, "Example Training Program (1978-84)", title="Example Training Program",
               start_date="1978", end_date="1984"),
        _grant(41, "Graduate Fellow, Example Foundation (1976-78)", agency="Example Foundation",
               start_date="1976", end_date="1978")) == []


@pytest.mark.parametrize("opening", ["PI: A. Person", "P.I.: A. Person", "PI Name: A. Person",
                                     "Personnel: A. Person", "Percent Effort: 5%",
                                     "% Effort: 5%", "Effort: 5%"])
def test_grant_boundary_flags_an_entry_opening_with_a_personnel_line(opening):
    findings = _boundary(_grant(50, f"{opening}\t2001-2004\tExample Fund\tStudy",
                                **_WHOLE_GRANT))
    assert _flagged(findings) == [50]
    assert "closes a record" in findings[0]["message"]


def test_grant_boundary_reads_a_personnel_line_only_at_the_start():
    assert _boundary(_grant(55, "Example Fund\tStudy\tPI: A. Person\t2001-2004",
                            **_WHOLE_GRANT)) == []


def _labelled(idx, opening="Agency", **fields):
    fields = fields or _WHOLE_GRANT
    order = {"Agency": "Agency: Example Fund\tGrant Title: Study\tAmount: $10",
             "Grant Title": "Grant Title: Study\tAmount: $10\tAgency: Next Fund",
             "Industry grant": "Industry grant: Example Co\tGrant Title: Study"}
    return _grant(idx, order[opening], **fields)


def test_grant_boundary_flags_an_entry_opening_with_a_label_its_siblings_carry_inside():
    findings = _boundary(_labelled(60), _labelled(62), _labelled(64, "Grant Title"),
                         _labelled(66, "Grant Title"))
    assert _flagged(findings) == [64, 66]
    assert "'agency:'" in findings[0]["message"] and "'grant title:'" in findings[0]["message"]


def test_grant_boundary_spares_a_record_opening_with_a_label_of_its_own():
    """A different kind of record (an industry grant) opens with a label the
    list's records never carry inside: its own record head, not a drift."""
    assert _boundary(_labelled(70), _labelled(72), _labelled(74, "Industry grant")) == []


def test_grant_boundary_needs_the_first_label_to_be_the_lists_shape():
    """One entry opening with the first label is not a record shape."""
    assert _boundary(_labelled(80), _labelled(82, "Grant Title"), _labelled(84, "Grant Title"),
                     _labelled(86, "Grant Title")) == []


def test_grant_boundary_reads_a_label_shape_only_from_a_labelled_first_entry():
    """Unlabelled records give no opening label to drift from: as measured
    on the farm, only a labelled list is judged by its labels."""
    plain = "Example Fund\tStudy of things\tRole: Lead"
    assert _boundary(_grant(94, plain, **_WHOLE_GRANT), _grant(95, plain, **_WHOLE_GRANT),
                     _grant(96, plain, **_WHOLE_GRANT),
                     _grant(97, "Role: Lead\tExample Fund\tStudy", **_WHOLE_GRANT)) == []


def test_grant_boundary_reads_a_label_shape_held_by_a_third_of_the_list():
    """Two of six entries open with the first label: a drifted list keeps
    under half its entries on it, so a third is the bar."""
    findings = _boundary(_labelled(200), _labelled(202),
                         *(_labelled(idx, "Grant Title") for idx in (204, 206, 208, 210)))
    assert _flagged(findings) == [204, 206, 208, 210]


def test_grant_boundary_needs_a_third_of_the_list_on_the_first_label():
    """Two of seven is under a third: no record shape."""
    assert _boundary(_labelled(220), _labelled(222),
                     *(_labelled(idx, "Grant Title") for idx in range(224, 234, 2))) == []


def test_grant_boundary_needs_three_entries_for_a_label_shape():
    assert _boundary(_labelled(90), _labelled(92, "Grant Title")) == []


def test_grant_boundary_flags_a_stray_description_after_the_first_entry():
    words = " ".join(["word"] * GRANT_ORPHAN_MIN_WORDS)
    findings = _boundary(_grant(100, "Example Fund\tStudy\t2001-2004", **_WHOLE_GRANT),
                         _grant(102, words, pi_role="PI"),
                         _grant(104, "Other Fund\tStudy\t2005-2008", **_WHOLE_GRANT))
    assert _flagged(findings) == [102]
    assert "tail" in findings[0]["message"]


def test_grant_boundary_reads_twelve_words_as_a_description():
    """The word-count arm alone, with no detail field: twelve words are a
    stray description, eleven a sub-heading."""
    def run(count):
        return _boundary(_grant(240, "Example Fund\tStudy", **_WHOLE_GRANT),
                         _grant(242, " ".join(["word"] * count)),
                         _grant(244, "Other Fund\tStudy", **_WHOLE_GRANT))
    assert _flagged(run(12)) == [242]
    assert run(11) == []


def test_grant_boundary_needs_two_detail_fields_for_a_stray_tail():
    assert _boundary(_grant(250, "Example Fund\tStudy", **_WHOLE_GRANT),
                     _grant(252, "2002", start_date="2002"),
                     _grant(254, "Other Fund\tStudy", **_WHOLE_GRANT)) == []


def test_grant_boundary_flags_a_stray_tail_of_detail_fields():
    findings = _boundary(_grant(110, "Example Fund\tStudy", **_WHOLE_GRANT),
                         _grant(112, "A. Person\t2001-2004", pi_name="A. Person",
                                start_date="2001"),
                         _grant(114, "Other Fund\tStudy", **_WHOLE_GRANT))
    assert _flagged(findings) == [112]


def test_grant_boundary_spares_a_short_subheading_and_the_first_entry():
    """A year or sub-heading line inside a list, or a list that opens with
    one, is not another record's tail."""
    words = " ".join(["word"] * GRANT_ORPHAN_MIN_WORDS)
    assert _boundary(_grant(120, words, pi_role="PI"),
                     _grant(122, "Example Fund\tStudy", **_WHOLE_GRANT),
                     _grant(124, "2002"),
                     _grant(126, "Funded Training Grants", status="Funded"),
                     _grant(128, "Other Fund\tStudy", **_WHOLE_GRANT)) == []


def test_grant_boundary_flags_a_lone_title_closing_a_list():
    findings = _boundary(_grant(130, "Example Fund\tStudy", **_WHOLE_GRANT),
                         _grant(132, "Other Fund\tStudy", **_WHOLE_GRANT),
                         _grant(134, "A study title alone", title="A study title alone"))
    assert _flagged(findings) == [134]
    assert "only a title" in findings[0]["message"]


def test_grant_boundary_spares_a_closing_title_when_no_sibling_holds_more():
    """A list whose every entry extracted only a title is a list of titles,
    not one record that lost its title."""
    assert _boundary(*(_grant(idx, f"Study {idx}", title=f"Study {idx}")
                       for idx in (135, 136, 137))) == []


def test_grant_boundary_needs_three_entries_for_a_closing_title():
    assert _boundary(_grant(138, "Example Fund\tStudy", **_WHOLE_GRANT),
                     _grant(139, "A study title alone", title="A study title alone")) == []


def test_grant_boundary_spares_a_lone_title_inside_a_list():
    assert _boundary(_grant(140, "Example Fund\tStudy", **_WHOLE_GRANT),
                     _grant(142, "Proposals at an example school",
                            title="Proposals at an example school"),
                     _grant(144, "Other Fund\tStudy", **_WHOLE_GRANT)) == []


def test_grant_boundary_judges_each_list_on_its_own():
    """A heading change or a non-grant entry closes a list: halves on either
    side of it are not paired."""
    source = dict(agency="Example Fund", grant_number="R01 XX000001")
    title = dict(title="Study of example things")
    assert _boundary(_grant(150, "Example Fund R01", **source),
                     _grant(152, "Study of example things", ["Research Support", "Current"],
                            code="M2A", **title)) == []
    assert _boundary(_grant(160, "Example Fund R01", **source),
                     {"element_idx_start": 161, "taxonomy_code": "S1", "text": "A paper",
                      "extracted_fields": {}},
                     _grant(162, "Study of example things", **title)) == []


def test_grant_boundary_reports_an_entry_once_with_every_shape():
    findings = _boundary(_labelled(170), _labelled(172),
                         _grant(174, "PI Name: A. Person\tAmount: $10", pi_name="A. Person",
                                total_funding="$10"))
    assert _flagged(findings) == [174]
    assert "closes a record" in findings[0]["message"] and "tail" in findings[0]["message"]


def test_grant_boundary_ignores_non_grant_codes():
    assert _boundary(_grant(180, "PI: A. Person\tStudy", code="D1")) == []


# Line-order drift (X6 RVTAQT-01): unlabelled records whose sponsor line comes
# first and title second; from a titleless record on, each entry opens with
# the title of the record before it and then the next record's sponsor line.

def _ordered(idx, number, title, drifted=False, **extra):
    """An unlabelled grant: '<number> (PI)  dates' then its title, or, when
    drifted, the title first and the number line after it."""
    lines = [title, f"{number} (A. Person)  2001-2004"] if drifted else [
        f"{number} (A. Person)  2001-2004", title]
    fields = dict(grant_number=number, title=title, start_date="2001", end_date="2004")
    fields.update(extra)
    return _grant(idx, "\t".join(lines), **fields)


def _titleless(idx, number):
    return _grant(idx, f"{number} (A. Person)  2001-2004", grant_number=number,
                  start_date="2001", end_date="2004")


def _drifted_list():
    return [_ordered(300, "XX 01-001", "Study of the first example things"),
            _ordered(303, "XX 01-002", "Study of the second example things"),
            _titleless(306, "XX 01-003"),
            _ordered(307, "XX 01-004", "Study of the third example things", drifted=True),
            _ordered(310, "XX 01-005", "Study of the fourth example things", drifted=True)]


def test_grant_boundary_flags_a_title_run_after_a_titleless_record():
    findings = _boundary(*_drifted_list())
    assert _flagged(findings) == [306, 307, 310]
    assert "holds no title, and entry 307 opens with one" in findings[0]["message"]
    assert "the title of the record before it" in findings[1]["message"]
    assert "like the one before it" in findings[2]["message"]


def test_grant_boundary_spares_a_title_first_record_with_no_titleless_one_before():
    """A record written title-first beside sponsor-first ones (RVTAQT's first
    grant) is a record of its own: no titleless entry precedes it."""
    grants = _drifted_list()
    grants[2] = _ordered(306, "XX 01-003", "Study of the fifth example things")
    assert _boundary(*grants) == []


def test_grant_boundary_needs_the_sponsor_first_order_on_a_third_of_the_list():
    """One sponsor-first record of six is under the bar: no order to drift from."""
    grants = [_ordered(400, "XX 01-001", "Study of the first example things"),
              _titleless(402, "XX 01-002"),
              *(_ordered(idx, f"XX 01-{idx}", f"Study number {idx} of example things",
                         drifted=True) for idx in (404, 406, 408, 410))]
    assert _boundary(*grants) == []


def test_grant_boundary_needs_three_entries_for_a_line_order():
    assert _boundary(_titleless(420, "XX 01-001"),
                     _ordered(421, "XX 01-002", "Study of the third example things",
                              drifted=True)) == []


def test_grant_boundary_does_not_read_a_title_shorter_than_eight_characters():
    """A short title ('Pilot') sits inside too many lines to place one: the
    run never starts."""
    def run(title):
        grants = _drifted_list()
        grants[3] = _ordered(307, "XX 01-004", title, drifted=True)
        return _flagged(_boundary(*grants))
    assert GRANT_TITLE_MIN_CHARS == 8
    assert run("Pilot XY") == []
    assert run("Pilot XYZ") == [306, 307, 310]


def test_grant_boundary_does_not_read_a_sponsor_shorter_than_three_characters():
    def run(number):
        grants = _drifted_list()
        grants[3] = _ordered(307, number, "Study of the third example things", drifted=True)
        return _flagged(_boundary(*grants))
    assert GRANT_SOURCE_MIN_CHARS == 3
    assert run("VA") == []
    assert run("R01") == [306, 307, 310]


def test_grant_boundary_reads_a_title_first_line_only_from_its_start():
    """A first line holding the title after other words opens with those
    words, not with the title."""
    grants = _drifted_list()
    grants[3] = _grant(307, "Year two of Study of the third example things\tXX 01-004 (A. P.)",
                       grant_number="XX 01-004", title="Study of the third example things")
    assert _flagged(_boundary(*grants)) == []


def test_grant_boundary_reads_a_titleless_first_entry():
    grants = [_titleless(500, "XX 01-001"),
              _ordered(501, "XX 01-002", "Study of the first example things", drifted=True),
              _ordered(504, "XX 01-003", "Study of the second example things"),
              _ordered(507, "XX 01-004", "Study of the third example things")]
    assert _flagged(_boundary(*grants)) == [500, 501]


def test_grant_boundary_needs_the_line_order_on_a_third_of_the_list():
    """Two sponsor-first records of nine is under a third; of six, a third."""
    grants = [_ordered(600, "XX 01-001", "Study of the first example things"),
              _ordered(603, "XX 01-002", "Study of the second example things"),
              _titleless(606, "XX 01-003"),
              *(_ordered(idx, f"XX 01-{idx}", f"Study number {idx} of example things",
                         drifted=True) for idx in (607, 610, 613, 616, 619, 622))]
    assert _boundary(*grants) == []
    assert _flagged(_boundary(*grants[:-3])) == [606, 607, 610, 613]


def test_grant_boundary_reads_a_title_by_its_opening_characters():
    """Stage 4 trims or re-punctuates a long title's tail: the opening
    characters place it."""
    grants = _drifted_list()
    grants[3] = _grant(307, "Study of the third example things, phase two\tXX 01-004 (A. P.)",
                       grant_number="XX 01-004", title="Study of the third example things: II")
    assert _flagged(_boundary(*grants)) == [306, 307, 310]


@pytest.mark.parametrize("separator", ["\n", " | "])
def test_grant_boundary_reads_lines_split_by_newline_or_cell(separator):
    grants = [_grant(g["element_idx_start"], g["text"].replace("\t", separator),
                     **g["extracted_fields"]) for g in _drifted_list()]
    assert _flagged(_boundary(*grants)) == [306, 307, 310]


def test_grant_boundary_spares_a_title_line_that_names_its_own_sponsor():
    """An entry whose first line holds its title and its sponsor is a whole
    one-line record, even after a titleless one."""
    grants = _drifted_list()
    grants[3] = _grant(307, "Study of the third example things, XX 01-004\tXX 01-004 (A. P.)",
                       grant_number="XX 01-004", title="Study of the third example things")
    assert 307 not in _flagged(_boundary(*grants))


def test_grant_boundary_needs_a_sponsor_on_the_titleless_record():
    """A sub-heading or year line before a title-first entry names no
    sponsor: not the record that lost the title."""
    grants = _drifted_list()
    grants[2] = _grant(306, "Completed")
    assert _boundary(*grants) == []


def test_grant_boundary_reads_a_title_first_line_only_when_a_sponsor_line_follows():
    """A titled entry with no sponsor after its title is a stray title, not
    the drift: the titleless record before it is left to the split-pair test."""
    grants = _drifted_list()
    grants[3] = _grant(307, "Study of the third example things\t2001-2004",
                       title="Study of the third example things", start_date="2001")
    assert 307 not in _flagged(_boundary(*grants))


def test_grant_boundary_reads_the_first_line_after_its_label():
    """A labelled first line ('Title: ...') is read past its label."""
    grants = _drifted_list()
    grants[3] = _grant(307, "Title: Study of the third example things\tXX 01-004 (A. Person)",
                       grant_number="XX 01-004", title="Study of the third example things")
    assert 307 in _flagged(_boundary(*grants))


# ==========================================================================
# record_boundary (X6 class E5) -- a non-grant list cut one line off: an
# entry opens with a labelled line its siblings carry mid-record. Invented
# mentees; no corpus text.

_MENTEE_HEADING = ["Teaching", "Postdoctoral Fellows"]


def _mentee(idx, text, code="N3B", heading=_MENTEE_HEADING):
    return {"element_idx_start": idx, "taxonomy_code": code, "hierarchy": list(heading),
            "text": text, "extracted_fields": {}}


def _whole_mentee(idx):
    return _mentee(idx, f"2001 - 2003 Fellow {idx}, PhD\tCurrent position: Professor {idx}")


def _tail(idx):
    """The previous mentee's current position, then this mentee and its own."""
    return _mentee(idx, f"Current position: Professor {idx} 2004 - 2006 Fellow {idx}, PhD"
                        f"\tCurrent position: Lecturer {idx}")


def _record(*entries):
    return lint_record_boundary({"entries": list(entries)})


def test_record_boundary_flags_an_entry_opening_with_its_siblings_inner_label():
    findings = _record(_whole_mentee(10), _whole_mentee(12), _tail(14), _whole_mentee(16))
    assert [(f["lint"], f["severity"]) for f in findings] == [("record_boundary", "WARN")]
    assert findings[0]["message"].startswith("entry 14 (N3B): record boundary off")
    assert "'current position:'" in findings[0]["message"]
    assert "3 of its list's records" in findings[0]["message"]


def test_record_boundary_is_silent_on_whole_records():
    assert _record(*(_whole_mentee(idx) for idx in (10, 12, 14, 16))) == []


def test_record_boundary_spares_the_first_entry():
    assert _record(_tail(9), _whole_mentee(10), _whole_mentee(12), _whole_mentee(14)) == []


def test_record_boundary_needs_two_carriers():
    assert _record(_whole_mentee(10), _mentee(11, "2001 - 2003 Fellow, PhD"), _tail(12)) == []


def test_record_boundary_needs_a_third_of_the_list_to_carry_the_label():
    plain = [_mentee(idx, f"2001 - 2003 Fellow {idx}, PhD") for idx in range(20, 27)]
    assert _record(_whole_mentee(10), _whole_mentee(12), *plain, _tail(40)) == []
    assert len(_record(_whole_mentee(10), _whole_mentee(12), *plain[:3], _tail(40))) == 1


def test_record_boundary_needs_twice_as_many_carriers_as_openers():
    """A list whose records open with the label as often as they carry it is
    written that way. An opener that carries the label again inside is not
    a carrier: three openers against two carriers."""
    assert _record(_whole_mentee(10), _whole_mentee(12), _tail(14), _tail(16), _tail(18)) == []
    assert len(_record(_whole_mentee(10), _whole_mentee(12), _whole_mentee(13),
                       _whole_mentee(15), _tail(14), _tail(16))) == 2


def test_record_boundary_counts_openers_other_than_the_entry_judged():
    """At exactly twice as many carriers as openers it fires, and the entry
    being judged is not one of its own openers: two carriers against each
    tail's one other opener. Counting the tail itself would make it 2 to 2."""
    findings = _record(_whole_mentee(10), _whole_mentee(12), _tail(14), _tail(16))
    assert [f["message"].split(":")[0] for f in findings] == ["entry 14 (N3B)", "entry 16 (N3B)"]
    assert all("2 of its list's records" in f["message"] for f in findings)


def test_record_boundary_judges_each_heading_on_its_own():
    other = ["Teaching", "Clinical Fellows"]
    assert _record(_whole_mentee(10), _whole_mentee(12),
                   _mentee(14, _tail(14)["text"], heading=other),
                   _mentee(16, _whole_mentee(16)["text"], heading=other)) == []


def test_record_boundary_closes_a_list_at_an_entry_with_no_code():
    assert _record(_whole_mentee(10), _whole_mentee(12),
                   {"element_idx_start": 13, "taxonomy_code": None, "text": "",
                    "hierarchy": list(_MENTEE_HEADING)},
                   _tail(14)) == []


def test_record_boundary_leaves_grant_lists_to_grant_boundary():
    def grant(idx, text):
        return _mentee(idx, text, code="M2B")
    assert _record(grant(10, "Agency: Fund\tTitle: Study"), grant(12, "Agency: Fund\tTitle: Study"),
                   grant(14, "Title: Study\tAgency: Fund")) == []


# ==========================================================================
# record_cut_in_two (#1226) -- one record cut into two neighbouring entries, read
# off the fields stage 4 filled. Invented trainees, grants and positions; no
# corpus text.

_SPLIT_HEADING = ["Training", "Example Trainees"]
_TRAINEE = dict(mentee_name="Trainee Example", level="Postdoctoral fellow", site="Example Lab",
                start_date="2001", end_date="2003", current_position="Example Professor")
_TRAINEE_TEXT = "Trainee Example, Postdoctoral fellow, Example Lab, 2001-2003, Example Professor"
#: `percent_effort` is stage 4's own bookkeeping on M2 codes, no usual field.
_GRANT = dict(agency="Example Fund", grant_number="EX-0001", title="Study of example things",
              pi_role="PI", start_date="2001", end_date="2004", percent_effort="10%")
_GRANT_TEXT = "Example Fund EX-0001, Study of example things, PI, 2001-2004"
#: A record's closing sentence: 30 words, its long words lowercase.
_CLOSING_SENTENCE = (
    "the project followed a small group of example volunteers for several years and "
    "reported how their measures changed, which in turn later shaped the design of two "
    "further example studies.")


def _split_entry(idx, text, code="N3B", heading=_SPLIT_HEADING, **fields):
    return {"element_idx_start": idx, "taxonomy_code": code, "hierarchy": list(heading),
            "text": text, "extracted_fields": fields}


def _whole_trainee(idx, code="N3B", **fields):
    return _split_entry(idx, _TRAINEE_TEXT, code, **{**_TRAINEE, **fields})


def _whole_grant(idx, code="M2B"):
    return _split_entry(idx, _GRANT_TEXT, code, **_GRANT)


def _trainee_halves(first, code="N3B"):
    """Case 1's pair: the trainee's name, then the rest of its record."""
    head = {key: value for key, value in _TRAINEE.items() if key != "mentee_name"}
    return (_split_entry(first, "Trainee Example", code, mentee_name="Trainee Example"),
            _split_entry(first + 1, "Postdoctoral fellow, Example Lab, 2001-2003", code, **head))


def _split(*entries):
    return lint_record_cut_in_two({"entries": list(entries)})


def test_record_cut_in_two_flags_a_name_cut_off_its_trainee_record():
    """Case 1: an N3B list of six, an entry holding only the name and the
    next the other five of the six fields its siblings fill. The siblings'
    `stage4_records` is bookkeeping, not a seventh field."""
    name, rest = _trainee_halves(14)
    records = {STAGE4_RECORDS_KEY: [{"mentee_name": "Trainee Example"}]}
    findings = _split(_whole_trainee(10, **records), _whole_trainee(12, **records), name, rest,
                      _whole_trainee(16, **records), _whole_trainee(18, **records))
    assert [(f["lint"], f["severity"]) for f in findings] == [("record_cut_in_two",
                                                                RECORD_CUT_SEVERITY)]
    assert RECORD_CUT_SEVERITY == "WARN"
    assert findings[0]["message"] == (
        "entry 14 (N3B): one record split over two entries -- it holds mentee_name, entry 15 "
        "holds current_position, end_date, level, site, start_date; together they fill 6 of "
        "the 6 fields this list's records carry, and each renders as a partial record (#1226)")
    assert findings[0]["evidence"] == [name["text"], rest["text"]]


def test_record_cut_in_two_pools_the_grant_codes_and_counts_a_dated_head_half():
    """Case 2: the head half (M2B) holds the number and the period, the next
    entry (M2A) the sponsor, title, role and notes. On a tie the first is the
    fragment; notes, a prose field, is no usual field."""
    findings = _split(_whole_grant(10), _whole_grant(12),
                      _split_entry(14, "EX-0014, 2001-2004", "M2B", grant_number="EX-0014",
                                   start_date="2001", end_date="2004"),
                      _split_entry(15, "Example Fund, Study of example things, PI", "M2A",
                                   agency="Example Fund", title="Study of example things",
                                   pi_role="PI", notes="A note on the study"),
                      _whole_grant(16), _whole_grant(18))
    assert _flagged(findings) == [14]
    assert findings[0]["message"].startswith(
        "entry 14 (M2B): one record split over two entries -- it holds end_date, grant_number, "
        "start_date, entry 15 holds agency, pi_role, title; together they fill 6 of the 6")


def test_record_cut_in_two_flags_a_tail_that_shares_one_field_with_its_head():
    """Case 3: a whole grant but its role, then an entry with the title again
    and the role: the second is the fragment."""
    head = {key: value for key, value in _GRANT.items() if key != "pi_role"}
    findings = _split(_whole_grant(10), _whole_grant(12),
                      _split_entry(20, "Example Fund EX-0020, Study of example things, 2001-2004",
                                   "M2B", **head),
                      _split_entry(22, "Study of example things, PI", "M2B",
                                   title="Study of example things", pi_role="PI"),
                      _whole_grant(24), _whole_grant(26))
    assert _flagged(findings) == [22]
    assert ("it holds pi_role, title, entry 20 holds agency, end_date, grant_number, "
            "start_date; together they fill 6 of the 6" in findings[0]["message"])


def test_record_cut_in_two_flags_a_closing_sentence_filed_as_a_record():
    """Case 4: five whole grants, and between two of them an entry filling
    only a title whose text is a lowercase sentence ending in a period."""
    assert len(_CLOSING_SENTENCE.split()) == 30
    findings = _split(_whole_grant(10), _whole_grant(12), _whole_grant(14),
                      _split_entry(15, _CLOSING_SENTENCE, "M2B", title=_CLOSING_SENTENCE),
                      _whole_grant(16), _whole_grant(18))
    assert [(f["lint"], f["severity"]) for f in findings] == [("record_cut_in_two", "WARN")]
    assert findings[0]["message"] == (
        "entry 15 (M2B): a sentence split off the record before it (entry 14) -- it fills 1 "
        "of the 6 fields this list's records carry and renders as a record of its own (#1226)")
    assert findings[0]["evidence"] == [_CLOSING_SENTENCE[:FIELD_EVIDENCE_VALUE_CHARS],
                                       _GRANT_TEXT]


def test_record_cut_in_two_flags_a_sentence_opening_with_this_and_no_final_period():
    """Case 5: a title-plus-notes entry opening with "This", after a whole
    record; notes is prose, so it fills one field."""
    text = "This study will examine how example measures change over time in a large cohort"
    findings = _split(_whole_grant(10), _whole_grant(12), _whole_grant(14),
                      _split_entry(15, text, "M2B", title=text, notes="Example notes"),
                      _whole_grant(16))
    assert _flagged(findings) == [15]
    assert "a sentence split off the record before it (entry 14)" in findings[0]["message"]


_POSITION = dict(title="Example Title", department="Example Department",
                 institution="Example University", location="Example City",
                 start_date="2001", end_date="2003")
_POSITION_TEXT = "2001 - 2003 Example Title, Example Department, Example University, Example City"


def _position(idx, text=_POSITION_TEXT, **fields):
    return _split_entry(idx, text, "D1", ["Appointments"], **(fields or _POSITION))


def test_record_cut_in_two_spares_a_second_entry_opening_as_the_lists_records_do():
    """Case 6: a D1 list whose entries all open with a year; of two sparse
    neighbours, the second opens with a year too, so it starts its own
    record. Opening any other way, the pair is reported."""
    period = _position(14, "2004 - 2006", start_date="2004", end_date="2006")
    rest = dict(title="Example Title", department="Example Department",
                institution="Example University", location="Example City")
    dated = _position(15, "2004 Example Title, Example Department, Example University", **rest)
    undated = _position(15, "Example Title, Example Department, Example University", **rest)
    wholes = [_position(idx) for idx in (10, 11, 12, 13)]
    assert _split(*wholes, period, dated) == []
    assert _flagged(_split(*wholes, period, undated)) == [14]
    # Two of the four records opening with a year is under two thirds.
    mixed = [*wholes[:2], *(_position(idx, _POSITION_TEXT[12:]) for idx in (12, 13))]
    assert _flagged(_split(*mixed, period, dated)) == [14]


def test_record_cut_in_two_spares_an_entry_ending_in_a_colon():
    """Case 7: an entry ending in ":" that fills one field is a lead line,
    not a record's half, whatever the record after it lacks."""
    rest = {key: value for key, value in _TRAINEE.items() if key != "site"}
    wholes = [_whole_trainee(idx) for idx in (10, 11, 12, 13)]
    after = _split_entry(15, "Trainee Example, Postdoctoral fellow, 2001-2003", **rest)
    assert _split(*wholes, _split_entry(14, "Example Lab trainees:", site="Example Lab"),
                  after) == []
    assert _flagged(_split(*wholes, _split_entry(14, "Example Lab trainees", site="Example Lab"),
                           after)) == [14]


@pytest.mark.parametrize("usual, expected", [(4, []), (5, [14])])
def test_record_cut_in_two_needs_five_usual_fields(usual, expected):
    """Case 8: case 1's pair, or a closing sentence, in a list whose records
    carry four fields is not judged; with five it is."""
    keys = list(_TRAINEE)[:usual]
    record = {key: _TRAINEE[key] for key in keys}
    wholes = [_split_entry(idx, _TRAINEE_TEXT, **record) for idx in (10, 11, 12, 13)]
    name = _split_entry(14, "Trainee Example", mentee_name="Trainee Example")
    rest = _split_entry(15, "Postdoctoral fellow, 2001-2003",
                        **{key: record[key] for key in keys[1:]})
    assert _flagged(_split(*wholes, name, rest)) == expected
    sentence = _split_entry(14, _CLOSING_SENTENCE)
    assert _flagged(_split(*wholes, sentence, _split_entry(15, _TRAINEE_TEXT, **record))) == expected


def _complement_pair(head, tail):
    """Two neighbours filling `head` and `tail` of the six trainee fields,
    after four whole trainee records."""
    wholes = [_whole_trainee(idx) for idx in (10, 11, 12, 13)]
    return _split(*wholes, _split_entry(14, "Trainee Example A",
                                        **{key: _TRAINEE[key] for key in head}),
                  _split_entry(15, "Trainee Example B", **{key: _TRAINEE[key] for key in tail}))


_NAME, _LEVEL, _SITE, _START, _END, _NOW = _TRAINEE


@pytest.mark.parametrize("head, tail, flagged", [
    # Halves: the smaller fills 2 of the 6, the two share none, fill all 6.
    ((_NAME, _LEVEL), (_SITE, _START, _END, _NOW), [14]),
    # Two records sharing two fields: a whole record's tail (#1226 not covered).
    ((_NAME, _LEVEL, _SITE), (_LEVEL, _SITE, _START, _END, _NOW), []),
    # Two small records that together leave two fields unfilled.
    ((_NAME,), (_LEVEL, _SITE, _START), []),
    # A stub whose one field its neighbour also fills adds nothing of its own.
    ((_NAME,), (_NAME, _LEVEL, _SITE, _START, _END), []),
])
def test_record_cut_in_two_reads_halves_by_their_usual_fields(head, tail, flagged):
    assert _flagged(_complement_pair(head, tail)) == flagged


def test_record_cut_in_two_needs_the_smaller_half_to_fill_at_most_half():
    """Of five usual fields, two records of three sharing one fill all five
    but neither is the smaller part of one record."""
    record = {key: _TRAINEE[key] for key in (_NAME, _LEVEL, _SITE, _START, _END)}
    wholes = [_split_entry(idx, _TRAINEE_TEXT, **record) for idx in (10, 11, 12, 13)]
    first = _split_entry(14, "Trainee A", **{key: record[key] for key in (_NAME, _LEVEL, _SITE)})
    second = _split_entry(15, "Trainee B", **{key: record[key] for key in (_SITE, _START, _END)})
    assert _split(*wholes, first, second) == []
    first = _split_entry(14, "Trainee A", **{key: record[key] for key in (_NAME, _LEVEL)})
    assert _flagged(_split(*wholes, first, second)) == [14]


def test_record_cut_in_two_reads_a_patent_as_no_grant():
    """M2D groups as M2, apart from the grant codes: a patent beside a grant
    half is no other half."""
    number = _split_entry(14, "EX-0014, 2001-2004", "M2B", grant_number="EX-0014",
                          start_date="2001", end_date="2004")
    rest = dict(agency="Example Fund", title="Study of example things", pi_role="PI")
    wholes = [_whole_grant(idx) for idx in (10, 11, 12, 13)]
    assert _split(*wholes, number, _split_entry(15, "Example Fund", "M2D", **rest)) == []
    assert _flagged(_split(*wholes, number, _split_entry(15, "Example Fund", "M2A",
                                                          **rest))) == [14]


def test_record_cut_in_two_needs_a_closing_sentence_to_fill_one_field_after_a_record():
    """A sentence filling two fields is a record's own text, and one after a
    sparse entry has no record to close. A sentence filling none counts."""
    wholes = [_whole_grant(idx) for idx in (10, 11, 12, 13)]
    two = _split_entry(15, _CLOSING_SENTENCE, "M2B", title="Example title", agency="Example Fund")
    assert _split(*wholes, two, _whole_grant(16)) == []
    trainees = [_whole_trainee(idx) for idx in (10, 11, 12, 13)]
    sparse = _split_entry(14, "Trainee Example", mentee_name="Trainee Example", level="Fellow")
    sentence = _split_entry(15, _CLOSING_SENTENCE)
    assert _split(*trainees, sparse, sentence, _whole_trainee(16)) == []
    assert _flagged(_split(*trainees, _whole_trainee(14), sentence, _whole_trainee(16))) == [15]


def test_record_cut_in_two_reads_a_title_without_a_final_period_as_a_title():
    """Case 9: a title-only grant of 14 words with no final period is a
    title, not a sentence; the same words ending in a period are one."""
    text = ("Title: Example measures of example outcomes in a long running study of "
            "example volunteers")
    assert len(text.split()) == 14
    wholes = (_whole_grant(10), _whole_grant(12), _whole_grant(14))
    assert _split(*wholes, _split_entry(15, text, "M2B", title=text), _whole_grant(16)) == []
    sentence = text + "."
    assert _flagged(_split(*wholes, _split_entry(15, sentence, "M2B", title=sentence),
                           _whole_grant(16))) == [15]


def test_record_cut_in_two_reads_a_question_mark_as_a_sentence_end():
    question = _CLOSING_SENTENCE[:-1] + "?"
    assert _flagged(_split(*(_whole_grant(idx) for idx in (10, 11, 12, 13)),
                           _split_entry(15, question, "M2B", title=question),
                           _whole_grant(16))) == [15]


@pytest.mark.parametrize("code, flagged", [("N3B", [14]), ("K1", []), ("S1", []), ("A", [])])
def test_record_cut_in_two_skips_teaching_publication_and_personal_data_codes(code, flagged):
    """Case 10: the pair of case 1 coded K1 (teaching, rewritten by stage 5c),
    S1 (a publication, rewritten by stage 5d) or A (Personal Data, one value
    per entry). N3B is the control: the same pair is flagged."""
    assert _flagged(_split(*(_whole_trainee(idx, code) for idx in (10, 12)),
                           *_trainee_halves(14, code),
                           *(_whole_trainee(idx, code) for idx in (16, 18)))) == flagged


def test_record_cut_in_two_reads_an_empty_or_null_field_as_unfilled():
    """Stage 4 often writes every key of the schema, the missing ones empty."""
    blanks = {key: "" for key in _TRAINEE if key != "mentee_name"}
    name = _split_entry(14, "Trainee Example", mentee_name="Trainee Example",
                        **{**blanks, "site": None})
    rest = _split_entry(15, "Postdoctoral fellow, Example Lab, 2001-2003",
                        **{**_TRAINEE, "mentee_name": None})
    assert _flagged(_split(_whole_trainee(10), _whole_trainee(12), name, rest,
                           _whole_trainee(16), _whole_trainee(18))) == [14]


def test_record_cut_in_two_pools_the_n3_codes():
    """N3A and N3B are one family: a cut trainee coded N3A among N3B siblings."""
    assert _flagged(_split(_whole_trainee(10), _whole_trainee(12), *_trainee_halves(14, "N3A"),
                           _whole_trainee(16), _whole_trainee(18))) == [14]


def test_record_cut_in_two_flags_halves_that_leave_one_usual_field_unfilled():
    """Together the halves may miss one of the list's usual fields."""
    name, rest = _trainee_halves(14)
    rest["extracted_fields"].pop("current_position")
    assert _flagged(_split(_whole_trainee(10), _whole_trainee(12), name, rest,
                           _whole_trainee(16), _whole_trainee(18))) == [14]


def test_record_cut_in_two_needs_four_entries_in_a_family():
    """Case 10: in a family of three, a closing sentence between two whole
    records is not judged; with one more whole record it is. (A title-only
    entry closing a grant list is `grant_boundary`'s, so it sits inside.)"""
    sentence = _split_entry(13, _CLOSING_SENTENCE, "M2B", title=_CLOSING_SENTENCE)
    assert _split(_whole_grant(12), sentence, _whole_grant(14)) == []
    assert _flagged(_split(_whole_grant(10), _whole_grant(12), sentence,
                           _whole_grant(14))) == [13]
    assert _split(_whole_trainee(12), *_trainee_halves(14)) == []


def test_record_cut_in_two_leaves_a_grant_boundary_split_pair_to_grant_boundary():
    """Case 10: a sponsor-and-number half beside a title half is
    `grant_boundary`'s split pair, which names the first entry of the pair;
    record_cut_in_two leaves it there. A fragment whose partner it names is kept:
    the first entry of the pair is then the larger half."""
    source = _split_entry(14, "Example Fund EX-0014", "M2B", agency="Example Fund",
                          grant_number="EX-0014")
    title = _split_entry(15, "Study of example things, PI, 2001-2004", "M2B",
                         title="Study of example things", pi_role="PI", start_date="2001",
                         end_date="2004")
    wholes = (_whole_grant(10), _whole_grant(12))
    entries = [*wholes, source, title, _whole_grant(16), _whole_grant(18)]
    assert _flagged(lint_grant_boundary({"entries": entries})) == [14]
    assert _split(*entries) == []
    reversed_pair = [*wholes, {**title, "element_idx_start": 14},
                     {**source, "element_idx_start": 15}, _whole_grant(16), _whole_grant(18)]
    assert _flagged(lint_grant_boundary({"entries": reversed_pair})) == [14]
    assert _flagged(_split(*reversed_pair)) == [15]


def test_record_cut_in_two_leaves_an_inner_label_head_to_record_boundary():
    labelled = {key: value for key, value in _TRAINEE.items() if key != "current_position"}
    wholes = [_split_entry(idx, f"Trainee {idx}, PhD\tCurrent position: Example Professor",
                           **_TRAINEE) for idx in (10, 11, 12, 13)]
    rest = _split_entry(15, "Trainee Example, Postdoctoral fellow, Example Lab, 2001-2003",
                        **labelled)

    def cut(text):
        return _split_entry(14, text, current_position="Example Professor")

    head = cut("Current position: Example Professor")
    assert _flagged(lint_record_boundary({"entries": [*wholes, head, rest]})) == [14]
    assert _split(*wholes, head, rest) == []
    assert _flagged(_split(*wholes, cut("Example Professor"), rest)) == [14]


def test_record_cut_in_two_reports_a_fragment_once_naming_the_neighbour_before_it():
    """A name between two entries that each lack it halves a record with
    either: one finding, naming the entry before it."""
    rest = {key: value for key, value in _TRAINEE.items() if key != "mentee_name"}
    findings = _split(_whole_trainee(10), _whole_trainee(12),
                      _split_entry(14, "Postdoctoral fellow, Example Lab, 2001-2003", **rest),
                      _split_entry(15, "Trainee Example", mentee_name="Trainee Example"),
                      _split_entry(16, "Postdoctoral fellow, Example Lab, 2004-2006", **rest))
    assert _flagged(findings) == [15]
    assert "entry 14 holds" in findings[0]["message"]


def test_record_cut_in_two_pairs_only_entries_next_to_each_other():
    """An entry of another code between the halves keeps them apart, and a
    heading change closes the list."""
    name, rest = _trainee_halves(14)
    wholes = [_whole_trainee(idx) for idx in (10, 11, 12, 13)]
    between = _split_entry(15, "Example Lab", "D1", site="Example Lab")
    assert _split(*wholes, name, between, {**rest, "element_idx_start": 16}) == []
    moved = {**rest, "hierarchy": ["Training", "Other Trainees"]}
    assert _split(*wholes, name, moved) == []
    assert _flagged(_split(*wholes, name, rest)) == [14]


@pytest.mark.parametrize("text, opening", [
    ("2004 - 2006 Example Title", OPENING_DATE),
    ("(2004) Example Title", OPENING_DATE),
    ("9/2004 Example Title", OPENING_DATE),
    ("Sept. 2004 Example Title", OPENING_DATE),
    ("May 3, 2004 Example Title", OPENING_DATE),
    ("3. Example Title", OPENING_NUMBERED),
    ("(3) Example Title", OPENING_NUMBERED),
    ("Mentor: Example Person", "label:mentor"),
    ("J. Example, PhD", OPENING_OTHER),
    ("Mayoral Example Title 2004", OPENING_OTHER),
    ("Example Title, 2004", OPENING_OTHER),
])
def test_record_cut_in_two_reads_how_an_entry_opens(text, opening):
    assert _record_opening(_list_entry({"text": text})) == opening


_TWELVE_LOWERCASE = "the work went on for years with small groups of example volunteers."


@pytest.mark.parametrize("text, sentence", [
    (_TWELVE_LOWERCASE, True),
    (_TWELVE_LOWERCASE[:-1] + '."', True),
    (_TWELVE_LOWERCASE[:-1] + ".)", True),
    (_TWELVE_LOWERCASE[:-1] + ".\u201d", True),
    (" ".join(_TWELVE_LOWERCASE.split()[1:]), False),
    (_TWELVE_LOWERCASE[:-1], False),
    (_TWELVE_LOWERCASE[:-1] + ":", False),
    ("These " + _TWELVE_LOWERCASE[4:-1], True),
    ("To " + _TWELVE_LOWERCASE[4:-1], True),
    ("This: " + _TWELVE_LOWERCASE[4:-1], False),
    ("These " + _TWELVE_LOWERCASE[4:-1] + ":", False),
    ("a an the of in on at by up so is it.", False),
    ("The Work Went On For Years With Small Groups Of Example Volunteers.", False),
    ("The Work Went On For Years With small groups of example volunteers.", False),
    ("The Work Went On For Years with small groups of example volunteers.", True),
])
def test_record_cut_in_two_reads_a_sentence(text, sentence):
    """Twelve words; "This", "These" or "To" first, or a final mark after
    closing quotes and brackets with 60% of the 4+-letter words lowercase
    (5 of 8 in the last case, 4 of 8 in the one before it)."""
    assert len(_TWELVE_LOWERCASE.split()) == 12
    assert _reads_as_sentence(text) is sentence


# ==========================================================================
# grant_bucket (#1343, EBYSBC E7) -- a grant filed in a subsection its own
# record contradicts.

_BUCKET_TEXT = "Example Research Foundation Study of Example Longevity Measures Program"


def _bucket(heading, rendered_under, year=2026, code="M2B", **fields):
    entry = _grant(200, _BUCKET_TEXT, heading, code=code, **fields)
    return lint_grant_bucket({"entries": [entry]}, _blocks_under(rendered_under, _BUCKET_TEXT),
                             current_year=year)


@pytest.mark.parametrize("heading", [["Grants Applied"], ["Grant Applications"],
                                     ["Research", "Proposals Submitted"], ["Not Funded"],
                                     ["Submitted But Not Funded Research Grants"],
                                     ["Non-Funded Proposals"], ["Non Funded Proposals"],
                                     ["Grant Applications", "Federal"]])
@pytest.mark.parametrize("rendered_under", ["M2A", "M2B"])
def test_grant_bucket_flags_an_application_rendered_as_an_award(heading, rendered_under):
    findings = _bucket(heading, rendered_under)
    assert [(f["lint"], f["severity"]) for f in findings] == [("grant_bucket", "WARN")]
    assert findings[0]["message"].startswith("entry 200 (M2B):")
    assert heading[-1] in findings[0]["message"]


def test_grant_bucket_spares_an_application_rendered_under_pending():
    assert _bucket(["Grants Applied"], "M2C") == []


@pytest.mark.parametrize("heading", [["Current and Pending Support"], ["Funded Grants"],
                                     ["Research Support"]])
def test_grant_bucket_spares_a_heading_that_also_files_awards_or_is_silent(heading):
    assert _bucket(heading, "M2B") == []


def test_grant_bucket_spares_an_application_also_rendered_under_pending():
    entry = _grant(205, _BUCKET_TEXT, ["Grants Applied"])
    blocks = _blocks_under("M2B", _BUCKET_TEXT) + _blocks_under("M2C", _BUCKET_TEXT)
    assert lint_grant_bucket({"entries": [entry]}, blocks, current_year=2026) == []


def test_grant_bucket_spares_a_grant_it_cannot_locate():
    entry = _grant(210, _BUCKET_TEXT, ["Grants Applied"])
    assert lint_grant_bucket({"entries": [entry]}, [], current_year=2026) == []


@pytest.mark.parametrize("start, end, ended", [
    ("9/1/07", "8/30/1", 2011),     # a one-digit year past the start year's own
    ("7/1/08", "6/30/9", 2009),
    ("2015-01", "12/31/25", 2025),  # stage 6's own reading, still Current
    ("2010", "June 2019", 2019),
])
def test_grant_bucket_flags_a_current_grant_whose_end_date_reads_past(start, end, ended):
    findings = _bucket(["Research Support", "Ongoing"], "M2A", code="M2A",
                       start_date=start, end_date=end)
    assert len(findings) == 1
    assert f"reads as {ended}, before 2026" in findings[0]["message"]


@pytest.mark.parametrize("start, end", [
    ("", "8/30/1"),             # no start year to read a truncated year against
    ("9/1/07", "Present"),
    ("9/1/07", ""),
    ("2020", "6/30/28"),        # ends in the future
    ("9/1/24", "8/30/6"),       # truncated, but 2026 is not before this year
])
def test_grant_bucket_spares_a_current_grant_not_known_to_have_ended(start, end):
    assert _bucket(["Research Support", "Ongoing"], "M2A", code="M2A",
                   start_date=start, end_date=end) == []


def test_grant_bucket_spares_an_ended_grant_rendered_under_past():
    assert _bucket(["Research Support", "Ongoing"], "M2B", code="M2A",
                   start_date="9/1/07", end_date="8/30/1") == []


@pytest.mark.parametrize("rendered_under", [("M2C",), ("M2A", "M2B")])
def test_grant_bucket_judges_an_ended_grant_only_when_current_alone(rendered_under):
    """An ended grant under Pending is bucket_status's question, and one
    also rendered under Past is filed there too."""
    entry = _grant(220, _BUCKET_TEXT, ["Ongoing"], code="M2A",
                   start_date="9/1/07", end_date="8/30/1")
    blocks = [block for code in rendered_under for block in _blocks_under(code, _BUCKET_TEXT)]
    assert lint_grant_bucket({"entries": [entry]}, blocks, current_year=2026) == []


def test_grant_bucket_judges_the_end_date_against_the_year_it_is_given():
    fields = dict(start_date="2015-01", end_date="12/31/25")
    assert len(_bucket(["Ongoing"], "M2A", year=2026, code="M2A", **fields)) == 1
    assert _bucket(["Ongoing"], "M2A", year=2025, code="M2A", **fields) == []


def test_grant_bucket_defaults_to_this_year():
    entry = _grant(230, _BUCKET_TEXT, ["Ongoing"], code="M2A", start_date="1990",
                   end_date="2001")
    findings = lint_grant_bucket({"entries": [entry]}, _blocks_under("M2A", _BUCKET_TEXT))
    assert len(findings) == 1 and "reads as 2001" in findings[0]["message"]


def test_grant_bucket_default_year_is_this_year_not_next():
    """A Current grant ending this year is not yet ended; one that ended last
    year is. Both are read against the real current year."""
    this_year = datetime.now().year
    current = _grant(231, _BUCKET_TEXT, ["Ongoing"], code="M2A", start_date="2010",
                     end_date=str(this_year))
    assert lint_grant_bucket({"entries": [current]}, _blocks_under("M2A", _BUCKET_TEXT)) == []
    ended = _grant(232, _BUCKET_TEXT, ["Ongoing"], code="M2A", start_date="2010",
                   end_date=str(this_year - 1))
    findings = lint_grant_bucket({"entries": [ended]}, _blocks_under("M2A", _BUCKET_TEXT))
    assert len(findings) == 1 and f"reads as {this_year - 1}" in findings[0]["message"]


def test_grant_bucket_without_the_end_date_check_judges_the_heading_only():
    """The quality score's cap reads the application shape alone: an ended
    Current grant is not flagged, an application rendered as an award is."""
    ended = _grant(240, _BUCKET_TEXT, ["Ongoing"], code="M2A", start_date="1990",
                   end_date="2001")
    assert lint_grant_bucket({"entries": [ended]}, _blocks_under("M2A", _BUCKET_TEXT),
                             current_year=2026, check_end_date=False) == []
    applied = _grant(241, _BUCKET_TEXT, ["Grants Applied"])
    findings = lint_grant_bucket({"entries": [applied]}, _blocks_under("M2B", _BUCKET_TEXT),
                                 check_end_date=False)
    assert len(findings) == 1 and "which files applications" in findings[0]["message"]


def test_grant_bucket_ignores_non_grant_codes():
    assert _bucket(["Grants Applied"], "M2B", code="D1") == []


@pytest.mark.parametrize("end, start, expected", [
    ("8/30/1", "9/1/07", 2011), ("4/30/12", "4/1/07", 2012), ("6/30/0", "2010", 2010),
    ("2/28/05", "1999", 2005), ("8/30", "2001", 2030), ("", "2001", None),
    ("8/30/1", "", None), ("8-30-1", "2007", 2011), ("8.30.1", "2007", 2011),
    ("6/30/13", "1995", 2013),  # two digits read modulo 100
])
def test_short_end_year(end, start, expected):
    assert _short_end_year(end, start, 2026) == expected



# role_consistency (#1403, RCBKFG KUUKNJ 243/247) -- the source names the CV
# owner under one role label while pi_role states the other.

_ROLE_OWNER = {"first_name": "Ada", "last_name": "Testowner"}


def _roles(text, pi_role, owner=_ROLE_OWNER, code="M2A", key="pi_role"):
    entry = _grant(243, text, code=code, **{key: pi_role})
    return lint_role_consistency({"cv_owner": owner, "entries": [entry]})


@pytest.mark.parametrize("text, pi_role, source", [
    ("Source: NIH R01\tRole: PIs: Testowner A, Other B, co-Is: Third C\tTitle: T", "co-I", "PI"),
    ("Source: NIH R01\tRole: PI: Other B, co-Is: Third C, Testowner A\tTitle: T", "PI", "co-I"),
    ("R01 HL000000 (Testowner, PI)  25%  4/1/07-3/31/12", "Co-Investigator", "PI"),
    ("Example Foundation 2019-2021, Testowner AB (co-I)", "Principal Investigator", "co-I"),
    ("NIH R01 | 2019-2021 | Principal Investigators: Testowner A", "co-investigator", "PI"),
    ("Role: PIs: Other B, Testowner A, co-Is: Third C", "co-I", "PI"),  # next list's label
    ("PI: Other B; Co-Investigators: Testowner A", "PI", "co-I"),
    ("co-Is: Third C, Testowner A (PI)", "co-I", "PI"),  # the label after the name wins
])
def test_role_consistency_flags_an_owner_role_the_source_contradicts(text, pi_role, source):
    findings = _roles(text, pi_role)
    assert [(f["lint"], f["severity"]) for f in findings] == [("role_consistency", "WARN")]
    assert findings[0]["message"].startswith("entry 243 (M2A):")
    assert f"names the CV owner as {source}," in findings[0]["message"]


@pytest.mark.parametrize("text, pi_role", [
    ("Role: PIs: Testowner A, Other B, co-Is: Third C", "PI"),        # agrees
    ("Role: PI: Other B, co-Is: Third C, Testowner A", "Co-I"),
    ("Role: PIs: Testowner A, co-Is: Third C", None),                 # empty role
    ("Role: PIs: Testowner A, co-Is: Third C", "Mentor"),             # neither role
    ("Role: Co-PIs: Testowner A, Other B", "co-I"),                   # a co-PI
    ("PI: Other B\tco-Is: Third C", "PI"),                           # owner not named
    ("PI: Testowner A\tco-Is: Third C, Testowner A", "PI"),          # both roles
    ("Testowner A, Other B\tco-Is: Third C", "PI"),                  # label in another cell
    ("PI: Other B\tTestowner A", "co-I"),
    ("PI: Other B | Testowner A", "co-I"),
    ("PI: Other B, Co-PIs: Testowner A", "co-I"),                     # nearest label is a co-PI
    ("PI: Other B, Co-PIs: Testowner A", "PI"),
    ("Supplement to a PI award, Testowner A, Other B", "co-I"),       # no list label
    ("PIs: Testownerson A, co-Is: Third C", "co-I"),                  # a longer word
    ("PI: Other B, MD; Co PI: Ada Testowner, MD", "co-I"),            # "Co PI" is a co-PI
    ("PI: Other B, MD; Co PI: Ada Testowner, MD", "PI"),
    ("PI: Other B; Subcontract PIs: Testowner A, Third C", "co-I"),
    ("(PI: Other B, Subcontract PI: Testowner A)\nRole: Co-Investigator",
     "Co-Investigator"),                                              # a subaward's PI
])
def test_role_consistency_spares_agreement_and_what_it_cannot_judge(text, pi_role):
    assert _roles(text, pi_role) == []


def test_role_consistency_reads_role_when_pi_role_is_empty():
    """Stage 6 renders `pi_role or role`; the lint reads the same value."""
    assert len(_roles("PIs: Testowner A", "co-I", key="role")) == 1


@pytest.mark.parametrize("owner", [{}, {"last_name": None}, {"last_name": "Al"}])
def test_role_consistency_needs_an_owner_surname(owner):
    assert _roles("PIs: Al Testowner, co-Is: Third C", "co-I", owner=owner) == []


def test_role_consistency_folds_accents_on_both_sides():
    owner = {"last_name": "Testowner"}
    assert len(_roles("PIs: T\u00e9stowner A, co-Is: Third C", "co-I", owner=owner)) == 1


def test_role_consistency_judges_each_part_of_a_hyphenated_surname():
    owner = {"last_name": "Rivera-Testowner"}
    assert len(_roles("PIs: Rivera A, co-Is: Third C", "co-I", owner=owner)) == 1


def test_role_consistency_ignores_non_grant_codes():
    assert _roles("PIs: Testowner A, co-Is: Third C", "co-I", code="D1") == []


# role_consistency, the #1410 shapes (#1403, EOAHMI recheck: JIJRSN 150-156 and
# 516, QTATUP 529-537). Each shape's key is in the message; severity follows
# ROLE_SHAPE_SEVERITY.

def _shapes(*entries, table_rows=None, owner=_ROLE_OWNER):
    findings = lint_role_consistency({"cv_owner": owner, "entries": list(entries)}, table_rows)
    return [(re.search(r"\((\w+), #1403\)", f["message"]).group(1), f["severity"])
            for f in findings]


def _grant_table(role, pi_name="", title="Example Project"):
    """A rendered grant table's raw rows, as `docx_table_rows` reads them."""
    return [["Award Source:", "NIH"], [PROJECT_TITLE_LABEL, title],
            [PI_NAME_LABEL, pi_name], [YOUR_ROLE_LABEL, role],
            ["Your percent (%) effort:", ""]]


@pytest.mark.parametrize("role", ["PI", "P.I.", "MPI", "Contact PI", "Principal Investigator"])
def test_role_consistency_flags_a_pi_role_over_an_empty_pi_cell(role):
    entry = _grant(516, "Principal Investigator in a trial", title="Example Project")
    findings = lint_role_consistency({"cv_owner": _ROLE_OWNER, "entries": [entry]},
                                     [_grant_table(role)])
    assert [(f["lint"], f["severity"]) for f in findings] == [("role_consistency", "WARN")]
    assert findings[0]["message"].startswith(f"entry 516: 'Your role:' is {role},")
    assert "(pi_cell_empty, #1403)" in findings[0]["message"]


@pytest.mark.parametrize("role, pi_name", [
    ("PI", "Ada Testowner"),            # the cell is filled
    ("Co-PI", ""),                      # a co-PI names no PI
    ("Co-Investigator", ""),
    ("", ""),
])
def test_role_consistency_spares_a_filled_pi_cell_or_another_role(role, pi_name):
    assert _shapes(table_rows=[_grant_table(role, pi_name)]) == []


def test_role_consistency_pi_cell_names_a_table_it_cannot_place():
    """A table whose title no grant entry carries (or an empty title) is
    reported without an entry index rather than matched to a wrong one."""
    entry = _grant(384, "Agency (see above), total $11,500")
    findings = lint_role_consistency({"cv_owner": _ROLE_OWNER, "entries": [entry]},
                                     [_grant_table("PI", title="")])
    assert findings[0]["message"].startswith("a grant table: 'Your role:' is PI,")


def test_role_consistency_reads_no_render_without_a_docx():
    assert _shapes(table_rows=None) == []
    assert _shapes(table_rows=[]) == []


@pytest.mark.parametrize("pi_name, co_investigators", [
    ("Other Person", "Other Person, MD, PI"),               # KDAZOM 380
    ("O. Juniorname", "O. Juniorname, student Co-Lead PI"),  # MQSUIC 153
    ("Other Person", "Third Person; Other Person"),
])
def test_role_consistency_flags_a_pi_also_listed_as_co_i(pi_name, co_investigators):
    entry = _grant(380, "Co-I with Other Person, MD, PI.", pi_name=pi_name,
                   co_investigators=co_investigators, pi_role="Co-I")
    assert _shapes(entry) == [("pi_also_co_i", "INFO")]


@pytest.mark.parametrize("pi_name, co_investigators", [
    ("Other Person", "Other Person"),                       # stage 6 shows one row
    ("Other Person", "Third Person"),                       # not the PI
    ("Other, G.", "Other, G., Testowner, A."),              # an author line, PI first
    ("Ada Testowner", "Ada Testowner, Other Person"),       # the PI is the owner
    ("", "Other Person"),
])
def test_role_consistency_spares_a_pi_the_co_i_row_does_not_repeat(pi_name, co_investigators):
    entry = _grant(380, "Co-I with Other Person.", pi_name=pi_name,
                   co_investigators=co_investigators, pi_role="Co-I")
    assert _shapes(entry) == []


@pytest.mark.parametrize("text, pi_name", [
    ("2003: Foundation: \u201cA title,\u201d with Dr. Wendell Q. Other; $14,000.",
     "Wendell Q. Other"),
    ("1991: Foundation: \u201cA title,\u201d with Drs. Basil Other and Will Third; $9,500.",
     "Basil Other"),
])
def test_role_consistency_flags_a_with_collaborator_as_pi(text, pi_name):
    """JIJRSN 156 also lists the PI among co-investigators; the collaborator
    shape is the one reported."""
    entry = _grant(150, text, pi_name=pi_name, co_investigators=f"{pi_name}, Will Third")
    assert _shapes(entry) == [("pi_from_collaborator", "INFO")]


@pytest.mark.parametrize("text, fields", [
    ("Foundation, co-investigator with Dr. G. Other", {"pi_role": "Co-Investigator"}),
    ("Foundation, with Dr. G. Other; PI: G. Other", {}),              # a label names them
    ("Foundation (Other)  2001-2003  A title", {}),                   # no "with"
    ("Foundation, with Dr. G. Other", {"role": "Collaborator"}),      # a stated role
])
def test_role_consistency_spares_a_pi_the_text_supports(text, fields):
    entry = _grant(150, text, pi_name="G. Other", **fields)
    assert _shapes(entry) == []


@pytest.mark.parametrize("text, co_investigators", [
    ("Testowner AB, Other CD, Third EF.\tA title.\t$31,000 (Sponsor)",
     "Testowner AB, Other CD, Third EF"),                             # QTATUP 529
    ("Testowner AB.\tA title.\t$17,250 (Sponsor)", "Testowner AB"),  # QTATUP 533, sole
])
def test_role_consistency_flags_an_owner_lead_shown_only_as_co_i(text, co_investigators):
    entry = _grant(529, text, co_investigators=co_investigators)
    assert _shapes(entry) == [("owner_lead_as_co_i", "INFO")]


@pytest.mark.parametrize("text, fields", [
    ("Other CD, Testowner AB.\tA title.", {"co_investigators": "Other CD, Testowner AB"}),
    ("Testowner AB, Other CD.\tA title.", {"co_investigators": "Other CD, Testowner AB"}),
    ("Other CD, Testowner AB.\tA title.", {"co_investigators": "Testowner AB, Other CD"}),
    ("Testowner AB, Other CD.\tA title.", {"co_investigators": "Testowner AB",
                                           "pi_name": "Other CD"}),           # a PI
    ("Program Liaison: Drs. Ada Testowner and Other CD",               # NDXXAD 411
     {"co_investigators": "Drs. Ada Testowner and Other CD", "pi_role": "Program Liaison"}),
    ("Testowner AB, Other CD (PI).\tA title.", {"co_investigators": "Testowner AB, Other CD"}),
    ("Testowner AB, Other CD.\tRole: Co-I", {"co_investigators": "Testowner AB, Other CD"}),
])
def test_role_consistency_spares_a_labelled_or_led_by_another_grant(text, fields):
    assert _shapes(_grant(529, text, **fields)) == []


def test_role_consistency_owner_lead_needs_an_owner_surname():
    entry = _grant(533, "Testowner AB.\tA title.", co_investigators="Testowner AB")
    assert _shapes(entry, owner={}) == []


def test_role_consistency_reports_the_contradiction_before_a_new_shape():
    """One finding per grant entry: a source label that contradicts the role
    wins over a shape the same entry also shows."""
    entry = _grant(243, "PIs: Testowner A, with Dr. Other B", pi_role="co-I",
                   pi_name="Other B", co_investigators="Third C, Other B")
    assert _shapes(entry) == [("contradicted", "WARN")]


# role_consistency, the X6 shapes (#1403, X6 batch class E32: IEUPKK 257-342,
# RVTAQT 223/260/273, KJJVVO 168-178, RINASX 396/405).

@pytest.mark.parametrize("fields", [
    {"pi_name": "Other B", "pi_role": "Co-PI", "co_investigators": "Testowner A"},
    {"pi_name": "Other B", "pi_role": "Mentor", "co_investigators": "Testowner A"},
    {"pi_role": "MPI", "co_investigators": "Testowner, Other"},
    {"pi_name": "Other B", "co_investigators": "Testowner (Site PI)"},     # no stated role
])
def test_role_consistency_flags_an_owner_lead_listed_as_co_i(fields):
    assert _shapes(_grant(257, "Role: PI: Other B, Co-PI: Testowner A", **fields)) == [
        ("owner_also_co_i", "WARN")]


@pytest.mark.parametrize("fields", [
    {"pi_name": "Other B", "pi_role": "Co-Investigator", "co_investigators": "Testowner A"},
    {"pi_name": "Other B", "pi_role": "Mentor/Co-Investigator", "co_investigators": "Testowner A"},
    {"pi_name": "Other B", "pi_role": "Co-I and Mentor", "co_investigators": "Testowner A"},
    {"pi_name": "Other B", "pi_role": "Investigator and Core Director",
     "co_investigators": "Testowner A (Investigator and Core Director)"},
    {"pi_name": "Other B", "co_investigators": "Testowner A"},             # no lead label
    {"pi_role": "Program Liaison", "co_investigators": "Testowner A, Other B"},
    {"pi_role": "PI: Other B", "co_investigators": "Testowner A"},         # a label, not a role
    {"pi_name": "Other B", "pi_role": "Co-PI", "co_investigators": "Other B, Testowner A"},
    {"pi_name": "Ada Testowner", "pi_role": "Co-PI", "co_investigators": "Testowner A"},
    {"pi_name": "Other B", "pi_role": "Co-PI", "co_investigators": "Third C"},
])
def test_role_consistency_spares_an_owner_co_i_listing_the_role_allows(fields):
    assert _shapes(_grant(257, "A grant", **fields)) == []


@pytest.mark.parametrize("co_investigators, pi_role, expected", [
    # "/" splits a co_investigators item too: the owner's item keeps only the
    # role before the slash, so a co-I named first leaves no lead role on it,
    # as a stated "Co-I/PI" role is spared.
    ("Testowner A (Co-I/PI)", None, []),
    ("Testowner A (PI/Co-I)", None, [("owner_also_co_i", "WARN")]),
    # two people joined by a slash are two people: the PI among them is seen
    ("Ada Testowner/Other B", "Co-I", [("pi_also_co_i", "INFO")]),
])
def test_role_consistency_splits_a_slash_inside_co_investigators(co_investigators, pi_role,
                                                                 expected):
    entry = _grant(257, "A grant", pi_name="Other B", pi_role=pi_role,
                   co_investigators=co_investigators)
    assert _shapes(entry) == expected


def test_role_consistency_owner_also_co_i_reads_role_when_pi_role_is_empty():
    entry = _grant(257, "A grant", pi_name="Other B", role="Co-PI",
                   co_investigators="Testowner A")
    assert _shapes(entry) == [("owner_also_co_i", "WARN")]


def test_role_consistency_owner_also_co_i_needs_an_owner_surname():
    entry = _grant(257, "A grant", pi_name="Other B", pi_role="Co-PI",
                   co_investigators="Testowner A")
    assert _shapes(entry, owner={}) == []


@pytest.mark.parametrize("title", [
    "Example Program, Director Unit C, Mentor Track 2",
    "Example Center; Co-Investigator",
])
def test_role_consistency_flags_a_role_held_in_the_title(title):
    assert _shapes(_grant(405, "1991-1996 A grant", title=title, pi_name="Other B")) == [
        ("role_in_title", "INFO")]


@pytest.mark.parametrize("title, fields", [
    ("Example Program, Director Unit C", {"pi_role": "Director"}),        # a stated role
    ("Example Center (Pilot project: A study, PI Other)", {}),            # another's PI label
    ("Example Center, Investigator-Initiated Study", {}),
    ("Training Program for Clinical Investigators", {}),
    ("Program Director Training Award", {}),                             # not a list item
])
def test_role_consistency_spares_a_title_without_the_owners_role(title, fields):
    assert _shapes(_grant(405, "A grant", title=title, **fields)) == []


def test_role_consistency_flags_an_owner_pi_cell_beside_an_empty_role():
    entry = _grant(260, "Agency (PI: Testowner)", title="Example Project", pi_name="Testowner")
    assert _shapes(entry, table_rows=[_grant_table("", "Testowner")]) == [
        ("owner_pi_role_empty", "WARN")]


@pytest.mark.parametrize("pi_name, owner", [
    ("Other Person", _ROLE_OWNER),
    ("", _ROLE_OWNER),
    ("Ada Testowner", {}),
])
def test_role_consistency_spares_an_empty_role_beside_another_pi(pi_name, owner):
    assert _shapes(table_rows=[_grant_table("", pi_name)], owner=owner) == []


@pytest.mark.parametrize("role", [
    "Co-Principal Investigator", "Site Principal Investigator for Network Study",
    "Site PI", "Co-I", "Subcontract PI", "Principal Investigator of Subcontract",
    "co-investigator; site PI",
])
def test_role_consistency_flags_an_owner_pi_cell_beside_a_role_that_is_not_the_pi(role):
    assert _shapes(table_rows=[_grant_table(role, "Ada Testowner")]) == [
        ("owner_pi_other_role", "WARN")]


@pytest.mark.parametrize("role, pi_name", [
    ("PI", "Ada Testowner"),
    ("Program Director (PI)", "Ada Testowner"),
    ("PD/PI", "Ada Testowner"),
    ("MPI", "Ada Testowner"),
    ("co-investigator; PI of project 2", "Ada Testowner"),
    ("Co-I; Program Director", "Ada Testowner"),
    ("Co-Investigator; PD", "Ada Testowner"),
    ("Co-I; Principle Investigator", "Ada Testowner"),
    ("Mentor", "Ada Testowner"),                    # not a co-/site-PI or a co-I
    ("Co-PI", "Ada Testowner, Other Person"),       # the cell names the other co-PI too
    ("Co-PI", "Ada Testowner/Other Person"),        # slash-joined co-PIs
    ("Co-PI", "Other Person / Ada Testowner"),
    ("Co-PI", "Other Person"),
    ("Co-PI", "Li J"),                              # no name word long enough to judge
])
def test_role_consistency_spares_an_owner_pi_cell_the_role_allows(role, pi_name):
    assert _shapes(table_rows=[_grant_table(role, pi_name)]) == []


def test_role_consistency_flags_a_pi_cell_cut_from_the_title():
    entry = _grant(396, "2001 Example Fund, \u201cSleep\u201d \u2013 Mouse and Rat Trials, PI",
                   title="Sleep \u2013 Mouse and Rat Trials", pi_role="PI")
    table = _grant_table("PI", "Rat Trials", title="Sleep \u2013 Mouse and Rat Trials")
    assert _shapes(entry, table_rows=[table]) == [("pi_cell_from_title", "INFO")]


@pytest.mark.parametrize("pi_cell, title, pi_name", [
    ("Pat Holder", "Summer Fellowship (Pat Holder)", "Pat Holder"),  # stage 4's own PI
    ("Lee", "The Lee Cohort", ""),                                   # one word
    ("Ada Testowner", "Ada Testowner Lab Award", ""),                # the owner
    ("Other Person", "Example Project", ""),
    ("Ann Rivers", "Johann Rivers Program", ""),                     # not whole words
])
def test_role_consistency_spares_a_pi_cell_that_is_not_a_title_run(pi_cell, title, pi_name):
    entry = _grant(118, "A grant", title=title, pi_name=pi_name, pi_role="Mentor")
    assert _shapes(entry, table_rows=[_grant_table("Mentor", pi_cell, title=title)]) == []


# pi_cell_not_a_person (#1571, YUYVIG SLYBST and DYLJXC): the PI cell holds the
# sponsor or award text before the owner's own "(PI)" or ", Principal
# Investigator" label. Synthetic cells of the issue's shapes, invented names.

@pytest.mark.parametrize("pi_cell", [
    "Society. Research Scholar Award",                     # sponsor + award, sentence break
    "Foundation. Junior Faculty Award",
    "Leukemia and Lymphoma Society. Postdoctoral Fellowship",  # joined capture
    "Aging. Alzheimer's Disease Supplement",               # a sentence break alone
    "Example Pediatric Cancer Initiative",                 # an award word alone
    "Hospital Patient Care Award",
    "Acme Foundation",
    "Northfield University Hospital Award",
    "Ada Other, Acme Foundation",                          # one part of a list
    "Acme Foundation, Ada Other",                          # a word before a comma
    "Principal Investigator",                              # a pipe row's role cell (web210)
])
def test_role_consistency_flags_a_pi_cell_of_sponsor_or_award_text(pi_cell):
    entry = _grant(38, "A grant (PI)", title="Example Project", pi_role="PI")
    assert _shapes(entry, table_rows=[_grant_table("PI", pi_cell)]) == [
        ("pi_cell_not_a_person", "INFO")]


@pytest.mark.parametrize("pi_cell", [
    "Other Person",
    "M. Silva",
    "Dr. Ana Cruz",
    "Mrs. Ann Lee",
    "Prof. Bo Li",
    "Lee & Park",
    "Jean-Luc Moreau-Dubois",                              # hyphens
    "Ludwig van der Berg",                                 # particles
    "Maria de la Cruz",
    "J. R. Okafor",                                        # initials
    "Lee J., Park K.",
    "Ana Cruz, M.D., Ph.D.",
    "Tom Young",                                           # surnames that are common words
    "Ann Price",
    "Lee Grant",                                           # "Grant" is left out on purpose
    "Mary St. John",
])
def test_role_consistency_spares_a_pi_cell_that_names_a_person(pi_cell):
    entry = _grant(38, "A grant (PI)", title="Example Project", pi_role="PI")
    assert _shapes(entry, table_rows=[_grant_table("PI", pi_cell)]) == []


def test_role_consistency_shares_stage_6s_sponsor_word_list(monkeypatch):
    """The shape reads stage 6's own SPONSOR_OR_AWARD_WORDS, so a word added
    there is a word the lint flags (#1571: the two cannot drift)."""
    from unified_pipeline.stage6.sections import research_support
    entry = _grant(38, "A grant (PI)", title="Example Project", pi_role="PI")
    table = [_grant_table("PI", "Ada Zebrafish")]
    assert _shapes(entry, table_rows=table) == []
    monkeypatch.setattr(research_support, "SPONSOR_OR_AWARD_WORDS",
                        research_support.SPONSOR_OR_AWARD_WORDS | {"zebrafish"})
    assert _shapes(entry, table_rows=table) == [("pi_cell_not_a_person", "INFO")]


def test_role_consistency_places_tables_of_one_title_at_their_own_entries():
    """Two grants with one title each name their own entry, not both the
    first (KJJVVO 176 and 177; #1590)."""
    first = _grant(176, "A grant", title="Example Project", pi_role="Co-PI")
    second = _grant(177, "A grant", title="Example Project", pi_role="Co-PI")
    findings = lint_role_consistency({"cv_owner": _ROLE_OWNER, "entries": [first, second]},
                                     [_grant_table("Co-PI", "Ada Testowner")] * 2)
    assert [f["message"].split(":")[0] for f in findings] == ["entry 176", "entry 177"]


def test_role_consistency_places_tables_whose_role_reads_differently_at_their_own_entries():
    """A stated role the table renders in other words ("Co-Principal
    Investigator" as "Co-PI") matches no table by role, so the tables still
    take the unmatched same-title entries in order (#1590)."""
    first = _grant(176, "A grant", title="Example Project", pi_role="Co-Principal Investigator")
    second = _grant(177, "A grant", title="Example Project", pi_role="Co-Principal Investigator")
    findings = lint_role_consistency({"cv_owner": _ROLE_OWNER, "entries": [first, second]},
                                     [_grant_table("Co-PI", "Ada Testowner")] * 2)
    assert [f["message"].split(":")[0] for f in findings] == ["entry 176", "entry 177"]


def test_role_consistency_matches_a_shared_title_table_to_the_entry_with_its_role():
    """Grants sharing a title render in date order, not stage-4 order: a table
    with an empty role is the entry with no role, never the first entry with
    the title, which states one (#1590, YUYVIG SQMWHM 1325)."""
    stated = _grant(10, "A grant", title="Example Project", pi_name="Testowner", pi_role="PI")
    unstated = [_grant(idx, "A grant", title="Example Project", pi_name="Testowner")
                for idx in (11, 12)]
    tables = [_grant_table("", "Testowner"), _grant_table("PI", "Testowner"),
              _grant_table("", "Testowner")]
    findings = lint_role_consistency(
        {"cv_owner": _ROLE_OWNER, "entries": [stated, *unstated]}, tables)
    assert [f["message"].split(":")[0] for f in findings] == ["entry 11", "entry 12"]
    assert len({(f["message"], tuple(f["evidence"])) for f in findings}) == len(findings)


def test_role_consistency_reports_an_entry_once_for_all_its_tables():
    """More tables than entries with their title: the tables left over fall
    back to the first entry, and its repeats are one finding that counts them
    (#1590)."""
    entry = _grant(30, "A grant", title="Example Project", pi_name="Testowner")
    findings = lint_role_consistency({"cv_owner": _ROLE_OWNER, "entries": [entry]},
                                     [_grant_table("", "Testowner")] * 3)
    assert len(findings) == 1
    assert findings[0]["message"].startswith("entry 30: ")
    assert " in 3 grant tables (owner_pi_role_empty, #1403)" in findings[0]["message"]


def test_role_consistency_still_reports_an_empty_pi_cell_beside_an_entry_finding():
    entry = _grant(243, "Role: PIs: Testowner A, co-Is: Third C", title="Example Project",
                   pi_role="co-I")
    assert _shapes(entry, table_rows=[_grant_table("PI", "")]) == [
        ("contradicted", "WARN"), ("pi_cell_empty", "WARN")]


def test_role_consistency_reports_a_grant_once_when_its_table_shows_a_render_shape():
    """An entry finding wins over the X6 render shapes of the same grant's
    table; pi_cell_empty is still reported beside it, as before."""
    entry = _grant(243, "Role: PIs: Testowner A, co-Is: Third C", title="Example Project",
                   pi_name="Ada Testowner", pi_role="co-I")
    assert _shapes(entry, table_rows=[_grant_table("co-I", "Ada Testowner")]) == [
        ("contradicted", "WARN")]


def test_owner_pi_role_empty_tables_names_the_tables_the_shape_reports():
    """#1591's certain fix acts on exactly the tables the lint reports, by
    their index among the document's tables (a non-grant table counts)."""
    entries = [_grant(idx, "A grant", title=title, pi_name="Testowner")
               for idx, title in ((20, "First Project"), (21, "Second Project"))]
    tables = [[["Name:", "Ada Testowner"]],  # not a grant table
              _grant_table("", "Testowner", title="First Project"),
              _grant_table("PI", "Testowner", title="Second Project"),
              _grant_table("", "Other Person", title="Second Project"),
              _grant_table("", "Ada Testowner", title="Second Project"),
              _grant_table("PI", "", title="Second Project")]  # pi_cell_empty: another shape
    stage4 = {"cv_owner": _ROLE_OWNER, "entries": entries}
    reported = owner_pi_role_empty_tables(stage4, tables)
    assert list(reported) == [1, 4]
    shapes = [f["message"] for f in lint_role_consistency(stage4, tables)]
    # Each table carries the message of the finding that reports it.
    assert sorted(reported.values()) == sorted(m for m in shapes if "(owner_pi_role_empty," in m)
    assert len(set(reported.values())) == 2
    assert any("(pi_cell_empty," in m for m in shapes)


def test_owner_pi_role_empty_tables_skips_a_table_whose_entry_has_its_own_finding():
    """The lint reports such a table only through the entry finding, so the
    fix is not suggested there either."""
    entry = _grant(243, "Role: PIs: Testowner A, co-Is: Third C", title="Example Project",
                   pi_name="Ada Testowner", pi_role="co-I")
    stage4 = {"cv_owner": _ROLE_OWNER, "entries": [entry]}
    assert owner_pi_role_empty_tables(stage4, [_grant_table("", "Ada Testowner")]) == {}


def test_owner_pi_role_empty_tables_needs_an_owner():
    entry = _grant(260, "A grant", title="Example Project", pi_name="Testowner")
    assert owner_pi_role_empty_tables({"entries": [entry]}, [_grant_table("", "Testowner")]) == {}


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))


# ==========================================================================
# span_count (#1245, batch RCBKFG) -- separate source years rendered as one
# range over them.

def _span_entry(text, start="2003", end="2013", code="Q2"):
    return _fields_entry(code, {"role": "Reviewer", "organization": "Example Society",
                                "start_date": start, "end_date": end}, text=text)


def _span_row(dates):
    return [_table(_row("Reviewer, Example Society", dates))]


def _span_count(entry, dates):
    return lint_span_count({"entries": [entry]}, _span_row(dates))


def test_span_count_flags_separate_years_rendered_as_their_envelope():
    findings = _span_count(_span_entry("Reviewer, Example Society, 2003, 2007, 2013"),
                           "2003-2013")
    assert [(f["lint"], f["severity"]) for f in findings] == [("span_count", "WARN")]
    assert "lists 3 separate dates" in findings[0]["message"]
    assert "2003-2013" in findings[0]["message"]


def test_span_count_reads_terms_two_digit_ends_and_and():
    """A further-span list (RCBKFG), terms written 'Fall 2003', and 'and' as a list
    separator."""
    assert _span_count(_span_entry("Reviewer, Example Society 1976-79, 1984-1990, 2001-2011",
                                   "1976", "2011"), "1976-2011")
    assert _span_count(_span_entry("Reviewer, Example Society, Fall 2003 and Spring 2013"),
                       "2003-2013")


def test_span_count_spares_the_row_that_shows_the_spans():
    entry = _span_entry("Reviewer, Example Society, 2003, 2007, 2013")
    assert _span_count(entry, "2003, 2007, 2013") == []


def test_span_count_spares_years_that_leave_no_gap():
    assert _span_count(_span_entry("Reviewer, Example Society, 2003-2008, 2009-2013"),
                       "2003-2013") == []


def test_span_count_spares_one_range_written_with_words_or_split_across_cells():
    """'2003 to 2013', 'between 2003 and 2013' and 'Jan 2003 - Dec 2013' are
    one span; two years with no list separator between them are the two ends
    of a range a table cell split."""
    for text in ("Reviewer, Example Society, 2003 to 2013",
                 "Reviewer, Example Society, between 2003 and 2013",
                 "Reviewer, Example Society, Jan 2003 - Dec 2013",
                 "Reviewer 2003\tExample Society 2013"):
        assert _span_count(_span_entry(text), "2003-2013") == [], text


@pytest.mark.parametrize("text", [
    # Batch YUYVIG (#1585): a comma after the month or term word.
    "Reviewer, Example Society, September, 2003 - June, 2013",
    "Reviewer, Example Society, Fall, 2003 to Summer, 2013",
    "Reviewer, October 31, 2003 Example Society, Example\tto June, 2013 Example",
    # A range a table cell wrapped, a comma in the title between its ends.
    "2003\u2013 Reviewer, Example Society\t2013",
    "2003 Reviewer of X, Example Society\tto 2013",
])
def test_span_count_spares_month_comma_and_wrapped_ranges(text):
    assert _span_count(_span_entry(text), "2003-2013") == [], text


@pytest.mark.parametrize("text, start, end", [
    ("Reviewer, Example Society, 2015, 2017", "2015", "2017"),
    ("Reviewer, Example Society, 2011, 2012, 2013, 2015", "2011", "2015"),
    ("Reviewer, Example Society, 2018,2020", "2018", "2020"),
    ("Reviewer, Example Society, 1998-1998, 2000-2000", "1998", "2000"),
    # An open start and a later range are two spans, not one wrapped range.
    ("2003\u2013 Reviewer, Example Society\t2009-2013", "2003", "2013"),
    ("2003-2005 Reviewer, Example Society\t- 2013", "2003", "2013"),
    # Nor is a later year and an earlier one.
    ("2013\u2013 Reviewer, Example Society\t2003, 2007", "2003", "2013"),
    # Nor two items that each open with "year -".
    ("2003 - Reviewer, Example Society; 2013 - Reviewer, Example Board", "2003", "2013"),
    # A semicolon, or a comma straight after the dash, ends the first item.
    ("2003 - Reviewer, Example Society; 2013", "2003", "2013"),
    ("Reviewer 2003 -, 2013", "2003", "2013"),
])
def test_span_count_still_flags_yuyvig_true_lists(text, start, end):
    """The batch's true hits (#1585) keep firing."""
    assert _span_count(_span_entry(text, start, end), f"{start}-{end}"), text


def test_span_count_reads_a_rendered_year_dash_title_line_as_a_list():
    """The wrapped-range join reads the source only: a rendered line of
    "year - title" items shows the separate years, whether or not the later
    year opens a dash of its own (#1585)."""
    entry = _fields_entry("K1", {"course_title": "Example Course", "start_date": "2003",
                                 "end_date": "2013"},
                          text="Example Course, Fall 2003, Fall 2013")
    assert lint_span_count({"entries": [entry]}, [
        ("p", "2003 - Example Course, Example School 2013 - Example Course")]) == []
    assert lint_span_count({"entries": [entry]}, [
        ("p", "2003 - Example Course, Example School 2013 Edition")]) == []


def test_span_count_skips_mentoring_codes():
    """A mentee line's years are the mentee's own degrees (M.S. 2003; Ph.D.
    2013), not the record's span. The same entry under a code the lint
    judges (P) fires, so the skip is what spares it."""
    fields = {"mentee_name": "A. Mentee", "institution": "Example College",
              "start_date": "2003", "end_date": "2013"}
    blocks = [_table(_row("A. Mentee", "Example College", "2003-2013"))]
    text = "A. Mentee, Example College, M.S. 2003; Ph.D. 2013"
    assert lint_span_count({"entries": [_fields_entry("N3B", fields, text=text)]},
                           blocks) == []
    assert lint_span_count({"entries": [_fields_entry("P", fields, text=text)]}, blocks)


def test_span_count_completes_a_two_digit_end_and_reads_an_open_one():
    """'2003-07, 2009-13' spans 2003-2013 (read as 2003 and 2009 it would
    not match the row); '2003, 2010-present' spans 2003-present."""
    assert _span_count(_span_entry("Reviewer, Example Society, 2003-07, 2009-13"),
                       "2003-2013")
    assert _span_count(_span_entry("Reviewer, Example Society, 2003, 2010-present",
                                   end="present"), "2003-Present")


def test_span_count_judges_teaching_rows():
    """Teaching is skipped by `multi_record_coverage` but is where the
    envelope shows most (UYFRTL 33/34/48)."""
    entry = _fields_entry("K1", {"course_title": "Example Course", "start_date": "2003",
                                 "end_date": "2013"},
                          text="Example Course, Fall 2003, Fall 2013")
    findings = lint_span_count({"entries": [entry]},
                               [("p", "2003-2013 - Example Course")])
    assert [f["lint"] for f in findings] == ["span_count"]


def test_span_count_reads_spans_with_the_parser_stage_4_repairs_from():
    """#1245: the written-span parser moved to stage 4, whose
    `derive_listed_spans` writes the spans span_count reports. One
    definition, so a record stage 4 repaired renders its spans and the lint
    is quiet on it."""
    from unified_pipeline.doctor.lints import extraction as doctor_extraction
    from unified_pipeline.stage4 import coercion
    from unified_pipeline.stage6.formatting import with_extra_date_spans

    for name in ("_envelope_of_separate_spans", "_span_source", "_written_spans",
                 "_SPAN_OPEN_END"):
        assert getattr(doctor_extraction, name) is getattr(coercion, name), name
    entry = _span_entry("Reviewer, Example Society, 2003, 2007, 2013")
    assert _span_count(entry, "2003-2013")
    coercion.derive_listed_spans(entry["text"], entry["extracted_fields"], "Q2", {})
    row = with_extra_date_spans("2003-2013", entry["extracted_fields"], "Q2")
    assert row == "2003, 2007, 2013"
    assert _span_count(entry, row) == []


# ---------------------------------------------------------------------------
# orphaned_fragments (#1256) -- a stage-3b fragment whose text no record
# holds: WARN, or INFO when stage 3b left a label or an organisation
# sub-heading out on purpose.

def _orphan_entries(*fragments):
    parent = {"text": "Examiner for a specialty board", "taxonomy_code": "Q2",
              "element_idx_start": 10}
    return {"entries": [parent, *fragments]}


def _orphan(text, start, reasoning="completes the previous entry", code="Q2"):
    return {"text": text, "taxonomy_code": code, "element_idx_start": start,
            "is_fragment": True, "fragment_of": 0, "fragment_reasoning": reasoning}


def test_orphaned_fragments_warns_on_a_fragment_never_merged():
    """MQJAVH 201 as stored before the merge: the session line is in no record."""
    findings = lint_orphaned_fragments(_orphan_entries(_orphan("Springfield, 1985", 11)))
    assert [(f["lint"], f["severity"]) for f in findings] == [("orphaned_fragments", "WARN")]
    assert "entry 11" in findings[0]["message"] and "never merged" in findings[0]["message"]
    assert findings[0]["evidence"] == ["Springfield, 1985"]


def test_orphaned_fragments_is_silent_once_the_parent_holds_the_text():
    stage3b = _orphan_entries(_orphan("Springfield, 1985", 11))
    stage3b["entries"][0]["text"] += " Springfield, 1985"
    assert lint_orphaned_fragments(stage3b) == []


def test_orphaned_fragments_reports_a_label_left_out_on_purpose_at_info():
    findings = lint_orphaned_fragments(_orphan_entries(
        _orphan("Institution Title Dates", 11, reasoning="a header/column label")))
    assert [f["severity"] for f in findings] == ["INFO"]
    assert "header_or_label" in findings[0]["message"]


def test_orphaned_fragments_reports_an_organisation_sub_heading_at_info():
    findings = lint_orphaned_fragments(_orphan_entries(_orphan("Example State University", 11)))
    assert [f["severity"] for f in findings] == ["INFO"]


def test_orphaned_fragments_warns_on_a_skip_that_loses_content():
    """RWBQKF 94: a numbered item kept out of item 2 is still lost."""
    findings = lint_orphaned_fragments(_orphan_entries(_orphan("1. Collaboration with colleagues", 11)))
    assert [f["severity"] for f in findings] == ["WARN"]
    assert "numbered_list_item" in findings[0]["message"]


def test_orphaned_fragments_is_silent_on_a_list_holding_a_non_entry():
    assert lint_orphaned_fragments({"entries": [None, _orphan("tail", 1)]}) == []


# lint_appointment_title_overlong (#1205): duty prose packed into a D1-D3 role.

_OVERLONG_ROLE = "Example Fellow, Example Policy Office"


def _overlong(*entries):
    return lint_appointment_title_overlong({"entries": list(entries)})


def _title_of(length, tail=" to help plan"):
    """A title of exactly `length` characters: a role, then duty prose."""
    head = f"{_OVERLONG_ROLE} - 50% FTE{tail}"
    return head + "x" * (length - len(head))


@pytest.mark.parametrize("code", ["D1", "D2", "D3"])
def test_appointment_title_overlong_fires_over_the_limit(code):
    title = _title_of(APPOINTMENT_TITLE_WARN_CHARS + 1)
    findings = _overlong(_fields_entry(code, {"title": title}, idx=661))
    assert len(findings) == 1
    assert findings[0]["lint"] == "appointment_title_overlong"
    assert findings[0]["severity"] == "WARN"
    assert f"entry 661 ({code}): title is {APPOINTMENT_TITLE_WARN_CHARS + 1} characters" \
        in findings[0]["message"]
    assert f"'{_OVERLONG_ROLE}' in the Title column" in findings[0]["message"]
    assert findings[0]["evidence"] == [title[:FIELD_EVIDENCE_VALUE_CHARS]]


def test_appointment_title_overlong_limit_is_150_and_exclusive():
    assert APPOINTMENT_TITLE_WARN_CHARS == 150
    assert _overlong(_fields_entry("D3", {"title": _title_of(150)})) == []
    assert len(_overlong(_fields_entry("D3", {"title": _title_of(151)}))) == 1


def test_appointment_title_overlong_says_when_stage_6_renders_it_whole():
    title = _title_of(160, tail=" performing evaluations ")
    findings = _overlong(_fields_entry("D3", {"title": title}))
    assert "rendered whole in the Title column" in findings[0]["message"]


def test_appointment_title_overlong_judges_a_role_list_by_its_longest_role():
    roles = "; ".join(f"Example Role {i}, Department of Example Studies" for i in range(5))
    assert len(roles) > APPOINTMENT_TITLE_WARN_CHARS
    assert _overlong(_fields_entry("D1", {"title": roles})) == []
    longer = roles + "; " + "y" * (APPOINTMENT_TITLE_WARN_CHARS + 1)
    assert len(_overlong(_fields_entry("D1", {"title": longer}))) == 1


@pytest.mark.parametrize("entry", [
    _fields_entry("O", {"title": "z" * 400}),                 # not an appointment
    _fields_entry("D1", {"institution": "z" * 400}),          # not the title
    _fields_entry("D1", {}),
    _fields_entry("D1", "not an object"),
])
def test_appointment_title_overlong_silent(entry):
    assert _overlong(entry) == []


# grant_facts (#1588, #1575): grant numbers and dollar amounts, source against
# the rendered grant table. Every name, title and number below is made up.

def _gf_entry(idx, text, title, code="M2B", **fields):
    return {"element_idx_start": idx, "taxonomy_code": code, "text": text,
            "extracted_fields": {"title": title, **fields}}


def _gf_table(title, source="", annual="", total="", duration="", goals=None, requested=""):
    """A rendered grant table's raw rows, as `docx_table_rows` reads them."""
    rows = [[AWARD_SOURCE_LABEL, source], [PROJECT_TITLE_LABEL, title],
            [ANNUAL_COSTS_LABEL, annual], *([[TOTAL_AWARD_LABEL, total]] if total else []),
            *([[TOTAL_REQUESTED_LABEL, requested]] if requested else []),
            [DURATION_LABEL, duration], [PI_NAME_LABEL, ""], [YOUR_ROLE_LABEL, "PI"]]
    return rows + ([["Major project goals:", goals]] if goals else [])


def _gf_fact_table(shown):
    """A table showing ``shown`` where stage 6 puts it: an amount in the
    costs row, a grant number in the Award Source row."""
    if re.search(r"[A-Z]{2}", shown):
        return _gf_table("Glimmer repair", source=f"NIH ({shown})")
    return _gf_table("Glimmer repair", total=shown)


def _gf_shapes(findings):
    return [(f["lint"], f["severity"], re.search(r"\): (\w+):", f["message"]).group(1),
             f["message"].split()[1]) for f in findings]


def test_grant_facts_reports_the_1575_copy_in_both_directions():
    """UVZNIC 592's shape: one grant's table shows another grant's amount, and
    its own amount appears nowhere."""
    own = _gf_entry(10, "Glimmer repair, R01 HL900001, 2017-2023, $318,500/year", "Glimmer repair",
                    grant_number="R01 HL900001", total_funding="$27,000/year")
    other = _gf_entry(20, "Widget trial, Example Foundation, 1997-1999, $27,000/year", "Widget trial",
                      total_funding="$27,000/year")
    tables = [_gf_table("Glimmer repair", "NIH (R01 HL900001)", total="$27,000/year"),
              _gf_table("Widget trial", "Example Foundation", total="$27,000/year")]
    findings = lint_grant_facts({"entries": [own, other]}, tables)
    # Entry 20's own per-year amount renders under "Total award:" (#1672).
    assert _gf_shapes(findings) == [("grant_facts", "INFO", GRANT_FACT_NOT_IN_SOURCE, "10"),
                                    ("grant_facts", "INFO", GRANT_FACT_MISSING, "10"),
                                    ("grant_facts", "INFO", GRANT_FACT_WRONG_SLOT, "20")]
    assert "$27,000" in findings[0]["message"] and "text of entry 20" in findings[0]["message"]
    assert "$318,500" in findings[1]["message"]
    assert findings[0]["evidence"] == ["Glimmer repair"]  # the review copy's anchor


def test_grant_facts_names_no_origin_for_a_value_no_entry_states():
    entry = _gf_entry(10, "Glimmer repair, 2019-2024", "Glimmer repair", total_funding="$42,000")
    [finding] = lint_grant_facts({"entries": [entry]}, [_gf_table("Glimmer repair", total="$42,000")])
    assert GRANT_FACT_NOT_IN_SOURCE in finding["message"] and "text of" not in finding["message"]


@pytest.mark.parametrize("stated, shown", [
    ("$1.5M", "$1,500,000"),                    # a multiplier, within half its last digit
    ("$1.5 million", "$1,520,000"),
    ("$250K", "$250,000"),
    ("$1,500,000", "1.5M"),
    ("USD 12,345", "$12,345"),
    ("$7,000,001.00", "$7,000,001"),            # cents rounded away
    ("$12, 345", "$12,345"),                    # a PDF conversion's spaced thousands
    ("$123.000", "$123,000"),                   # a dot for the thousands
    ("5R01 CA012345-01A1", "R01-CA-12345"),     # NIH: institute and serial
    ("NIH-R01 #NS90002-01", "R01 NS090002"),
    ("HL-90003", "R01 HL090003"),
    ("NIH U0l AI90l23", "U01 AI90123"),         # a PDF text layer's l for 1
    ("W81XWH-99-1-0001", "W81XWH9910001"),      # DoD
    ("DMS-9900001", "DMS 9900001"),             # NSF
    ("NCT09900001", "NCT 09900001"),
])
def test_grant_facts_matches_a_reformatted_value(stated, shown):
    entry = _gf_entry(10, f"Glimmer repair, 2019-2024, {stated}", "Glimmer repair")
    assert lint_grant_facts({"entries": [entry]}, [_gf_fact_table(shown)]) == []


@pytest.mark.parametrize("stated, shown", [
    ("$1.5M", "$1,600,000"),                    # outside half the stated digit
    ("$318,500", "$318,000"),
    ("R01 CA012345", "R01 CA012346"),
    ("R01 CA012345", "R01 HL012345"),
])
def test_grant_facts_tells_a_different_value_apart(stated, shown):
    entry = _gf_entry(10, f"Glimmer repair, 2019-2024, {stated}", "Glimmer repair")
    findings = lint_grant_facts({"entries": [entry]}, [_gf_fact_table(shown)])
    shapes = [shape for _, _, shape, _ in _gf_shapes(findings)]
    assert shapes == [GRANT_FACT_NOT_IN_SOURCE, GRANT_FACT_MISSING]


@pytest.mark.parametrize("text", [
    "Glimmer repair, New York, NY 10001, 2019-2024",   # a ZIP code is no grant number
    "Glimmer repair, PI\t9900002, 2019",               # nor a role before a bare number
    "Glimmer repair, 120 patients enrolled, 2019",      # a number without "$" is no amount
    "Glimmer repair, R01, 2019",                        # an activity code alone
])
def test_grant_facts_reads_no_fact_where_none_is_stated(text):
    entry = _gf_entry(10, text, "Glimmer repair")
    assert lint_grant_facts({"entries": [entry]}, [_gf_table("Glimmer repair")]) == []


def test_grant_facts_counts_a_value_outside_the_grant_tables_as_shown():
    """The Appendix, a note or a sub-point still gets a stated value to the
    reader; another grant's table does not."""
    entry = _gf_entry(10, "Glimmer repair, $55,000", "Glimmer repair")
    other = _gf_entry(20, "Widget trial", "Widget trial")
    tables = [_gf_table("Glimmer repair"), _gf_table("Widget trial", total="$55,000")]
    blocks = [("table", "Glimmer repair"), ("table", "Widget trial $55,000")]
    missing = lint_grant_facts({"entries": [entry, other]}, tables, blocks)
    assert [shape for _, _, shape, idx in _gf_shapes(missing) if idx == "10"] == [GRANT_FACT_MISSING]
    in_appendix = [*blocks, ("p", "T. APPENDIX"), ("p", "• Glimmer repair, $55,000")]
    assert not [f for f in lint_grant_facts({"entries": [entry, other]}, tables, in_appendix)
                if f["message"].startswith("entry 10")]
    subpoints = SubpointText("glimmerrepair,$55,000", ())
    assert not [f for f in lint_grant_facts({"entries": [entry, other]}, tables, blocks, subpoints)
                if f["message"].startswith("entry 10")]


def test_grant_facts_matches_same_titled_renewals_by_their_values():
    """Stage 6 renders a renewal pair newest first: a title-only match pairs
    them in stage-4 order and reads each as carrying the other's amount
    (EBYSBC farm, four such pairs)."""
    first = _gf_entry(10, "Glimmer repair, 1993-1994, $41,000", "Glimmer repair",
                      total_funding="$41,000", start_date="1993", end_date="1994")
    renewal = _gf_entry(20, "Glimmer repair, 1995-1996, $43,500.25", "Glimmer repair",
                        total_funding="$43,500.25", start_date="1995", end_date="1996")
    tables = [_gf_table("Glimmer repair", total="$43,500.25", duration="11/95-10/96"),
              _gf_table("Glimmer repair", total="$41,000", duration="11/93-10/94")]
    assert lint_grant_facts({"entries": [first, renewal]}, tables) == []


def test_grant_facts_reads_a_goals_row_only_as_where_a_value_reaches_the_reader():
    """A goals row can carry another entry's prose (#958), so its amounts are
    not judged against the entry; a stated amount in it still counts as shown."""
    entry = _gf_entry(10, "Glimmer repair, $55,000", "Glimmer repair")
    table = _gf_table("Glimmer repair", goals="Pilot funds of $55,000 and a $9,000 supplement")
    assert lint_grant_facts({"entries": [entry]}, [table]) == []


def test_grant_facts_lists_a_few_values_and_counts_the_rest():
    amounts = [f"${n},000" for n in range(11, 11 + GRANT_FACTS_MAX_LISTED + 2)]
    entry = _gf_entry(10, "Glimmer repair, " + ", ".join(amounts), "Glimmer repair")
    [finding] = lint_grant_facts({"entries": [entry]}, [_gf_table("Glimmer repair")])
    assert f"{amounts[GRANT_FACTS_MAX_LISTED - 1]} and 2 more" in finding["message"]
    assert amounts[GRANT_FACTS_MAX_LISTED] not in finding["message"]


def test_grant_facts_judges_an_unrendered_grant_against_the_rest_of_the_document():
    entry = _gf_entry(10, "Glimmer repair, $55,000", "Glimmer repair")
    [finding] = lint_grant_facts({"entries": [entry]}, [], [("p", "Glimmer repair")])
    assert GRANT_FACT_MISSING in finding["message"]
    assert finding["evidence"] == ["Glimmer repair, $55,000"]
    assert lint_grant_facts({"entries": [entry]}, [], [("p", "Glimmer repair, $55,000")]) == []


@pytest.mark.parametrize("entry", [
    _gf_entry(10, "Glimmer repair, $55,000", "Glimmer repair", code="H"),   # not a grant
    {"element_idx_start": 10, "taxonomy_code": "M2B", "text": "Glimmer repair, $55,000",
     "extracted_fields": "not an object"},
])
def test_grant_facts_ignores_what_is_not_a_grant_entry(entry):
    assert lint_grant_facts({"entries": [entry]}, [_gf_table("Glimmer repair")]) == []


# grant_facts wrong_slot (#1672): an amount the entry states, on the costs row
# of the other kind. Invented grants; a multi-year span unless the case is
# about the span.

_GF_SPAN = "07/18-06/23"


def _wrong_slot(text, code="M2B", **table):
    """The wrong_slot findings for one grant entry and its rendered table."""
    entry = _gf_entry(10, text, "Glimmer repair", code=code)
    table.setdefault("duration", _GF_SPAN)
    findings = lint_grant_facts({"entries": [entry]}, [_gf_table("Glimmer repair", **table)])
    return [f for f in findings if f": {GRANT_FACT_WRONG_SLOT}: " in f["message"]]


@pytest.mark.parametrize("text, total", [
    ("Glimmer repair, Annual Direct Costs: $250,000", "$250,000"),
    ("Glimmer repair\tAnnual Direct Costs\t$250,000", "$250,000"),        # its label is the cell before
    ("Glimmer repair, Funding by year (direct only): year 4-$250,000", "$250,000"),
    ("Glimmer repair, Total funding per year: $250,000", "$250,000"),     # per year wins over total
    ("Glimmer repair, yearly support, 2018-2023: $250,000", "$250,000"),
    ("Glimmer repair, Annual award amount: $40,000", "$40,000"),
    ("Glimmer repair, $250K annually", "$250,000"),                       # reformatted
    ("Glimmer repair, award of $250,000", "$250,000/yr"),                 # the cell says per year
])
def test_grant_facts_reports_a_yearly_amount_under_total_award(text, total):
    [finding] = _wrong_slot(text, total=total)
    assert finding["severity"] == "INFO" and finding["lint"] == "grant_facts"
    assert finding["message"].startswith(f"entry 10 (M2B): {GRANT_FACT_WRONG_SLOT}: $")
    assert f'under "{TOTAL_AWARD_LABEL}", which is labelled per year ({WRONG_SLOT_YEARLY_AS_TOTAL})' \
        in finding["message"]
    assert finding["evidence"] == ["Glimmer repair"]


def test_grant_facts_reports_a_yearly_amount_under_total_requested():
    [finding] = _wrong_slot("Glimmer repair, $90,000 per year requested", code="M2C",
                            requested="$90,000")
    assert f'$90,000 under "{TOTAL_REQUESTED_LABEL}", which is labelled per year' in finding["message"]


@pytest.mark.parametrize("text", [
    "Glimmer repair, 2018-2023, Total direct costs: $1,250,000",
    "Glimmer repair, $1,250,000 over 5 years",
    "Glimmer repair, $1,250,000 for the project period",
])
def test_grant_facts_reports_a_whole_award_under_annual_direct_costs(text):
    [finding] = _wrong_slot(text, annual="$1,250,000")
    assert (f'$1,250,000 under "{ANNUAL_COSTS_LABEL}", which is labelled as the whole award '
            f'({WRONG_SLOT_TOTAL_AS_ANNUAL})') in finding["message"]


def test_grant_facts_reports_swapped_amounts_in_one_finding():
    """A line that states both figures, rendered each in the other's row."""
    [finding] = _wrong_slot("Glimmer repair, Annual direct costs: $250,000; Total: $1,250,000",
                            annual="$1,250,000", total="$250,000")
    assert WRONG_SLOT_TOTAL_AS_ANNUAL in finding["message"]
    assert WRONG_SLOT_YEARLY_AS_TOTAL in finding["message"]


@pytest.mark.parametrize("text, table", [
    # a line that states both figures, each in its own row
    ("Glimmer repair, Annual direct costs: $250,000; Total: $1,250,000",
     {"annual": "$250,000", "total": "$1,250,000"}),
    ("Glimmer repair, $1,250,000 over 5 years ($250,000 annually)",
     {"annual": "$250,000", "total": "$1,250,000"}),
    # an open parenthesis labels the amount inside it, not the one before it
    ("Glimmer repair, Total: $1,250,000 (per year: $250,000)",
     {"annual": "$250,000", "total": "$1,250,000"}),
    # a total row that also shows the whole award
    ("Glimmer repair, $1,250,000 total, $250,000/yr", {"total": "$1,250,000 ($250,000/yr)"}),
    # a range of years is a span, not one numbered year
    ("Glimmer repair, Years 1-5: $1,250,000", {"total": "$1,250,000"}),
    ("Glimmer repair, Year 1-5 total $1,250,000", {"total": "$1,250,000"}),
    # a bare date range beside an amount says neither
    ("Glimmer repair, 2018-2023, $1,250,000", {"annual": "$1,250,000"}),
    ("Glimmer repair, 2018-2023, $1,250,000", {"total": "$1,250,000"}),
    # unlabelled, or labelled only "direct" (an open owner question, #1672)
    ("Glimmer repair, $250,000", {"total": "$250,000"}),
    ("Glimmer repair, Direct costs: $250,000", {"annual": "$250,000"}),
    ("Glimmer repair, Direct costs: $250,000", {"total": "$250,000"}),
    # an annual meeting is not a yearly figure; the label is in its own sentence
    ("Travel award, Annual Meeting of the Invented Society, $1,500", {"total": "$1,500"}),
    ("Glimmer repair, renewed annually for a decade. Overall: $90,000", {"total": "$90,000"}),
    # the text labels the amount both ways
    ("Glimmer repair, $250,000 per year; total of $250,000 to date", {"total": "$250,000"}),
    # a fiscal year on a grant whose span is unknown
    ("Glimmer repair, Direct costs FY 2022: $80,000", {"total": "$80,000", "duration": "07/21-Present"}),
])
def test_grant_facts_reads_no_wrong_slot_where_the_label_agrees_or_says_neither(text, table):
    assert _wrong_slot(text, **table) == []


@pytest.mark.parametrize("duration", ["07/19-06/20", "07/19-07/20", "2019", "2019-2020",
                                      "1 year", "6 months", "12 Months"])
def test_grant_facts_reads_no_wrong_slot_on_a_one_year_grant(duration):
    """A one-year grant's yearly figure is also its whole award; a span given
    by years alone is read at its shortest, so 2019-2020 may be one year."""
    assert _wrong_slot("Glimmer repair, $50,000 per year", total="$50,000", duration=duration) == []
    assert _wrong_slot("Glimmer repair, total $50,000", annual="$50,000", duration=duration) == []


@pytest.mark.parametrize("duration", ["07/19-07/21", "2018-2020", "07/19-Present", "",
                                      "2 years", "18 months"])
def test_grant_facts_reports_a_yearly_amount_on_a_longer_or_open_grant(duration):
    assert len(_wrong_slot("Glimmer repair, $50,000 per year", total="$50,000", duration=duration)) == 1


@pytest.mark.parametrize("duration, hits", [("07/19-06/23", 1), ("07/21-06/22", 0), ("", 0)])
def test_grant_facts_reads_a_fiscal_year_as_per_year_only_on_a_multi_year_grant(duration, hits):
    found = _wrong_slot("Glimmer repair, Direct costs FY 2022: $80,000", total="$80,000",
                        duration=duration)
    assert len(found) == hits


def _blank_duration_wrong_slot(text, **fields):
    """wrong_slot over one entry whose table renders the Duration blank."""
    entry = _gf_entry(10, text, "Glimmer repair", **fields)
    findings = lint_grant_facts({"entries": [entry]},
                                [_gf_table("Glimmer repair", total="$50,000", duration="")])
    return [f for f in findings if f": {GRANT_FACT_WRONG_SLOT}: " in f["message"]]


@pytest.mark.parametrize("text, fields", [
    # held-out MQZMMA shape: a stated length stage 6 renders blank
    ("Annual direct costs: | $50,000\nDuration of support: | 1 year", {}),
    ("Annual direct costs: | $50,000\nDuration of support: | 6 months", {}),
    ("Annual direct costs: $50,000. Duration: twelve months", {}),
    # stage-4 dates of one budget year
    ("Glimmer repair, $50,000 per year", {"start_date": "2019-07-01", "end_date": "2020-06-30"}),
    ("Glimmer repair, $50,000 per year", {"start_date": "07/2019", "end_date": "06/2020"}),
])
def test_grant_facts_reads_a_blank_duration_by_its_stage4_record(text, fields):
    """A blank rendered Duration falls back to the record's dates, or to the
    length its text states after a duration label: one budget year is skipped."""
    assert _blank_duration_wrong_slot(text, **fields) == []


@pytest.mark.parametrize("text, fields", [
    ("Annual direct costs: | $50,000\nDuration of support: | 3 years", {}),
    ("Glimmer repair, $50,000 per year", {"start_date": "2019-07-01", "end_date": "2022-06-30"}),
    ("Glimmer repair, $50,000 per year", {"start_date": "2019-07-01", "end_date": None}),
    # a length with no duration label says nothing about the grant's span
    ("Glimmer repair, $50,000 per year, a 6 months pilot", {}),
])
def test_grant_facts_keeps_wrong_slot_when_the_stage4_span_is_longer_or_unknown(text, fields):
    assert len(_blank_duration_wrong_slot(text, **fields)) == 1


def test_grant_facts_prefers_the_rendered_duration_over_stage4():
    """A rendered span wins: the stage-4 fallback reads only a blank Duration."""
    entry = _gf_entry(10, "Glimmer repair, $50,000 per year\nDuration: 1 year", "Glimmer repair")
    findings = lint_grant_facts({"entries": [entry]},
                                [_gf_table("Glimmer repair", total="$50,000", duration="07/18-06/22")])
    assert [f for f in findings if f": {GRANT_FACT_WRONG_SLOT}: " in f["message"]]


def test_grant_facts_leaves_a_foreign_amount_to_value_not_in_source():
    """An amount the entry's text does not state is #1575's copy, not a slot."""
    entry = _gf_entry(10, "Glimmer repair, $318,500 per year", "Glimmer repair")
    findings = lint_grant_facts({"entries": [entry]},
                                [_gf_table("Glimmer repair", total="$27,000/year", duration=_GF_SPAN)])
    assert [shape for _, _, shape, _ in _gf_shapes(findings)] == [GRANT_FACT_NOT_IN_SOURCE,
                                                                  GRANT_FACT_MISSING]


# lint_footer_in_record (#1584, RLADNC-01 shape): a PDF running footer kept as
# a stage-4 entry's '\t' part, and the record dated from it. Invented talks.

_FOOTER = "November 2020"


def _footer_talk(idx, text, **fields):
    return _fields_entry("L3", {"title": "Example talk", **fields}, text=text, idx=idx)


def _footer_talks(count, **fields):
    """`count` talks of 2014, each ending in the footer part."""
    return [_footer_talk(i, f"Example talk, Example Venue, 2014\t{_FOOTER}", **fields)
            for i in range(count)]


def test_footer_in_record_warns_on_a_record_dated_from_the_footer():
    entries = [*_footer_talks(FOOTER_MIN_ENTRIES - 1, date="2014"),
               _footer_talk(1275, f"{_FOOTER}\t26\tExample talk, Example Venue", date="2020-11")]
    findings = lint_footer_in_record({"entries": entries})
    assert [f["severity"] for f in findings] == ["INFO"] * (FOOTER_MIN_ENTRIES - 1) + ["WARN"]
    warn = findings[-1]
    assert warn["lint"] == "footer_in_record"
    assert warn["message"].startswith("entry 1275 (L3): ")
    assert "a date field holds its year" in warn["message"]
    assert warn["evidence"] == [f"{_FOOTER} | 26"]


def test_footer_in_record_is_info_when_the_year_is_also_the_records_own():
    entries = _footer_talks(FOOTER_MIN_ENTRIES - 1, date="2014") + [
        _footer_talk(9, f"Example talk, Example Venue, 2020\t{_FOOTER}", date="2020")]
    assert [f["severity"] for f in lint_footer_in_record({"entries": entries})] == [
        "INFO"] * FOOTER_MIN_ENTRIES


def test_footer_in_record_needs_the_part_on_five_entries():
    entries = _footer_talks(FOOTER_MIN_ENTRIES - 1, date="2020-11")
    assert FOOTER_MIN_ENTRIES == 5
    assert lint_footer_in_record({"entries": entries}) == []
    # One entry carrying it twice is still one entry.
    entries.append(_footer_talk(0, f"{_FOOTER}\tExample talk\t{_FOOTER}"))
    assert lint_footer_in_record({"entries": entries}) == []


def test_footer_in_record_reads_whole_parts_only():
    """A month-year inside a part is the record's own date, not a footer."""
    entries = [_footer_talk(i, f"Example talk, {_FOOTER}, Example Venue", date="2020-11")
               for i in range(FOOTER_MIN_ENTRIES + 1)]
    assert lint_footer_in_record({"entries": entries}) == []


@pytest.mark.parametrize("page, quoted", [
    ("27", f"{_FOOTER} | 27"), ("Page 3 of 9", f"{_FOOTER} | Page 3 of 9"),
    ("Example Venue", _FOOTER), ("1234", _FOOTER)])
def test_footer_in_record_quotes_a_page_number_beside_the_footer(page, quoted):
    entries = _footer_talks(FOOTER_MIN_ENTRIES - 1) + [
        _footer_talk(9, f"Example talk, 2014\t{_FOOTER}\t{page}")]
    assert lint_footer_in_record({"entries": entries})[-1]["evidence"] == [quoted]


@pytest.mark.parametrize("footer", ["Nov. 2020", "NOVEMBER 2020", "Sept 2019"])
def test_footer_in_record_reads_abbreviated_and_capitalised_months(footer):
    entries = [_footer_talk(i, f"Example talk, 2014\t{footer}") for i in range(FOOTER_MIN_ENTRIES)]
    assert len(lint_footer_in_record({"entries": entries})) == FOOTER_MIN_ENTRIES


def test_footer_in_record_is_silent_on_entries_without_text():
    assert lint_footer_in_record({"entries": [{"taxonomy_code": "L3"}] * 6}) == []



# ==========================================================================
# lint_cross_entry_value (#1575): a stage-4 value its own entry's text lacks
# that another entry of the same stage-4 call states. Cases, each its test:
# - fires on UVZNIC 592's shape (dates, amount, effort, role from one grant
#   onto another), naming each value and the entry it is from: WARN;
# - fires on 559's shape: a second record that is another entry's mentee;
# - silent on a value its own text states in another form (two-digit years,
#   "Principal Investigator" for PI, "Co - PI", "P.I.", a plural label, an
#   FTE fraction, a year mistyped by one keystroke: #1840);
# - silent across call groups: another taxonomy code, or another batch;
# - stage 3b's order, not stage 4's element order, cuts the batches; a stage
#   3b missing an extracted entry falls back to stage 4's order;
# - too-short entries and the header/footer contact entry are no batch's;
# - silent on a year for an entry that states none, a role for a grant that
#   labels none, the entry's group year, and a person the entry names in part;
# - the owner's own name words are never judged a borrowed person.

def _cev_entry(idx, text, fields, code="M2B", **extra):
    return {"element_idx_start": idx, "element_idx_end": idx, "taxonomy_code": code,
            "text": text, "extracted_fields": fields, **extra}


_CEV_592 = ("NCI/ 5R01CA000001-01A1 (MPI: Owner, Other, Effort: 20%) \u201cExample Imaging\u201d "
            "Direct Costs: $326,020/year\tDates of Award: 04/21/17-03/31/23")
_CEV_594 = ("Example Rhythms (PI: Owner) \u201cExample Platform\u201d\tDirect Costs: $300,000\t"
            "Dates of Award: 04/01/2022-2023")
_CEV_603 = ("Example Young Investigator Award (PI: Owner, Effort: 30%) \u201cExample Trial\u201d "
            "Direct Costs: $30,000/year\tDate of Award: 07/01/1997-06/30/1999")


def _cev_run(*entries, owner="Cynthia Example Owner"):
    return {"cv_owner": {"full_name": owner, "last_name": owner.split()[-1]},
            "entries": list(entries)}


def test_cross_entry_value_names_each_value_another_grant_of_the_call_states():
    borrowed = {"start_date": "1997-07-01", "end_date": "1999-06-30",
                "total_funding": "$30,000/year", "percent_effort": "30%", "pi_role": "PI",
                "grant_number": "5R01CA000001-01A1", "title": "Example Imaging"}
    stage4 = _cev_run(_cev_entry(592, _CEV_592, borrowed),
                      _cev_entry(594, _CEV_594, {"start_date": "2022-04-01", "pi_role": "PI"}),
                      _cev_entry(603, _CEV_603, {"start_date": "1997-07-01", "pi_role": "PI"}))

    [finding] = lint_cross_entry_value(stage4)

    assert finding["lint"] == "cross_entry_value" and finding["severity"] == "INFO"
    message = finding["message"]
    assert message.startswith("entry 592 (M2B): ")
    for named in ("start_date='1997-07-01' (in 603's text)", "end_date='1999-06-30' (in 603's text)",
                  "total_funding='$30,000/year' (in 603's text)",
                  "percent_effort='30%' (in 603's text)", "pi_role='PI' (in 594's text)"):
        assert named in message
    assert "grant_number" not in message and "title" not in message
    assert finding["evidence"] == [_CEV_592[:FIELD_EVIDENCE_VALUE_CHARS]]


def test_cross_entry_value_reads_a_second_record_that_is_another_entrys_mentee():
    own = {"mentee_name": "Esha Example", "start_date": "2017", "end_date": "2018"}
    foreign = {"mentee_name": "Laura Sample, MSW, PhD", "start_date": "2021", "end_date": "2022"}
    stage4 = _cev_run(
        _cev_entry(559, "Esha Example, Medical Student Research, 2017-18",
                   {**foreign, STAGE4_RECORDS_KEY: [own, foreign]}, code="N3B"),
        _cev_entry(573, "Laura Sample, MSW, PhD, Postdoctoral Fellow (T32, 2021-2022)",
                   {"mentee_name": "Laura Sample", "start_date": "2021"}, code="N3B"))

    [finding] = lint_cross_entry_value(stage4)

    assert finding["message"].startswith("entry 559 (N3B): ")
    assert "mentee_name='Laura Sample, MSW, PhD' (in 573's text)" in finding["message"]
    assert "start_date='2021' (in 573's text)" in finding["message"]
    assert "Esha" not in finding["message"]


@pytest.mark.parametrize(("own_text", "fields"), [
    (_CEV_592, {"start_date": "2017-04-21", "end_date": "2023-03-31", "pi_role": "MPI",
                "total_funding": "$326,020/year", "percent_effort": "20%"}),
    ("Example Award, Principal Investigator 1998-1999", {"pi_role": "PI"}),
    ("Example Grant 1985-1990 (Co - PI Program VI)", {"pi_role": "Co-PI"}),
    ("Example Grant 1987-1990. P.I. Owner", {"pi_role": "PI"}),
    ("Example Grant 1987-1990 (PI: Other) Role: co- investigator", {"pi_role": "co-investigator"}),
    ("Example Grant 1991-2018 Investigators - Owner, Other", {"pi_role": "Investigator"}),
    # #1840: the shared grounding reads an FTE fraction and a mistyped year.
    ("Example Grant (PI: Owner) Percent Effort: 4 hours a week/0.100 FTE 07/01/15-07/01/16",
     {"percent_effort": "10%"}),
    ("2009-20011 | Example Image Retrieval", {"start_date": "2009", "end_date": "2011"}),
])
def test_cross_entry_value_is_silent_on_a_value_its_own_text_states(own_text, fields):
    other = ("Other Grant (PI: Owner; Co-PI: Other; co-investigator: Owner; Investigator: Owner) "
             "$30,000/year 30% 10% 1997-1999 2017-2023 2009-2011 MPI")
    assert lint_cross_entry_value(_cev_run(_cev_entry(1, own_text, fields),
                                           _cev_entry(2, other, {}))) == []


def test_cross_entry_value_only_compares_entries_of_one_call():
    borrowed = {"start_date": "1997-07-01"}
    other_code = _cev_run(_cev_entry(592, _CEV_592, borrowed),
                          _cev_entry(603, _CEV_603, {}, code="M2A"))
    assert lint_cross_entry_value(other_code) == []

    fillers = [_cev_entry(600 + i, f"Example committee {i}, 2001", {}, code="Q2")
               for i in range(STAGE4_BATCH_SIZE - 2)]
    same_batch = _cev_run(_cev_entry(592, _CEV_592, borrowed), *fillers,
                          _cev_entry(700, _CEV_603, {}))
    next_batch = _cev_run(_cev_entry(592, _CEV_592, borrowed), *fillers,
                          _cev_entry(650, "Example committee, 2001", {}, code="Q2"),
                          _cev_entry(700, _CEV_603, {}))
    assert len(lint_cross_entry_value(same_batch)) == 1
    assert lint_cross_entry_value(next_batch) == []


def test_cross_entry_value_cuts_batches_in_stage_3b_order():
    """Stage 4 sorts a table's string index after every number; its batches
    were cut in stage 3b's order, where the table comes first (BCTOGR)."""
    table = _cev_entry("table_1", _CEV_592, {"start_date": "1997-07-01"})
    grant = _cev_entry(1, _CEV_603, {})
    fillers = [_cev_entry(i, f"Example committee {i}, 2001", {}, code="Q2")
               for i in range(2, STAGE4_BATCH_SIZE + 1)]
    stage4 = _cev_run(grant, *fillers, table)
    stage3b = {"entries": [table, grant, *fillers]}

    assert lint_cross_entry_value(stage4) == []
    assert len(lint_cross_entry_value(stage4, stage3b)) == 1
    # Fragments and duplicates stage 4 never received do not shift a batch.
    skipped = {"entries": [table, {"text": "Example fragment", "is_fragment": True},
                           {"text": "Example duplicate", "is_duplicate": True}, grant, *fillers]}
    assert len(lint_cross_entry_value(stage4, skipped)) == 1
    # A stage 3b that lacks an extracted entry is another run's: stage 4's order.
    assert lint_cross_entry_value(stage4, {"entries": [table, grant]}) == []


def test_cross_entry_value_leaves_out_entries_stage_4_never_batched():
    borrowed = _cev_entry(592, _CEV_592, {"start_date": "1997-07-01"})
    fillers = [_cev_entry(600 + i, f"Example committee {i}, 2001", {}, code="Q2")
               for i in range(STAGE4_BATCH_SIZE - 2)]
    unbatched = [_cev_entry(640, "x", {}, code="Q2", extraction_skipped=True),
                 _cev_entry(999999, "Tel 555-0100", {}, code="A",
                            **{OWNER_CONTACT_SOURCE_KEY: OWNER_CONTACT_SOURCE_HEADER_FOOTER})]
    stage4 = _cev_run(borrowed, *fillers, *unbatched, _cev_entry(700, _CEV_603, {}))
    assert len(lint_cross_entry_value(stage4)) == 1


@pytest.mark.parametrize(("own_text", "fields", "extra"), [
    ("Example talk, Grand Rounds, April 29", {"date": "1997-04-29"}, {}),       # states no year
    ("Example Grant 2005-2007. Owner MB. Example title", {"pi_role": "PI"}, {}),  # labels no role
    ("Example talk, Grand Rounds, 2001", {"date": "1997"}, {GROUP_YEAR_KEY: "1997"}),
    ("Example Grant 1999-2001 P.I. (Fouad, M)", {"pi_name": "Mona Fouad"}, {}),  # named in part
    ("Sample Grant 1999-2001 (MPI)", {"pi_name": "Cynthia Example Owner"}, {}),  # the owner
    ("Sample Grant 1999-2001 (MPI)", {"pi_name": "Li Wu"}, {}),          # too short to judge
    ("Sample Grant 1999-2001 (MPI)", {"pi_name": "FACS"}, {}),           # not a Title-case word
    ("Sample Grant 1999-2001 (PI: Owner)", {"pi_role": "Principal Investigator"}, {}),  # initials
    ("Sample Grant 1999-2001 (Co-I: Owner)", {"pi_role": "Principal Investigator"}, {}),
])
def test_cross_entry_value_is_silent_where_the_value_is_not_anothers(own_text, fields, extra):
    """The last row: another entry's "PI" is not read as "Principal
    Investigator" by its initials; only the entry's own text is."""
    other = ("Other Grant (PI: Mona Fouad, Cynthia Example Owner, Li Wu, FACS) 1997-04-29 1997 "
             "Principal Investigator: Owner") if "Co-I" not in own_text else "Other Grant (PI: Owner) 1997"
    assert lint_cross_entry_value(_cev_run(_cev_entry(1, own_text, fields, **extra),
                                           _cev_entry(2, other, {}))) == []


def test_cross_entry_value_needs_every_judged_name_word_in_the_other_entry():
    own = "Example mentee award 2001-2003, Peter Example"
    one_word = _cev_run(_cev_entry(1, own, {"mentee_name": "Laura Sample"}, code="N3B"),
                        _cev_entry(2, "Laura Other, 2004-2006", {}, code="N3B"))
    both = _cev_run(_cev_entry(1, own, {"mentee_name": "Laura Sample"}, code="N3B"),
                    _cev_entry(2, "Laura Sample, 2004-2006", {}, code="N3B"))
    assert lint_cross_entry_value(one_word) == []
    assert len(lint_cross_entry_value(both)) == 1



def test_cross_entry_value_reads_a_borrowed_record_that_only_stage4_records_holds():
    """Stage 4 keeps the last record as the entry's scalar fields; a borrowed
    record before it is read from `stage4_records`."""
    own = {"mentee_name": "Esha Example", "start_date": "2017", "end_date": "2018"}
    foreign = {"mentee_name": "Laura Sample", "start_date": "2021", "end_date": "2022"}
    stage4 = _cev_run(
        _cev_entry(559, "Esha Example, Medical Student Research, 2017-18",
                   {**own, STAGE4_RECORDS_KEY: [foreign, own]}, code="N3B"),
        _cev_entry(573, "Laura Sample, Postdoctoral Fellow (T32, 2021-2022)", {}, code="N3B"))
    [finding] = lint_cross_entry_value(stage4)
    assert "mentee_name='Laura Sample' (in 573's text)" in finding["message"]


def test_cross_entry_value_reads_a_list_of_names_as_its_text():
    stage4 = _cev_run(
        _cev_entry(1, "Example Grant 1999-2001 (MPI: Owner)", {"co_investigators": ["Laura Sample"]}),
        _cev_entry(2, "Other Grant 2003-2005 (PI: Owner; Co-I: Laura Sample)", {}))
    [finding] = lint_cross_entry_value(stage4)
    assert "co_investigators=\"['Laura Sample']\" (in 2's text)" in finding["message"]


# ==========================================================================
# lint_journal_name_joined (#1414): a Q4C/Q4D journal_name that renders two
# journals, or a journal and the owner's role, as one row.

def _journal_entry(name, code="Q4D", text="Example reviewing line"):
    return {"element_idx_start": 7, "taxonomy_code": code, "text": text,
            "extracted_fields": {"journal_name": name}}


def _journal_findings(*entries):
    return lint_journal_name_joined({"entries": list(entries)})


@pytest.mark.parametrize("name, shapes", [
    # A lost column separator kept as a tab.
    ("Example Child Research\tThe Example Journal of Child Health", ["tab"]),
    # A role or section word left in the name.
    ("Example Journal of Pharmacology, Editorial Board",
     ["role word 'Editorial Board'", "joined"]),
    ("Example Medical Journal - International Advisory Board", ["role word 'Advisory Board'"]),
    ("Ad hoc Example Neurology", ["role word 'Ad hoc'"]),
    ("Example Cardiology (Elite Reviewer)", ["role word 'Reviewer'"]),
    ("Example Science - Board of Reviewing Editors", ["role word 'Editors'"]),
    ("Example Hepatology (Example Elsewhere section)", ["role word 'section'"]),
    ("Example Psychiatry Consultant Panel", ["role word 'Panel'"]),
    ("Example Medicine (Referee)", ["role word 'Referee'"]),
    ("Example Medicine (Invited Referees)", ["role word 'Referees'"]),
    # "Section" not followed by a letter or numeral is a section of the journal.
    ("Example Section Alpha Journal", ["role word 'Section'"]),
    # Only a capital letter or a numeral names a lettered section.
    ("Example Oncology (section a)", ["role word 'section'"]),
    # Two journals joined by a semicolon or by a double space.
    ("Example Cancer; Example Journal of Cancer", ["joined"]),
    ("Example Cancer Therapeutics  Example Surgical Endoscopy", ["joined"]),
    # A comma between two title-cased runs (IEUPKK 190).
    ("Molecular Cancer Therapeutics, Surgical Endoscopy", ["joined"]),
    # A list already, so its last piece opening with "The" is a journal.
    ("Example Biology, Example Chemistry, The Journal of Immunology", ["joined"]),
    # A long last piece after one title is a journal, not a subject list.
    ("Child Development, Journal of the American Academy of Child and Adolescent Psychiatry",
     ["joined"]),
    # One word past the subject-list bound (JOURNAL_SUBJECT_LIST_MAX_WORDS).
    ("Journal of Example, Neurosurgery and Clinical Child Psychiatry", ["joined"]),
])
def test_journal_name_shapes_flags(name, shapes):
    assert journal_name_shapes(name) == shapes


@pytest.mark.parametrize("name", [
    # One title with commas in it: a one-word piece is part of the title.
    "International Journal of Radiation Oncology, Biology, Physics",
    "Proceedings of the National Academy of Sciences, USA",
    "Annals of Otology, Rhinology, and Laryngology",
    "JACC, Journal of the American College of Cardiology",
    "Cognitive, Affective, Behavioral Neuroscience",
    # A comma inside a parenthetical joins nothing.
    "Example Journal (Example Society, Example Chapter)",
    # A subject list after one title.
    "Journal of Neurology, Neurosurgery and Psychiatry",
    "Global Health, Epidemiology & Genomics",
    # A subject list at exactly JOURNAL_SUBJECT_LIST_MAX_WORDS words.
    "Journal of Example, Neurosurgery and Clinical Psychiatry",
    # A continuation, a publisher, a subtitle.
    "Child Abuse and Neglect, The International Journal",
    "Advances in Medicine, Hindawi Publishing",
    "Example Clinical Medicine, Elsevier Science",
    "Revista Example, Official Journal of the Example Society (EXS), Elsevier",
    # A parenthetical cut out leaves no double space to read as a join.
    "Bio Medical Central (BMC) Psychiatry",
    # A bare "Board" or "Review" is a title word, not a role.
    "Journal of the American Board of Example Medicine",
    "Obesity Reviews",
    # "Section" with a letter or numeral is part of the title.
    "Acta Crystallographica Section E",
    "Example Physics Section IV",
    "Example Annals Section 2",
    "Example Journal",
])
def test_journal_name_shapes_silent(name):
    assert journal_name_shapes(name) == []


def test_journal_name_joined_warns_once_per_entry():
    findings = _journal_findings(_journal_entry("Example Cancer; Example Journal of Cancer"))
    assert [(f["lint"], f["severity"]) for f in findings] == [("journal_name_joined", "WARN")]
    assert findings[0]["message"] == (
        "entry 7 (Q4D): journal_name 'Example Cancer; Example Journal of Cancer' (joined) "
        "-- renders as one journal row")
    assert findings[0]["evidence"] == ["Example reviewing line"]


def test_journal_name_joined_reads_each_stage4_record():
    entry = _journal_entry("Example Journal", code="Q4C")
    entry["extracted_fields"][STAGE4_RECORDS_KEY] = [
        {"journal_name": "Example Journal"},
        {"journal_name": "Example Journal of Pharmacology, Editorial Board"},
        {"journal_name": None},
        "Example Journal; a stage4_records child that is not a record",
    ]
    findings = _journal_findings(entry)
    assert len(findings) == 1
    assert "'Example Journal of Pharmacology, Editorial Board'" in findings[0]["message"]


@pytest.mark.parametrize("entry", [
    _journal_entry("Example Cancer; Example Journal of Cancer", code="Q4A"),
    _journal_entry("Example Journal"),
    {"element_idx_start": 1, "taxonomy_code": "Q4D", "text": "x", "extracted_fields": {}},
    {"element_idx_start": 1, "taxonomy_code": "Q4D", "text": "x",
     "extracted_fields": {"journal_name": ["Example A", "Example B"]}},
])
def test_journal_name_joined_silent(entry):
    assert _journal_findings(entry) == []


def test_dedup_lints_skip_a_drop_written_as_a_tracked_deletion():
    """#2174: a drop stage 6 wrote struck through after its kept entry is in
    the docx, so neither lint reads it as lost; any other `shown_as` is."""
    from unified_pipeline.stage6.dedup import (
        DEDUP_SHOWN_LABELS,
        DEDUP_SHOWN_TRACKED,
        DEDUP_SHOWN_UNPLACED,
    )
    suspect = {"code": "N1", "metric": "jaccard", "dropped_text": "alpha beta gamma delta",
               "kept_text": "alpha"}
    for lint, decision in ((lint_dedup_drops, suspect), (lint_dedup_merged, _MERGED_CARD)):
        assert lint({"dedup_decisions": [dict(decision, shown_as=DEDUP_SHOWN_TRACKED)]}) == []
        assert lint({"dedup_decisions": [dict(decision, shown_as=DEDUP_SHOWN_LABELS)]}) == []
        assert len(lint({"dedup_decisions": [dict(decision, shown_as=DEDUP_SHOWN_UNPLACED)]})) == 1


# fanned_mentee_records (#2067, HFQYOM CAZIMU-02) -- two stage-4 records of one
# mentee entry name the same mentee, the later starting in or after the year
# the earlier ends. Invented mentees; no corpus text.

_FANNED_TEXT = "Jane Doe, PhD student, 2013-2015, Example Lab. Example Pharma, 2019-"


def _fanned_record(name="Jane Doe", start="2013", end="2015", **fields):
    return {"mentee_name": name, "start_date": start, "end_date": end, **fields}


def _fanned(*records, code="N3B", text=_FANNED_TEXT):
    """The lint over one entry whose fields are stage 4's: the last record's
    scalars beside the records."""
    return lint_fanned_mentee_records({"entries": [{
        "element_idx_start": 126, "taxonomy_code": code, "hierarchy": ["Mentoring"],
        "text": text, "extracted_fields": {**records[-1], "stage4_records": list(records)}}]})


def test_fanned_mentee_records_flags_a_later_career_item_as_info():
    """CAZIMU-02's shape: the mentee's later employer came back as a second
    record of the same mentee, dated after the first one ends."""
    findings = _fanned(_fanned_record(), _fanned_record(start="2019", end="present", funding_source="Example Pharma"))
    assert [(f["lint"], f["severity"]) for f in findings] == [("fanned_mentee_records", "INFO")]
    assert findings[0]["message"].startswith(
        "entry 126 (N3B): mentee 'Jane Doe' is 2 tables, one starting 2019 after another ends 2015")
    assert findings[0]["evidence"] == [_FANNED_TEXT]


def test_fanned_mentee_records_flags_a_record_starting_the_year_the_other_ends():
    """CAZIMU's second shape: clinical training 2018-2021 after a PhD 2015-2018."""
    assert len(_fanned(_fanned_record(start="2015", end="2018"), _fanned_record(start="2018", end="2021"))) == 1


def test_fanned_mentee_records_flags_the_later_record_when_it_is_listed_first():
    """WLUZVM 835's order (synthesized): stage 4 lists the later-dated record
    before the earlier one, so the pair must be read in both orders."""
    findings = _fanned(_fanned_record(start="2019", end="2020"), _fanned_record())
    assert len(findings) == 1
    assert "one starting 2019 after another ends 2015" in findings[0]["message"]


def test_fanned_mentee_records_spares_records_that_overlap():
    assert _fanned(_fanned_record(start="2015", end="2018"), _fanned_record(start="2016", end="2017")) == []


def test_fanned_mentee_records_spares_two_mentees():
    """A line naming two mentees is two records, rightly."""
    assert _fanned(_fanned_record(name="Jane Doe"), _fanned_record(name="John Roe", start="2019", end="2020")) == []


def test_fanned_mentee_records_compares_names_casefolded_with_spaces_collapsed():
    findings = _fanned(_fanned_record(name="Jane  Doe"), _fanned_record(name="jane doe", start="2019", end="2020"))
    assert [f["message"].split(" is ")[0] for f in findings] == ["entry 126 (N3B): mentee 'Jane Doe'"]


def test_fanned_mentee_records_reads_only_mentee_codes():
    later = _fanned_record(start="2019", end="2020")
    assert len(_fanned(_fanned_record(), later, code="N3A")) == 1
    assert _fanned(_fanned_record(), later, code="D1") == []


def test_fanned_mentee_records_needs_an_earlier_end_year_and_a_later_start_year():
    """An open or blank date dates no step: "present" ends no record and a
    blank start starts none."""
    assert _fanned(_fanned_record(end="present"), _fanned_record(start="2019", end="2020")) == []
    assert _fanned(_fanned_record(), _fanned_record(start=None, end="2020")) == []


def test_fanned_mentee_records_spares_two_tables_with_the_same_dates():
    """Two roles in the same year are no later step."""
    text = "Jane Doe, summer student 1992; lab assistant 1992"
    student = _fanned_record(start="1992", end="1992", mentee_level="summer student")
    assistant = _fanned_record(start="1992", end="1992", mentee_level="lab assistant")
    assert _fanned(student, assistant, text=text) == []
    assert len(_fanned(student, {**assistant, "start_date": "1993", "end_date": "1993"},
                       text=text.replace("assistant 1992", "assistant 1993"))) == 1


def test_fanned_mentee_records_skips_a_record_naming_no_fanned_record():
    for blank in (None, "", "  "):
        assert _fanned(_fanned_record(name=blank), _fanned_record(name=blank, start="2019", end="2020")) == []


def test_fanned_mentee_records_dates_a_record_by_its_first_start_and_last_end_year():
    """A record dated in two periods spans from its first start year to its
    last end year: a record starting inside that span is no later step."""
    assert _fanned(_fanned_record(start="2013", end="2014 and 2016"), _fanned_record(start="2015", end="2017")) == []
    assert _fanned(_fanned_record(start="2013", end="2016"), _fanned_record(start="2014, 2017", end="2018")) == []


def test_fanned_mentee_records_reports_one_finding_per_entry_and_mentee():
    findings = _fanned(_fanned_record(), _fanned_record(start="2016", end="2017"), _fanned_record(start="2019", end="2020"))
    assert len(findings) == 1 and " is 3 tables" in findings[0]["message"]


def test_fanned_mentee_records_needs_stage4_records():
    """An entry stage 4 did not split is one record, never two."""
    assert lint_fanned_mentee_records({"entries": [{
        "element_idx_start": 1, "taxonomy_code": "N3B", "text": _FANNED_TEXT,
        "extracted_fields": _fanned_record()}]}) == []


def test_fanned_mentee_records_spares_a_record_stage_6_folds_into_the_mentee_table():
    """ZDKMKD's shape (#2130): an accomplishment line, dated after the
    period, is folded into the mentee's one table, so no second table."""
    text = "Jane Doe, MD/PhD candidate (2021-2024)\tPaper in process (2025)"
    head = _fanned_record(start="2021", end="2024", mentee_level="MD/PhD candidate")
    paper = _fanned_record(start="2025", end=None, mentee_level="MD/PhD candidate",
                           research_focus="Paper in process")
    assert _fanned(head, paper, text=text) == []
    assert len(_fanned(head, {**paper, "end_date": "2026"}, text=text)) == 1
