#!/usr/bin/env python3
"""
Stage 6: WCM Word Template Generation

Generates a WCM-formatted Word document from Stage 5 enriched output.

Features:
- Fills all WCM template sections based on taxonomy codes
- Bolds the CV owner's name (target_name) in publications
- Adds Word comments for reformatted fields showing original text
- Uses tracked changes/comments for enriched data

Input: Stage 5 enriched JSON (or Stage 4 fields JSON if no enrichment needed)
Output: WCM-formatted .docx file

Author: Scholar Signals CV Pipeline
Date: 2025-11-29
"""

import functools
import json
import logging
import os
import re
import sys
import traceback
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, NamedTuple

logger = logging.getLogger(__name__)

# stats key counting _classify_geographic_scope LLM failures (#547).
GEO_SCOPE_FAILURE_STAT = 'geographic_classification_failures'

# stats key counting _reclassify_entry_segments LLM failures (#652).
RECLASSIFY_FAILURE_STAT = 'segment_reclassification_failures'

try:
    from docx import Document
    from docx.document import Document as DocumentType
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_PARAGRAPH_ALIGNMENT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import nsmap, qn
    from docx.oxml.table import CT_Tbl
    from docx.oxml.xmlchemy import BaseOxmlElement
    from docx.parts.document import DocumentPart
    from docx.shared import Inches, Pt, RGBColor, Twips
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from docx.text.run import Run
    from lxml import etree
except ImportError:
    logger.error("Error: python-docx not installed. Install with: pip install python-docx lxml")
    sys.exit(1)

from unified_pipeline.core.credential_lines import (
    BOARD_CODE,
    LICENCE_CODE,
    OTHER_EDUCATION_CODE,
    is_credential_pin,
    licensed_profession,
)
from unified_pipeline.core.honor_lines import YEAR_RE
from unified_pipeline.core.render_check import entry_fragments, entry_lines
from unified_pipeline.core.template_boilerplate import (
    is_foreign_template_instruction,
    is_source_boilerplate,
    is_template_instruction,
)
from unified_pipeline.core.text_norm import norm, tab_record_segments
from unified_pipeline.core.validators.hierarchy_mismatch_flagger import (
    code_matches_expected,
    get_expected_codes_from_hierarchy,
)
from unified_pipeline.llm.retry import LLMOutageError
from unified_pipeline.llm_client import LlmUsage, call_llm
from unified_pipeline.log_redaction import redacted_error_label
from unified_pipeline.stage4.context_headings import _is_heading_shaped
from unified_pipeline.stage4.extraction import (
    UnextractedContentReport,
    calculate_unextracted_content,
)
from unified_pipeline.stage4.schemas import FIELD_SCHEMAS, STAGE4_RECORDS_KEY
from unified_pipeline.stage6 import render_check, supplementary
from unified_pipeline.stage6.dedup import (  # noqa: F401
    DEDUP_PAIR_KEY,
    DEDUP_SHOWN_LABELS,
    DEDUP_SHOWN_PRINTED,
    DEDUP_SHOWN_REMOVED,
    DEDUP_SHOWN_TRACKED,
    DEDUP_SHOWN_UNPLACED,
    _STOP_WORDS,
    DEDUP_FULL_CONTAINMENT_MIN_TOKENS,
    DEDUP_FUSED_BLOB_RECORD_LINES,
    _drop_is_safe,
    _entry_signature_words,
    _entry_title_words,
    _significant_words,
    deduplicate_entries,
    recovered_row_already_rendered,
    restore_kept,
)
from unified_pipeline.stage6.blank_lines import even_out_blank_lines
from unified_pipeline.stage6.empty_slots import NOT_APPLICABLE, TemplateSnapshot, fill_empty_slots, snapshot_template
from unified_pipeline.stage6.fan_out import (
    _RENDERED_FIELDS,
    BUILT_TEXT_SEPARATOR,
    FANNED_OUT_FROM,
    LAST_STAGE4_RECORD,
    DeclinedList,
    fan_out_multi_record_entries,
    has_built_text,
    is_split_record,
    record_scope,
    record_text,
    unrendered_list_warnings,
)
from unified_pipeline.stage6.institution_headings import consume_institution_headings

# Every name below is re-exported from this module by being imported here: it is
# the public import surface (tests/test_stage6_import_surface.py pins 21 of them).
# run_full_pipeline.py and the backend orchestrator.py are parallel drivers over
# the same stage_* modules and share no code, so a name that moves without a
# re-export lands silently in whichever driver nobody ran. The blanket
# `noqa: F401` is deliberate -- several of these have no caller left in this file
# and exist purely to keep that surface intact.
from unified_pipeline.stage6.formatting import (  # noqa: F401
    _MONTH_NAMES,
    DATE_FORMATS,
    _clear_table_data,
    _format_citation,
    _format_currency,
    _format_mentee_duration,
    _set_cell_background,
    _set_cell_borders,
    _set_cell_text,
    _set_cell_vertical_alignment,
    _set_font,
    _set_paragraph_spacing,
    _set_table_border,
    card_date,
    format_date_for_section,
    format_date_range,
    is_cviche_box,
    apply_entry_bullet,
    ensure_entry_bullet_num_id,
    mark_entry_end,
    normalize_iso_dates_in_text,
    plain_entry_left_twips,
    write_entry_line,
)
from unified_pipeline.stage6.normalization import (  # noqa: F401
    _ALL_PHONE_SLOT_KEYS,
    _CELL_PHONE_KEYS,
    _HOME_ADDRESS_KEYS,
    _HOME_PHONE_KEYS,
    _OFFICE_ADDRESS_KEYS,
    _OFFICE_PHONE_KEYS,
    _PII_FRAGMENT_SPLIT_RE,
    _TAXONOMY_CODE_PREFIX,
    _address_cell_text,
    _clean_inline_tabs,
    _committee_cell_text,
    _deduplicate_repeated_content,
    _from_pii_fragment,
    _get_cleaned_institution_name,
    _labels_its_own_address_slots,
    _labels_its_own_phone_slots,
    _line_without_shown_role_and_dates,
    _normalize_author_names,
    _phone_cell_text,
    _pii_fragments,
    _squash,
    _strip_markdown_for_word,
    _strip_org_tail,
    _strip_taxonomy_code,
    grant_status_rebucket_target,
    line_without_edge_dates,
    split_fused_citation_entries,
)
from unified_pipeline.stage6.parsing import (  # noqa: F401
    _MONTH_NAME_TO_NUM,
    _dates_overlap_or_match,
    _extract_last_name_from_uid,
    _extract_name_from_uid,
    _extract_year_from_text,
    _get_entry_date_range,
    _is_mentee_record,
    _is_mentoring_outcome,
    _is_orphan_fragment,
    _is_structural_label,
    _is_table_header_entry,
    _parse_date_components,
    _parse_multi_membership_entry,
    _refold_shattered,
    names_teaching_or_authorship_role,
)
from unified_pipeline.stage6.parsing.dates import _SEASON_TOKENS, CURRENT_DATE_VALUES
from unified_pipeline.stage6.parsing.entry_card import (
    EntryLayout,
    EntryParagraph,
    entry_card,
    entry_layout,
)
from unified_pipeline.stage6.parsing.text import (
    ATTENDANCE_OPENING_RE,
    DATE_LED_SOURCE_TEXT,
    heading_names_teaching_role,
    split_date_led_records,
)
from unified_pipeline.stage6.normalization.pii import _BARE_EMAIL_SHAPE, _BARE_PHONE_SHAPE
from unified_pipeline.stage6.pii_pass import (  # noqa: F401
    PII_REDACTED_NOTICE,
    PII_WITHHELD_KEY,
    WITHHELD_COMMENT_AUTHOR,
    PiiPassResult,
    relocate_withheld,
    run_pii_pass,
    withheld_comment_text,
)
from unified_pipeline.stage6.record_dedup import HONOR_CODE, deduplicate_record_groups
from unified_pipeline.stage6.row_receipts import DiscardingLedger, RowReceiptLedger, SectionReceipt
from unified_pipeline.stage6.render_check import (  # noqa: F401
    _COLUMN_HEADER_WORDS,
    _IDENTIFYING_FIELDS,
    _MONTH_WORDS,
    _RECORD_DATE_PREFIX_RE,
    _RENDER_TOKEN_RE,
    RECLASSIFY_MIN_TOKEN_COVERAGE,
    RECORD_DATE_LINE_MIN_CHARS,
    RENDER_PIECE_MIN_CHARS,
    RENDER_PIECE_WINDOW,
    RENDER_TOKEN_MIN_COUNT,
    RENDER_TOKEN_OVERLAP,
    RETIRED_TAXONOMY_CODES,
    T_RECORD_OVERLAP,
    UNRENDERED_MIN_RECORD_LINES,
    _entry_pieces,
    _is_column_header_row,
    _looks_like_record,
    _norm,
    _record_lines,
    _record_rendered,
    _record_tokens,
    _value_is_datelike,
    _whole_record_rendered,
    m1_record_rendered,
    normalize_retired_code,
    segment_already_rendered,
    segment_held_by_fields,
    segments_cover_source,
    short_tab_part_rendered,
    t_recovery_lines,
    tab_aware_record_lines,
    token_pairs,
)
from unified_pipeline.stage6.resolution import (  # noqa: F401
    _get_cv_owner_name,
    _get_institution_location,
    _recover_institution_from_nearby_entries,
)
from unified_pipeline.stage6.sections import (  # noqa: F401
    AdministrativeActivitiesSection,
    AppendixSection,
    BibliographySection,
    BoardCertificationSection,
    ClinicalPracticeSection,
    EducationSection,
    HonorsSection,
    LeadershipSection,
    LicensureSection,
    MembershipsSection,
    MentoringSection,
    OtherEducationSection,
    PassthroughSection,
    PatentsSection,
    PersonalDataSection,
    PositionsSection,
    PostdocTrainingSection,
    PresentationsSection,
    ResearcherProfilesSection,
    ResearchSummarySection,
    ResearchSupportSection,
    ServiceSection,
    TeachingSection,
)
from unified_pipeline.stage6.sections.administrative_activities import _name_with_institution
from unified_pipeline.stage6.sections.appendix import (
    _TRUNCATION_MARKER as APPENDIX_TRUNCATION_MARKER,
)
from unified_pipeline.stage6.sections.appendix import (
    CODE_ORIGIN_ENTRY,
    CODE_ORIGIN_RECONSIDER,
    OwnerTokens,
    RecoveredLine,
    UnmappedEntry,
    _owner_signature_tokens,
    build_appendix_diversion_warnings,
    dated_clause_candidates,
    is_appendix_furniture,
    is_page_furniture,
    is_t_validation_recoded_m1,
    labelled_email,
    other_entry_line_tokens,
    reclassified_structural_reason,
    recovery_candidates,
    recovery_text,
    t_line_is_scaffolding,
)
from unified_pipeline.stage6.sections.memberships import MEMBERSHIPS_HEADING
from unified_pipeline.stage6.sections.mentoring import (
    annotate_outcome_mentees,
    mark_interrupted_mentee_headings,
    outcome_mentee_warnings,
)
from unified_pipeline.stage6.sections.passthrough import PASSTHROUGH_CODES
from unified_pipeline.stage6.sections.postdoc_training import POSTDOC_TRAINING_HEADING
from unified_pipeline.stage6.sections.presentations import _TALK_DATE_KEYS, _TALK_EVENT_KEYS
from unified_pipeline.stage6.sections.research_summary import _SUMMARY_METHOD_VERBATIM_M1
from unified_pipeline.stage6.sections.licensure import (
    credential_listed_as_licence,
    credential_reroute_warnings,
    line_without_number,
    record_line,
)
from unified_pipeline.stage6.sections.research_support import (
    close_open_award_ends,
    honor_listed_as_funding_warnings,
    is_honor_listed_as_funding,
)
from unified_pipeline.stage6.sections.service import (
    EXTRAMURAL_ORGANIZATION_FIELDS,
    GRANT_REVIEWING_CODE,
    is_p_grant_review,
)
from unified_pipeline.stage6.sorting import (  # noqa: F401
    element_idx_sort_key,
    extract_sort_date,
    sort_entries_reverse_chronological,
)
from unified_pipeline.stage_5c_teaching_formatter import TEACHING_CODES

# Keys observed in structured stage-4 `phone` values: cell, office, fax. Stage 4
# extracts with no schema, so the vocabulary is unbounded -- match on the key
# name, same as the address handling.








# Keys observed in structured stage-4 `address` values on the 2026-07-25 corpus:
# home_address, office_address, business_address. There is no convention — the
# LLM picks one — so match on all of them.






# A leading 3b taxonomy code (M2B, D1, S6, N3A …) that leaked into a rendered
# bullet — code letter + 1-2 digits + optional trailing letter, bracketed at the
# very start and followed by whitespace. Seen verbatim in output on the WCM-
# template CVs (issue #251): "• [M2B] Project title: …", "• [D1] Visiting Prof…".




# ---- geographic scope of an R / Q2 entry (#1579) ----
# The scopes an entry files under, and the answer when nothing settles it.
GEO_SCOPES = ('Regional', 'National', 'International')
GEO_SCOPE_DEFAULT = 'National'
# How much of the record's own text the named-reach step sees.
NAMED_REACH_TEXT_CHARS = 300

NAMED_REACH_SYSTEM_PROMPT = (
    "You read which reach an academic activity's own name states. Return only valid JSON.")
# Step one of the scope decision (#1579 item 4): a body or meeting that names
# its reach files there, wherever it met. National is the owner's own country
# and Regional the owner's own state; a talk's title, topic or audience, a
# company's name and a talk at the owner's own institution name no reach; and
# a line that names no reach answers "none", so the distance prompt below
# decides it exactly as before (YUYVIG A/Bs, 2026-10-08).
NAMED_REACH_PROMPT = """Does this academic activity name its own reach? Answer from the body or meeting that holds or hosts it, not from where it was held.

**CV Owner's Home State/Province and Country**: {owner_home}
**CV Owner's Institution(s)**: {owner_institutions}

**Activity Location/Organization**: {activity}
**Activity Text**: {text}

Only the hosting body or meeting counts. A talk's title, topic or audience is never the body (a talk on "international health" or to "national leaders" names no reach), and a company or product whose name contains "International" or "National" names no reach.

**Answer**:
- "International": an international or world body, or a meeting whose own name says International or World. Also any national association, society, college, agency or meeting of a country other than the owner's ({owner_country}).
- "National": a national association, society or college of the owner's own country ({owner_country}), or its national meeting; a federal agency of that country (NIH, NSF, FDA, CDC, VA, ...) or one of its panels, boards or study sections. Also a regional, state or chapter society of the owner's country whose area does not include the owner's state or province.
- "Regional": a body of the owner's own state or province ({owner_state}), or of a county, city or town in it; a regional society whose area includes the owner's state or province; a local school or community group in the owner's area.
- "none": anything else. That includes a government body of a different state or province from the owner's (or any state body when the owner's state is Unknown); a university, hospital, department, company or foundation; grand rounds, a seminar or a lecture at an institution, including any talk at the owner's own institution(s); and a line that names no body or meeting at all (e.g. "Board of Directors, 2008-2009", "Awards Committee").

Return ONLY a JSON object: {{"reach": "International" | "National" | "Regional" | "none"}}"""


class ScopeActivity(NamedTuple):
    """What the scope steps see of one R / Q2 record and its owner."""
    location: str                  # the record's organization, else its location, else its text
    text: str                      # the record's own text (`fan_out.record_text`)
    owner_institutions: list[str]  # "Institution, City, State" per owner affiliation
    metro_area: str
    owner_state: str
    owner_country: str


@dataclass
class RenderAnswers:
    """What the model answered while one CV rendered, by what it was asked.
    `run_stage6` takes one, so a caller that renders the same CV again (the
    automatic repair) reuses the first render's answers: no entry changes
    section because the model answered differently, and nothing is paid twice.
    Belongs to one run; never shared between CVs."""
    #: `_distance_scope`, keyed on (activity location, owner institutions).
    geographic_scope: dict[str, str] = field(default_factory=dict)
    #: `_named_reach`, keyed on (activity, its text, owner state, owner
    #: institutions) (#1579).
    named_reach: dict[tuple[str, ...], str | None] = field(default_factory=dict)
    #: `_reclassify_entry_segments`, keyed on (text, original code); None when
    #: the call failed or its reply was refused.
    segments: dict[tuple[str, str], list[tuple[str, str]] | None] = field(default_factory=dict)
    #: The activities whose scope steps failed, so that they stay where the
    #: default put them.
    failed_scopes: list[ScopeActivity] = field(default_factory=list)


# XML namespaces for Word documents
WORD_NAMESPACE = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
W14_NAMESPACE = 'http://schemas.microsoft.com/office/word/2010/wordml'
NSMAP = {
    'w': WORD_NAMESPACE,
    'w14': W14_NAMESPACE,
}


# Date format specifications per WCM template section
# Format codes: 'mm/yyyy', 'mm/yy', 'yyyy', 'mm/dd/yyyy'


# Month name -> month number, for the date parser below. Includes the common
# 3-4 letter abbreviations CVs use ("Aug", "Sept"). Distinct from _MONTH_NAMES
# further down, which is the reverse (number -> name) for range formatting.


def _is_bullet_paragraph(para: Paragraph) -> bool:
    """True for a bullet in either representation the renderer emits.

    Section K moved to real Word list paragraphs in #474, so a validator that
    tests for a literal "•" prefix stops seeing K at all -- and check 3
    below then reports no_visible_teaching_content on every CV. #483 (both
    passes) moved every emitter this module writes to the same real-list
    form, but a literal glyph can still arrive verbatim from the SOURCE docx
    (e.g. a table cell copied through unchanged -- see web240 in #483 R1's
    render-gate residue attribution), so both forms still have to count.
    """
    if para.text.strip().startswith('•'):
        return True
    pPr = para._p.pPr
    return pPr is not None and pPr.find(qn('w:numPr')) is not None


#: Punctuation a PII cut can leave dangling on the kept residual (#821 R2
#: F3 / #834): `pii_pass.py`'s `_cut_spans` removes exactly the withheld
#: SPAN `pii.py`'s `_pii_matches` found, which stops short of whichever
#: hard delimiter (`\n`, `\t`, `|`, `;`, or a run of whitespace --
#: `normalization/pii.py`'s own `_PII_FRAGMENT_SPLIT_RE`) used to separate
#: it from a kept neighbour: "Home Phone: 555-1234; Citizenship: US" ->
#: "; Citizenship: US" after the cut. `,` and `:` are deliberately absent
#: from this set -- they are ALLOWED PRECEDING punctuation for a label
#: match (`pii.py`'s `_boundary_ok`), not hard splits, so they never sit
#: alone at a residual's edge the way the four above do; stripping them
#: too would eat real content ("U.S." or a trailing "expires 2028:" left
#: as the last kept fragment).
_DANGLING_SEPARATOR_RE = re.compile(r'^[|;\s]+|[|;\s]+$')


def _strip_dangling_separators(text: str) -> str:
    """A PII cut's residual, its own leftover fragment-delimiter
    punctuation trimmed off both ends (#821 R2 F3 / #834; see
    `_DANGLING_SEPARATOR_RE`)."""
    return _DANGLING_SEPARATOR_RE.sub('', text)


def _pii_cut_left_a_bare_label(entry: Mapping[str, Any]) -> bool:
    """True when `run_pii_pass` cut a BARE LABEL off this entry and the
    label's own value is still sitting in the residual text, uncut and now
    unlabelled (#821 R2 F3 safety check; the corpus shape is a label and
    its value joined by a literal pipe).

    Every `WITHHOLD_POLICY` label row's span runs "from the opener's own
    start to the next hard delimiter" (`normalization/pii.py`'s
    `_label_spans`): a hard delimiter (`|`, a tab, 3+ spaces --
    `_PII_FRAGMENT_SPLIT_RE`) sitting directly after the label's colon --
    a "Home telephone: | <phone>" shape several A-coded orphan entries in
    this corpus use, one field per entry, label and value joined by " | "
    the way a two-cell table row is elsewhere in this pipeline -- stops the
    span AT the colon, so the phone number itself is never cut and survives
    as what looks like a safe residual; `_clean_inline_tabs` then drops the
    now-empty label cell entirely, leaving a bare, unlabelled protected
    value. Rendering the residual is refused whenever that happened -- the
    whole entry stays denied instead, the pre-#821-R2-F3 behavior.

    The verdict is the pass's own (`_pii_orphaned_value`, written by
    `_extend_bare_label_span`) rather than a re-read of the fragment
    strings, because by this point the strings cannot answer the question:
    "the cut fragment ends in a colon" is equally true of a label whose
    value was left behind and of a label that had NOTHING after it at all
    ("Citizenship: US\\nHome Address:" -- a template leftover, nothing
    protected, and refusing it cost the citizenship line, #821 R3 F-D).
    Only the pass still holds the text on both sides of the cut."""
    return bool(entry.get('_pii_orphaned_value'))













# Paths - Use the official WCM template
TEMPLATE_PATH = Path(__file__).parent.parent.parent / "key_files" / "wcm_cv_template_faculty_october_2022_final.docx"
OUTPUT_DIR = Path(__file__).parent / "outputs" / "stage_6_wcm_documents"
# Where sample source CVs live, for the generate() fallback that locates an
# original docx when the caller didn't pass one. Both drivers now pass
# original_doc_path (#550), as do scripts/render_gate.py --source-dir and
# stage 6's own tests, so this guess is only for a direct generate() call
# without one. (The web driver's _copy_to_pipeline_input drops each upload
# into this same directory under the run's uid, which is why the fallback
# fired on the web path even before it was wired explicitly.)
SAMPLE_CV_DIR = Path(__file__).parent.parent.parent / "data" / "sample_cvs" / "word"

# Fallback template paths
FALLBACK_TEMPLATES = (
    Path(__file__).parent / "cv_parser" / "cv_template_wcm.docx",
    Path(__file__).parent.parent.parent / "business" / "examples" / "template" / "wcm_cv_template_faculty_october_2022_final.docx",
)




# Taxonomy code to WCM section mapping
TAXONOMY_TO_SECTION = MappingProxyType({
    # Personal Data
    'A': 'personal_data',

    # Education
    'B1': 'education',
    'B2': 'education',
    'C': 'postdoc_training',

    # Positions
    'D1': 'academic_appointments',
    'D2': 'hospital_appointments',
    'D3': 'other_positions',

    # Licensure
    'F1': 'licensure',
    'F2': 'board_certification',

    # Honors
    'H': 'honors',

    # Memberships
    'I': 'memberships',

    # Teaching
    'K1': 'teaching',
    'K2': 'teaching',
    'K3': 'teaching_leadership',
    'K4': 'cme',
    'K5': 'community_education',

    # Research
    'M1': 'research_activities',
    'M2A': 'current_grants',
    'M2B': 'completed_grants',
    'M2C': 'pending_grants',
    'M2D': 'patents',
    # NOTE: M4 clinical trial codes removed - clinical trials file as M2A (no end date) or M2B (ended) (#291)

    # Mentoring
    'N1': 'mentoring_leadership',
    'N2': 'training_grants',
    'N3A': 'current_mentees',
    'N3B': 'past_mentees',

    # Service
    'O': 'institutional_leadership',
    'P': 'committees',
    'Q1': 'editorial',
    'Q2': 'reviewer',
    'Q3': 'extramural_committees',
    'Q4': 'professional_service',

    # Presentations
    'R': 'invited_presentations',

    # Bibliography
    'S0': 'researcher_profile',
    'S1': 'peer_reviewed',
    'S2': 'reviews_editorials',
    'S3': 'books',
    'S4': 'book_chapters',
    'S5': 'technical_reports',
    'S6': 'case_reports',
    'S7': 'in_review',
    'S8': 'abstracts',
    'S9': 'other_media',

    # Misc
    'T': 'miscellaneous',
})


# Taxonomy codes `generate()` treats as routed to a specific section, as
# opposed to falling through to the T. Appendix catch-all. Distinct from
# TAXONOMY_TO_SECTION above (which nominally covers 'T' too, for display/
# lookup purposes elsewhere) -- this is specifically the dispatch decision
# "did this code's entries already get placed by one of the _fill_* calls
# above". Hoisted from a local inside generate() so run_doctor's coverage
# lint (#529) can check real classification output against the exact same
# set generate() uses, instead of hand-maintaining a second copy that WILL
# drift from it.
RENDER_ROUTED_CODES = frozenset({
    'A',   # Personal Data (email, phone - but unused A entries go to appendix)
    'S0',  # Researcher Profiles section
    'B1',  # Education - Academic Degrees
    'B2',  # Education - Other Educational Experiences
    'C', 'C1', 'C2', 'C3',  # Postdoctoral Training (C generic; C1 postdoc
                            # research, C2 residency, C3 fellowship -- #573)
    'D1', 'D2', 'D3',  # Professional Positions
    'F1', 'F2',  # Licensure and Board Certification
    'H',   # Honors and Awards
    'I',   # Professional Memberships
    'K1', 'K2', 'K3', 'K4', 'K5',  # Teaching Activities
    'L1', 'L2', 'L3',  # Clinical Practice, Innovation, Leadership
    'M1',  # Research Summary (from Stage 4.5) -- see the conditional discard
           # in generate(): only routed when the summary actually rendered.
    'M2A', 'M2B', 'M2C',  # Research Support (grants and clinical trials)
    'M2D',  # Patents & Innovations
    'N1',  # Mentoring - Leadership and mentoring in programs (#529)
    'N2',  # Mentoring - Institutional Training Grants and Mentored Trainee
           # Grants (#529)
    'N3A', 'N3B',  # Mentoring (current/past mentees)
    'N4',  # Mentoring - outcome narrative lines; `_fill_mentoring` renders
           # them under the MENTORING header, so they must not also reach
           # the Appendix (#587)
    'O',   # Institutional Leadership
    'P',   # Administrative Committees
    'Q1', 'Q2', 'Q3', 'Q4', 'Q4A', 'Q4B', 'Q4C', 'Q4D',  # Service Activities
    'R',   # Invited Presentations
    'S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8', 'S9',  # Bibliography
    # NOTE: T is intentionally NOT here - T entries go to Appendix
})

# Position/training codes represent career-progression stages that share most
# words but differ in rank -- `_group_and_dedup_entries` uses date-aware dedup
# for them, merging only entries whose date ranges overlap or match. A
# taxonomy fact, not a setting (§7.2: no new configuration mechanism).
# Courses (K1), other teaching (K4) and talks (R) are given again on other
# dates under the same title, so a different date is a different record there
# too (#666, EBYSBC KDAZOM-03, DPEHSZ-01).
_DATE_AWARE_DEDUP_CODES = frozenset({'D1', 'D2', 'D3', 'C', 'B1', 'K1', 'K4', 'R'})

# #1205: the heading a sub-point code's section span starts at, for a code
# `_get_wcm_section_header` names none for: the one its writer looks up.
# Read by `_subpoint_section_spans` only. `_insert_reconsidered_segment` (the
# reconsider pass and the #221 recovery) reads that lookup too, and a C or I
# mapping there would move a recovered record out of the Appendix into the
# section, a recovery change this pass does not make: over the 102 farm
# renders it made 0 C calls, and 11 I calls, every one the #221 recovery's
# sending an I record to the Appendix.
_SUBPOINT_SECTION_HEADERS = MappingProxyType(
    {**{code: POSTDOC_TRAINING_HEADING for code in supplementary.POSTDOCTORAL_CODES},
     **{code: MEMBERSHIPS_HEADING for code in supplementary.MEMBERSHIP_CODES}})

# Codes routed by the entry's own publication status, not by the heading it
# sits under: a submitted / in-review / in-preparation manuscript (S7) belongs
# in "In review" wherever the author listed it. A hierarchy mismatch never
# reroutes one of these -- status beats heading (#946: two submitted chapters
# under "Book Chapters" rendered under "Books").
_STATUS_ROUTED_CODES = frozenset({'S7'})

# (assigned, target) same-family pairs a hierarchy mismatch never reroutes:
# the target code's own `common_confusions` in core/taxonomy_v7.json names
# exactly this mistake ("CME ... misclassified as K1 instead of K4" on K1), so
# the heading is the weaker signal there (#946 item 3). A taxonomy fact; the
# test file pins each pair to its taxonomy_v7 text.
_TAXONOMY_WARNED_CONFUSIONS = frozenset({
    ('D3', 'D1'), ('K1', 'K4'), ('K4', 'K1'), ('K5', 'K4'),
    ('Q1', 'Q2'), ('Q2', 'Q3'), ('S1', 'S8'), ('S2', 'S1'),
})


def rendered_extraction_coverage(entry: Mapping[str, Any]) -> UnextractedContentReport | None:
    """The entry's stage-4 coverage, counting only the records stage 6 renders.

    Stage 4 measures a multi-record entry over every record it kept under
    `STAGE4_RECORDS_KEY` (#1265). Fan-out removes that key from every child it
    renders, so an entry that still carries it after fan-out had its records
    declined (a T entry has no fan-out renderer at all), and only its own
    fields render. Crediting the declined records read a lost 18K-character
    entry as 92% covered and kept it out of the low-coverage overflow (#1299).
    Run on a stage-4 entry, call `fan_out_multi_record_entries` first.
    """
    coverage = entry.get('extraction_coverage')
    fields = entry.get('extracted_fields')
    if not isinstance(coverage, dict) or not isinstance(fields, Mapping) \
            or STAGE4_RECORDS_KEY not in fields:
        return coverage if isinstance(coverage, dict) else None
    own = {key: value for key, value in fields.items() if key != STAGE4_RECORDS_KEY}
    return calculate_unextracted_content(str(entry.get('text') or ''), own)


# Low-coverage content overflow (`_add_entry_comments`): an entry whose render
# kept too little of its text is re-emitted in full. K/L entries support bullet
# text and qualify more readily; other codes' table rows summarise adequately
# even at 20-40% coverage, so they qualify only when very low and very long.
LOW_COVERAGE_COMMENT_PCT = 70
OVERFLOW_KL_MAX_COVERAGE_PCT = 50
OVERFLOW_KL_MIN_CHARS = 300
OVERFLOW_OTHER_MAX_COVERAGE_PCT = 15
OVERFLOW_OTHER_MIN_CHARS = 1000
# M1 (Research Activities) never takes the overflow either. The research summary
# or `_m1_appendix_entries` decides where an M1 entry goes, so its text belongs in
# the summary or whole in the Appendix. The reconsider pass would split it and
# route its sentences as bullets under unrelated headings (#1572 WWRSAL-03: entry
# 64 under Academic Appointments, Current Funding, Leadership and Clinical
# Innovations, with its Appendix line cut mid-word).
_NO_OVERFLOW_CODE = 'M1'
# Sections whose entries carry no template bullet (#1943, WCM reviewers): K
# Educational Contributions and L Clinical Practice, Innovation and Leadership.
# Each of their entries is one entry bullet instead (#2019, `_insert_entry`),
# which their own writers write; the recovery and overflow writers read this.
UNBULLETED_CODE_PREFIXES = ('K', 'L')


def _renders_unbulleted(taxonomy_code: str) -> bool:
    """Whether an entry of `taxonomy_code` is written without a bullet."""
    return taxonomy_code.startswith(UNBULLETED_CODE_PREFIXES)


def _has_formatted_text(entry: Mapping[str, Any]) -> bool:
    """Whether stage 5c already formatted the entry's full text."""
    fields = entry.get('extracted_fields') or {}
    return bool(fields.get('formatted_text')
                or fields.get('formatting_source') == 'stage_5c_llm')


def is_overflow_candidate(entry: Mapping[str, Any]) -> bool:
    """Whether an entry's coverage and length send it to the content overflow,
    before the check that its paragraphs already show most of its text.

    K and S entries never qualify (free-form teaching text; bibliography uses
    enrichment), nor does M1 (`_NO_OVERFLOW_CODE`), nor one stage 5c formatted. A coverage of 0 or None reads
    as unknown and does not qualify. The Appendix also reads this: an entry
    that qualifies is re-split by the reconsider pass, so its Appendix line
    stays a capped pointer; every other Appendix line renders whole (#1230,
    #1555).
    """
    code = str(entry.get('taxonomy_code') or '')
    if code.startswith(('K', 'S')) or code == _NO_OVERFLOW_CODE or _has_formatted_text(entry):
        return False
    coverage = rendered_extraction_coverage(entry) or {}
    pct = coverage.get('extraction_coverage_percent', 100)
    if not pct or pct >= LOW_COVERAGE_COMMENT_PCT:
        return False
    length = len(entry.get('text', ''))
    if code.startswith('L'):
        return pct < OVERFLOW_KL_MAX_COVERAGE_PCT and length > OVERFLOW_KL_MIN_CHARS
    return pct < OVERFLOW_OTHER_MAX_COVERAGE_PCT and length > OVERFLOW_OTHER_MIN_CHARS


_KEEP_SENTINEL = 'KEEP'
_TAXONOMY_PATH = Path(__file__).parent / "core" / "taxonomy_v7.json"


# Leading markdown list / quote / heading / emphasis markers on a reply line.
_MD_LINE_PREFIX = re.compile(r'^(?:[\s>#*_\-\u2022]+|\d+[.)]\s+)+')


@functools.cache
def _taxonomy_codes() -> frozenset[str]:
    """Every code in core/taxonomy_v7.json. A reclassification reply may only
    name one of these (or KEEP); a shape regex let 'ALL' and 'NOTE' through
    (#264)."""
    with open(_TAXONOMY_PATH, encoding="utf-8") as f:
        return frozenset(entry['code'] for entry in json.load(f)['codes'])


def parse_reclassified_segments(
        result_text: str, original_code: str) -> list[tuple[str, str | None]] | None:
    """Parse `_reclassify_entry_segments`' "CODE: text" lines.

    Returns [(segment_text, code)], or None when no line is usable. Only a
    colon-bearing line that opens with a real taxonomy code or KEEP becomes a
    segment; any other line is model commentary (a "Here is the analysis:"
    preamble, "**Rationale:**" bullets, "> **Note:** ..."), and folding it in
    as a segment renders it as a faculty-visible bullet (#264). Such lines are
    dropped one by one, not the whole reply: live replies routinely carry a
    preamble around valid code lines, and refusing them sent the entry back
    to the appendix. A reply with no valid line returns None, so the caller
    keeps the original entry text (fail closed).
    """
    segments: list[tuple[str, str | None]] = []
    for line in result_text.strip().split('\n'):
        line = line.strip()
        if not line or ':' not in line:
            continue
        code, segment_text = (part.strip() for part in line.split(':', 1))
        # A markdown list/emphasis wrapper around a real code ('- K2: ...',
        # '**K2:** ...', '1. K2: ...') is still a code line, not commentary.
        code = _MD_LINE_PREFIX.sub('', code).rstrip('*_ ').upper()
        segment_text = segment_text.lstrip('*_ ')
        if code != _KEEP_SENTINEL and code not in _taxonomy_codes():
            logger.warning(
                "Stage 6 reclassification reply: dropped non-code line "
                "with prefix %r", code[:40])
            continue
        if segment_text and len(segment_text) > 10:
            # KEEP means "correct as originally coded" -- resolve to the
            # original code so the caller can route it home instead of
            # dumping it in the appendix (#209).
            resolved = (original_code if original_code != '?' else None) if code == _KEEP_SENTINEL else code
            segments.append((segment_text, resolved))
    return segments or None


def _vouch_for_lines(lines: list[str], haystack: str, t_line_token_sets: list[set],
                     line_token_sets: list[set], line_value_sets: list[frozenset[int]]) -> str:
    """Count recovered `lines` as rendered, so a near-identical variant in
    another pre-dedup entry (trailing period, 'Sep' vs 'Sept') is verified
    rendered instead of inserted a second time. Returns the new haystack."""
    for line in lines:
        haystack += "\x00" + _squash(line)
        t_line_token_sets.append(_record_tokens(line))
        line_token_sets.append(set(_RENDER_TOKEN_RE.findall(_norm(line))))
        line_value_sets.append(render_check.distinguishing_values(line))
    return haystack


def _vouch_for_tab_parts(parts: list[str], t_line_token_sets: list[set],
                         part_token_sets: list[set]) -> None:
    """Count recovered tab `parts` as rendered, DATE-AWARE (#1243): a part
    vouches for a later line only when that line's letter tokens AND number
    runs all sit in it (`T_RECORD_OVERLAP`), so an identical part in a
    duplicate entry is still verified rendered but a sibling that shares the
    vocabulary and differs in its years is not. Unlike `_vouch_for_lines` the
    part stays out of the haystack: `_record_rendered` looks up the dateless
    head of a line there verbatim, which would let a sibling through."""
    for part in parts:
        tokens = _record_tokens(part)
        t_line_token_sets.append(tokens)
        part_token_sets.append(tokens)


def _tab_part_recovered(line: str, part_token_sets: list[set]) -> bool:
    """Whether every token (letters and number runs) of a tab `line` sits in
    one tab part recovered earlier (#1243)."""
    tokens = _record_tokens(line)
    return bool(tokens) and any(
        len(tokens & held) / len(tokens) >= T_RECORD_OVERLAP for held in part_token_sets)


class RecoveryView(NamedTuple):
    """The document as the #221 recovery checks a record line against it:
    its lines squashed and joined (`haystack`), each line's letter tokens
    and `distinguishing_values` (#2055), and the `_record_tokens` of each line the Appendix cap left whole and of
    each it cut (#1230). The recovery adds each line it re-emits
    (`_vouch_for_lines`, `_vouch_for_tab_parts`)."""
    haystack: str
    line_token_sets: list[set]
    line_value_sets: list[frozenset[int]]
    t_line_token_sets: list[set]
    t_cut_token_sets: list[set]


def _recovery_view(out_lines: list[str], entries_by_code: dict[str, list[dict]]) -> RecoveryView:
    """`RecoveryView` over the document's rendered lines."""
    # A line the Appendix cap cut may have lost the tail of its record
    # (#1230): it vouches only for a line it carries in full. A T entry can
    # repeat a table whose rows are also entries of their own that render
    # (#1230): a line such a row carries in full is not lost, however the
    # render reformatted it.
    return RecoveryView(
        "\x00".join(_squash(line) for line in out_lines),
        [set(_RENDER_TOKEN_RE.findall(_norm(line))) for line in out_lines],
        [render_check.distinguishing_values(line) for line in out_lines],
        [_record_tokens(line) for line in out_lines
         if not line.endswith(APPENDIX_TRUNCATION_MARKER)],
        [_record_tokens(line) for line in out_lines if line.endswith(APPENDIX_TRUNCATION_MARKER)]
        + other_entry_line_tokens(entries_by_code))


class EntryRecords(NamedTuple):
    """The record lines the #221 recovery looks for in one entry
    (`recovery_candidates`), with what it reads them by: the entry's
    fields, the tab parts it splits a line into (`tab_record_segments`)
    and the dated clauses it splits a line or part into
    (`dated_clause_candidates`, read as tab parts are), each line's sibling
    rows and twins (#1230, #1956), the dated clauses on their own, and the
    clause the entry's extracted record stands for
    (`render_check.extracted_clause`, #1243)."""
    lines: list[str]
    fields: dict
    tab_parts: set[str]
    siblings: dict[str, list[set[str]]]
    twins: dict[str, list[str]]
    clauses: frozenset[str]
    extracted_clause: str | None


def _entry_records(code: str, entry: dict) -> EntryRecords | None:
    """`EntryRecords` of `entry`, or None when it is not a fused
    multi-record entry."""
    records = recovery_candidates(code, entry)
    if not records:
        return None
    tab_parts = {part for text_line in recovery_text(entry).split('\n')
                 for part in tab_record_segments(text_line)}
    clauses = dated_clause_candidates(code, entry)
    tab_parts.update(clauses)
    fields = entry.get('extracted_fields') or {}
    return EntryRecords(records, fields, tab_parts,
                        render_check.record_siblings(records), render_check.record_twins(records),
                        frozenset(clauses), render_check.extracted_clause(clauses, fields))


def _record_line_lost(line: str, code: str, entry: dict, records: EntryRecords,
                      view: RecoveryView) -> bool:
    """Whether the #221 recovery reads `line`, one of `entry`'s `records`,
    as lost from the document `view` reads: verifiably absent, and none of
    the lines it never re-emits (a tab part stage 4 extracted, the record
    its fields rendered, a column-header row, template or boilerplate text).
    What it has re-emitted so far is the caller's to check
    (`_tab_part_recovered`), and so is a sub-point
    (`supplementary.held_by_subpoint`)."""
    if code == 'T' and t_line_is_scaffolding(line, entry):
        return False
    if line == records.extracted_clause:
        return False  # the clause the record stage 4 extracted renders as its row (#1243)
    if code == 'T':
        rendered = _whole_record_rendered(
            line, view.haystack, view.t_line_token_sets, view.t_cut_token_sets)
    else:
        rendered = render_check.sibling_record_rendered(
            line, records.siblings.get(line), view.haystack, view.line_token_sets,
            view.t_line_token_sets, records.twins.get(line), view.line_value_sets)
    # A mentee's tab parts are details of the one mentee its fields hold (#1243).
    one_record = code in _MENTEE_CODES
    if rendered is None and line in records.tab_parts:
        # Too few words for the overlap test (#1243).
        rendered = short_tab_part_rendered(line, records.fields, view.t_line_token_sets,
                                           one_record=one_record)
    if rendered is not False:
        # Rendered (possibly reformatted), or too short to verify either
        # way — never re-insert.
        return False
    if line in records.tab_parts and segment_held_by_fields(line, records.fields,
                                                            one_record=one_record):
        return False  # a tab part of the record stage 4 extracted (#1243)
    if line in records.clauses and render_check.noted_clause_rendered(line, view.haystack):
        return False  # a clause whose record renders beside its note (#1243)
    if segment_already_rendered(line, records.fields):
        # The record that DID render from extracted fields: a grant table
        # splits its tokens across label/value rows, so the token check
        # alone can miss it (#209).
        return False
    if (not re.search(r'\d', line)
            and line.count('\t') + line.count('|') >= 2
            and _is_column_header_row(line)):
        # Multi-column rows with no year/number payload AND majority
        # column-label words are tabular header rows ("State/Country
        # License Number  Status ...") satisfying the tab-record heuristic —
        # not CV records. A dateless multi-cell row of real content
        # (committee membership: "Member | Committee on X | Organization
        # Y") is still recovered.
        return False
    return not (is_template_instruction(line) or is_source_boilerplate(line))


def _record_line_verdicts(view: RecoveryView, code: str,
                          entry: dict) -> list[supplementary.RecordLine]:
    """`supplementary.plan_subpoints`' `record_lines` (#1205): each record
    line the #221 recovery looks for in `entry`, with whether it reads the
    line as lost from the document `view` reads, before any sub-point is
    written, and whether the line is a record of its own beside the
    entry's (`supplementary.is_sub_record`).

    The dated clauses are left out (#1243): a sub-point offers a fragment
    whole, and one that holds a clause the recovery re-emits would be held
    back with the rest of its text, which then prints nowhere. The planner
    offers such a fragment as before, and the recovery re-emits no clause
    a written sub-point holds (`_recovers_beside_subpoints`)."""
    records = _entry_records(code, entry)
    if records is None:
        return []
    lines = [line for line in records.lines if line not in records.clauses]
    if len(lines) < UNRENDERED_MIN_RECORD_LINES:
        return []
    return [supplementary.RecordLine(line, _record_line_lost(line, code, entry, records, view),
                                     supplementary.is_sub_record(line, records.tab_parts, entry))
            for line in lines]


def _recovers_beside_subpoints(line: str, entry: dict, records: EntryRecords,
                               subpoint_prose: Collection[str]) -> bool:
    """Whether the #221 recovery re-emits `line`, a record line of `entry` it
    reads as lost, beside the sub-points written (#1205): a record of its
    own (`supplementary.is_sub_record`), whose fragment the planner held
    back for it, or a line no written sub-point's prose holds
    (`supplementary.held_by_subpoint`). A dated clause is never held back
    (`_record_line_verdicts`), so only the second applies to it (#1243)."""
    sub_record = line not in records.clauses and supplementary.is_sub_record(line, records.tab_parts, entry)
    return sub_record or not supplementary.held_by_subpoint(line, subpoint_prose)


def _pick_mismatch_target(expected_codes: list[str]) -> str | None:
    """The one code a hierarchy mismatch should reroute to, or None to skip.

    The most specific (longest) expected code, provided every code tied at
    that length lands in the same WCM section; otherwise the heading does not
    say which section it means, and the classifier's own code stands. Before
    #946 `max(key=len)` took whichever tied code stage 3b's set happened to
    list first ("Book Chapters" -> ['S3', 'S4'] -> Books). `min()` of the
    tied codes, so the result never depends on `expected_codes` order."""
    longest = max(len(code) for code in expected_codes)
    candidates = [code for code in expected_codes if len(code) == longest]
    if len({TAXONOMY_TO_SECTION.get(code) for code in candidates}) > 1:
        return None
    return min(candidates)


# The M1 fields that hold research-statement prose (field_schemas_v1.1.json M1:
# `narrative`, and the optional `description` and `research_area`). Any other
# populated field -- a date, a title, a role, an institution -- marks a record
# rather than prose a summary can restate (AUTOPSY-EBYSBC-batch-2026-10-02 E27).
_M1_PROSE_FIELDS = frozenset({'narrative', 'description', 'research_area'})


def _summary_paraphrases_m1(mapped_codes: set[str], research_summary_data: dict | None) -> bool:
    """True when the research summary rendered and is not the M1 text verbatim,
    so M1 entries reach the page only through its paraphrase. False when M1 is
    already unmapped -- every M1 entry then reaches the Appendix through
    `generate()`'s unmapped-code loop -- or when the summary is the M1 text verbatim."""
    if 'M1' not in mapped_codes:
        return False
    summary_info = (research_summary_data or {}).get('research_summary') or {}
    return summary_info.get('generation_method') != _SUMMARY_METHOD_VERBATIM_M1


# A credit line naming who ran the work -- "Investigators: ...", "(co-investigator)",
# "My role: ...", "Mentor: ...", "Study Title: ..." -- marks a project record even
# when stage 4 filed every word of it under `narrative` (#1572: LTTYWI's projects).
_M1_CREDIT_LABEL_RE = re.compile(
    r'\b(?:co-?)?investigators?\s*:|\((?:co-?)?investigator\)|\bmentors?\s*:'
    r'|\brole\s*:|\bstudy title\s*:|\bPI\s*:', re.IGNORECASE)


def _m1_fields_hold_record(fields: Mapping[str, Any]) -> bool:
    """True when *fields* populate a field outside `_M1_PROSE_FIELDS`. The
    `STAGE4_RECORDS_KEY` list is not a field: each record in it is judged the
    same way. #1572 LPPQAJ-03: two prose entries split into narrative-only
    records counted as records through that key, and the whole heading --
    the owner's lead research interest with it -- went to the Appendix."""
    for key, value in fields.items():
        if key == STAGE4_RECORDS_KEY:
            if isinstance(value, list) and any(
                    _m1_fields_hold_record(record) for record in value if isinstance(record, Mapping)):
                return True
        elif value and key not in _M1_PROSE_FIELDS:
            return True
    return False


def _is_m1_record(entry: Mapping[str, Any]) -> bool:
    """True when an M1 entry is a record (a position, a project) rather than
    research-statement prose: stage 4 extracted a populated field outside
    `_M1_PROSE_FIELDS` (`_m1_fields_hold_record`; E27: CMTQDR 122, XWNZWW 184),
    or its text carries a credit line (`_M1_CREDIT_LABEL_RE`)."""
    return (_m1_fields_hold_record(entry.get('extracted_fields') or {})
            or bool(_M1_CREDIT_LABEL_RE.search(str(entry.get('text') or ''))))


def _m1_record_ids(m1_entries: list[dict]) -> set[int]:
    """`id()` of every M1 entry that is a record: one `_is_m1_record` accepts,
    and every other entry under the same heading, as an item of that record
    list (#1572). Stage 4 often extracts dates from some items of a list and
    nothing but `narrative` from the rest: ECXGAT's 22 virus isolates, of which
    4 carried a date, and LTTYWI's numbered research projects. An entry with no
    heading is judged on its own."""
    records = [entry for entry in m1_entries if _is_m1_record(entry)]
    record_headings = {tuple(entry.get('hierarchy') or ()) for entry in records}
    return ({id(entry) for entry in records}
            | {id(entry) for entry in m1_entries
               if entry.get('hierarchy') and tuple(entry['hierarchy']) in record_headings})


def _paragraph_text(paragraph: Paragraph, include_tracked_insertions: bool) -> str:
    """`paragraph.text`, or with *include_tracked_insertions* the runs inside a
    w:ins too, in document order. python-docx reads only a paragraph's direct
    runs and hyperlinks, so it skips the tracked insertions stage 6 writes the
    research summary and enriched citations as."""
    if not include_tracked_insertions:
        return paragraph.text
    return "".join(element.text for element in paragraph._p.xpath("w:r | w:hyperlink | w:ins/w:r"))


# Rendered fields that nearly every record family carries -- when, where, in
# what capacity -- so holding one says nothing about whether a record is the
# target code's kind. A K1 course has a `role`, a K5 talk a `location`, and
# both are rendered by R; without this set either one would pass as fitting
# R. Read against `_RENDERED_FIELDS`, so a field outside it is never an anchor.
_REROUTE_GENERIC_FIELDS = frozenset({
    'date', 'start_date', 'end_date', 'year', 'location', 'role', 'notes', 'status',
})

# Targets whose renderer is filled by fields narrower than "any rendered,
# non-generic one". Each lists anchor groups; a record fits only when it fills
# a field of EVERY group. A grant table renders a `title`, but so does nearly
# every publication, position and talk; a grant is named by its funder or
# award number. BMAMWE idx 932: a commentary (S2, title only) rerouted to M2C
# rendered an otherwise empty Pending Funding table. The rest are EBYSBC class
# E18, accepted reroutes that still misplaced the record:
# - B1 is a degree. ZCTARO idx 506/518: two trainees (N3A, `institution`, no
#   degree) rendered as the owner's Academic Degrees rows.
# - A position is an institution (D3: organization) AND a title. Only the
#   A/D1/D2/D3 stage-4 schemas name both, so a title held alone is a paper's
#   or a talk's: ZGBCIT idx 117, a webinar (S8, title only), rendered as a
#   bare Academic Appointments row. No other code's record in the 63-run
#   EBYSBC farm fills both.
# - Q1 is a leadership role in an organization. EOSAFF idx 39: an affiliation
#   (I, its role in `membership_type`, which Q1 does not write) rendered as an
#   extramural leadership row with no role.
_GRANT_ANCHOR_FIELDS = frozenset({'agency', 'grant_number'})
_POSITION_TITLE_FIELDS = frozenset({'title'})
_REROUTE_ANCHOR_OVERRIDES: Mapping[str, tuple[frozenset[str], ...]] = MappingProxyType({
    'M2A': (_GRANT_ANCHOR_FIELDS,), 'M2B': (_GRANT_ANCHOR_FIELDS,), 'M2C': (_GRANT_ANCHOR_FIELDS,),
    'B1': (frozenset({'degree'}),),
    'D1': (frozenset({'institution'}), _POSITION_TITLE_FIELDS),
    'D2': (frozenset({'institution'}), _POSITION_TITLE_FIELDS),
    'D3': (frozenset({'organization'}), _POSITION_TITLE_FIELDS),
    'Q1': (frozenset({'organization'}), frozenset({'role'})),
})

# Mentee codes describe someone the CV owner trained; the owner-record
# families (B education, C training, D positions) render rows about the owner
# himself. No heading turns one into the other, whatever fields the record
# holds (ZCTARO idx 506/518 above, EBYSBC class E18).
_MENTEE_CODES = frozenset({'N3', 'N3A', 'N3B'})
_OWNER_RECORD_FAMILIES = frozenset({'B', 'C', 'D'})

# (assigned, target) same-family pairs a hierarchy mismatch does not reroute
# when the record fills one of the listed fields: they make it the assigned
# code's kind, and the target's renderer writes none of them. HTNNHG idx
# 159/166: two chapters (S4, with book title, editors and publisher) under a
# peer-reviewed heading rendered as research articles (EBYSBC class E18).
_SAME_FAMILY_KIND_FIELDS: Mapping[tuple[str, str], frozenset[str]] = MappingProxyType({
    ('S4', 'S1'): frozenset({'book_title', 'editors', 'publisher'}),
})

# (assigned, target) cross-family pairs a low-confidence hierarchy mismatch
# does not reroute when the record fills one of the listed fields, for the
# reason above. The target renders the entry's text, so
# `_fields_lost_in_reroute` sees no loss, but a record that names a committee
# is a committee row, never clinical teaching (#1428, SIYORB 462: a P row
# under a mentoring heading). A membership or a fieldless entry still goes to
# a text-rendered target as before.
_CROSS_FAMILY_KIND_FIELDS: Mapping[tuple[str, str], frozenset[str]] = MappingProxyType({
    ('P', 'K2'): frozenset({'committee_name'}),
})

# (assigned, target) cross-family pairs a hierarchy mismatch does not reroute
# unless the entry gives the owner a teaching part
# (`names_teaching_or_authorship_role`). A "Continuing Education" heading
# expects K4, but lists what the owner attended as often as what he taught:
# NECRGC MQLKPQ 29, an attended program correctly coded B2, rendered under
# "Continuing education ... as teacher" (#1691).
_TEACHING_ROLE_REQUIRED_PAIRS = frozenset({('B2', 'K4')})

# Fields a target's renderer also reads under another schema's name
# (`_RENDERED_FIELDS` is probed with the target's own schema only): R takes a
# talk's date from `year` or `start_date`, Q1 its organization from a
# `journal_name` or `program_name`. A rerouted record keeps these. R also
# takes an S8 abstract's meeting from `conference_name` (#1570).
_RENDERED_FIELD_ALIASES: Mapping[str, frozenset[str]] = MappingProxyType({
    'R': frozenset((*_TALK_DATE_KEYS, *_TALK_EVENT_KEYS)),
    'Q1': frozenset(EXTRAMURAL_ORGANIZATION_FIELDS),
})
# Fields a target states without writing them: R lists the owner's own talks,
# so its table has no author column, and an abstract moved there under an
# invited-talks heading loses nothing it would show (MQSUIC 433, EBYSBC farm).
_REROUTE_IMPLIED_FIELDS: Mapping[str, frozenset[str]] = MappingProxyType({
    'R': frozenset({'authors'}),
})

# The section whose rows are memberships, and the role value it already
# states: a Q1/Q2 row moved there loses its `role` (I writes
# `membership_type`), which costs nothing when the role is just "Member".
MEMBERSHIP_CODE = 'I'
_PLAIN_MEMBER_ROLE_RE = re.compile(r'\s*members?\s*', re.IGNORECASE)

# Outcomes of a hierarchy-mismatch reroute, one render-warnings record each
# (per assigned -> target pair). A refusal keeps the classifier's code.
REROUTE_ACCEPTED_SAME_FAMILY = 'accepted_same_family'
REROUTE_ACCEPTED_CROSS_FAMILY = 'accepted_cross_family'
REROUTE_REFUSED_FIELDS = 'refused_fields_do_not_fit'
REROUTE_REFUSED_MENTEE = 'refused_mentee_to_owner_record'
REROUTE_REFUSED_FIELDS_LOST = 'refused_fields_would_be_dropped'
REROUTE_REFUSED_HEADING = 'refused_heading_names_assigned_code'
REROUTE_REFUSED_NO_TEACHING_ROLE = 'refused_no_teaching_role'

# Render-warnings `check` value for every reroute record, and each outcome's
# severity: an accepted cross-family move is a low-confidence guess that moved
# content between sections, so it reaches the doctor as WARN.
REROUTE_CHECK = 'hierarchy_mismatch_reroute'
_REROUTE_SEVERITY = MappingProxyType({
    REROUTE_ACCEPTED_SAME_FAMILY: 'INFO',
    REROUTE_ACCEPTED_CROSS_FAMILY: 'WARN',
    REROUTE_REFUSED_FIELDS: 'INFO',
    REROUTE_REFUSED_MENTEE: 'INFO',
    REROUTE_REFUSED_FIELDS_LOST: 'INFO',
    REROUTE_REFUSED_HEADING: 'INFO',
    REROUTE_REFUSED_NO_TEACHING_ROLE: 'INFO',
})


class RerouteDecision(NamedTuple):
    """One hierarchy-mismatch reroute stage 6 applied or refused."""
    element_idx_start: object
    assigned_code: str
    target_code: str
    outcome: str


def _is_blank_value(value: object) -> bool:
    """None, an empty dict, or a string that is only whitespace (a list is
    read item by item by `_filled_field_names`)."""
    if isinstance(value, str):
        return not value.strip()
    return value is None or value == {}


def _filled_field_names(entry: Mapping[str, Any]) -> frozenset[str]:
    """Names of the entry's non-blank stage-4 fields, including those of any
    record dicts it still holds in a list (a list fan-out declined)."""
    fields = entry.get('extracted_fields')
    if not isinstance(fields, Mapping):
        return frozenset()
    names: set[str] = set()
    for key, value in fields.items():
        if isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping):
                    names |= _filled_field_names({'extracted_fields': item})
        elif not _is_blank_value(value):
            names.add(key)
    return frozenset(names)


def _fields_fit_reroute_target(entry: Mapping[str, Any], target_code: str) -> bool:
    """Whether the target code's renderer can write this record (class 3 of
    AUTOPSY-s7ab-batch-2026-10-02): it must hold a non-blank field the target
    renders (`_RENDERED_FIELDS`) beyond the generic date/place/role ones, or
    one of each anchor group `_REROUTE_ANCHOR_OVERRIDES` lists for the target.
    A mentee or a course rerouted to S8 holds no author or title, and rendered
    as a bare numbered item. True when the target renders the entry's text
    rather than its fields, or the entry has no stage-4 fields, as before this check."""
    rendered = _RENDERED_FIELDS.get(target_code)
    filled = _filled_field_names(entry)
    if rendered is None or not filled:
        return True
    anchor_groups = _REROUTE_ANCHOR_OVERRIDES.get(
        target_code, (rendered - _REROUTE_GENERIC_FIELDS,))
    return all(filled & anchors for anchors in anchor_groups)


def _fields_lost_in_reroute(entry: Mapping[str, Any], assigned_code: str,
                           target_code: str) -> frozenset[str]:
    """The entry's filled fields the assigned code's renderer writes and the
    target's does not, under any name it reads (#1428): an R talk moved to S8
    lost its date, event and place (TVZDVF 557), a D3 job moved to I its title
    (HJPBEM 290). Empty when either code renders the entry's text rather than
    its fields: a text target carries every field in the text, and a text
    source has none to lose. A plain "Member" role is not lost to Memberships
    (`MEMBERSHIP_CODE`)."""
    assigned_rendered = _RENDERED_FIELDS.get(assigned_code)
    target_rendered = _RENDERED_FIELDS.get(target_code)
    if assigned_rendered is None or target_rendered is None:
        return frozenset()
    target_keeps = (target_rendered | _RENDERED_FIELD_ALIASES.get(target_code, frozenset())
                    | _REROUTE_IMPLIED_FIELDS.get(target_code, frozenset()))
    lost = (_filled_field_names(entry) & assigned_rendered) - target_keeps
    if target_code == MEMBERSHIP_CODE and _has_plain_member_role(entry):
        lost -= {'role'}
    return lost


def _has_plain_member_role(entry: Mapping[str, Any]) -> bool:
    """Whether the entry's stage-4 `role` reads only "Member(s)"."""
    role = (entry.get('extracted_fields') or {}).get('role')
    return isinstance(role, str) and bool(_PLAIN_MEMBER_ROLE_RE.fullmatch(role))


def _heading_names_assigned_code(entry: Mapping[str, Any], assigned_code: str) -> bool:
    """Whether the entry's heading path, read by the hierarchy-mismatch
    flagger's current keyword table, expects the assigned code after all
    (#1428): stage 3b's stored `expected_codes` predate the table's
    board-of-directors terms (BNYLDF 285)."""
    expected = get_expected_codes_from_hierarchy(_mismatch_hierarchy(entry))
    return bool(expected) and code_matches_expected(assigned_code, expected)


def _mismatch_hierarchy(entry: Mapping[str, Any]) -> list[str]:
    """The heading path the hierarchy-mismatch flagger read, else the entry's."""
    detail = entry.get('hierarchy_mismatch_detail') or {}
    hierarchy = detail.get('hierarchy') or entry.get('hierarchy') or []
    if isinstance(hierarchy, str):
        hierarchy = [hierarchy]
    return [str(level) for level in hierarchy]


def _cross_family_refusal(entry: Mapping[str, Any], assigned_code: str,
                          target_code: str) -> str | None:
    """The outcome refusing a cross-family reroute, or None to apply it: the
    heading must not name the assigned code (`_heading_names_assigned_code`),
    a mentee never becomes an owner record, and any other record must fit the
    target (`_fields_fit_reroute_target`), fill no field marking it as the
    assigned code's kind (`_CROSS_FAMILY_KIND_FIELDS`), and keep every field
    the assigned code's renderer writes (`_fields_lost_in_reroute`). An
    attended course never becomes a course taught
    (`_TEACHING_ROLE_REQUIRED_PAIRS`, #1691)."""
    if _heading_names_assigned_code(entry, assigned_code):
        return REROUTE_REFUSED_HEADING
    if assigned_code in _MENTEE_CODES and target_code[:1] in _OWNER_RECORD_FAMILIES:
        return REROUTE_REFUSED_MENTEE
    if ((assigned_code, target_code) in _TEACHING_ROLE_REQUIRED_PAIRS
            and not _entry_names_teaching_role(entry)):
        return REROUTE_REFUSED_NO_TEACHING_ROLE
    if (not _fields_fit_reroute_target(entry, target_code)
            or _holds_assigned_kind_fields(entry, assigned_code, target_code,
                                           _CROSS_FAMILY_KIND_FIELDS)):
        return REROUTE_REFUSED_FIELDS
    if _fields_lost_in_reroute(entry, assigned_code, target_code):
        return REROUTE_REFUSED_FIELDS_LOST
    return None


def _entry_names_teaching_role(entry: Mapping[str, Any]) -> bool:
    """Whether the entry's stage-4 `role`, read ahead of its text, gives the
    owner a teaching part, or its leaf heading names one ("CME Lectures
    Given": its bare titles are what the owner taught; the doctor lint's
    carve-out, `heading_names_teaching_role`). A role or text opening as
    attendance ("Attendee", "Attended the ...") never does, under any heading
    (#1691, NECRGC LFFKVV 608-618)."""
    role = (entry.get('extracted_fields') or {}).get('role')
    text = str(entry.get('text') or '')
    if isinstance(role, str) and role.strip():
        text = f"{role.strip()}. {text}"
    if ATTENDANCE_OPENING_RE.search(text):
        return False
    hierarchy = _mismatch_hierarchy(entry)
    return (names_teaching_or_authorship_role(text)
            or bool(hierarchy) and heading_names_teaching_role(hierarchy[-1]))


def _holds_assigned_kind_fields(
        entry: Mapping[str, Any], assigned_code: str, target_code: str,
        kind_fields_by_pair: Mapping[tuple[str, str], frozenset[str]] = _SAME_FAMILY_KIND_FIELDS,
) -> bool:
    """Whether a reroute would move a record that fills a field marking it as
    the assigned code's kind (`_SAME_FAMILY_KIND_FIELDS`, or the table given)."""
    kind_fields = kind_fields_by_pair.get((assigned_code, target_code), frozenset())
    return bool(_filled_field_names(entry) & kind_fields)


# EBYSBC class E33 (HZGJFM-06): a B1 row that names no degree and names
# pre-collegiate schooling -- a high, secondary or preparatory school, a
# gymnasium or lycee -- is not an academic degree, and sat in the degree table
# with an empty Year Awarded. It renders under B2, Other Educational
# Experiences. A row that names a degree, or a college or university with no
# degree, stays in B1.
_PRECOLLEGIATE_SCHOOL_RE = re.compile(
    r"\b(?:(?:high|secondary|senior|junior|middle|grammar|elementary|primary"
    r"|preparatory|prep|parochial|boarding)\s+schools?"
    r"|gymnasium|lyc[e\u00e9]e|liceo)\b",
    re.IGNORECASE)
PRECOLLEGIATE_SOURCE_CODE = 'B1'
PRECOLLEGIATE_TARGET_CODE = 'B2'
PRECOLLEGIATE_REROUTE_CHECK = 'precollegiate_education_reroute'


def _names_precollegiate_school(value: object) -> bool:
    """Whether `value` is a string naming pre-collegiate schooling."""
    return isinstance(value, str) and bool(_PRECOLLEGIATE_SCHOOL_RE.search(value))


def _is_precollegiate_without_degree(entry: Mapping[str, Any]) -> bool:
    """Whether a B1 entry names no degree and its institution (its text when
    stage 4 wrote none) names pre-collegiate schooling.

    A `degree` that is itself a pre-collegiate school level ("High School")
    names no degree and is enough on its own: stage 4 wrote the schooling
    into the degree slot, and
    the row stayed in B1 with an empty Year Awarded (NDMRSO BNYLDF 180,
    #1379 residual, #1245)."""
    fields = entry.get('extracted_fields')
    if not isinstance(fields, Mapping):
        return False
    degree = fields.get('degree')
    if _names_precollegiate_school(degree):
        return True
    if not _is_blank_value(degree):
        return False
    institution = fields.get('institution')
    if not isinstance(institution, str) or not institution.strip():
        institution = entry.get('text') or ''
    return _names_precollegiate_school(institution)


def _route_precollegiate_education(entry: dict[str, Any], code: str,
                                   moved: list[object]) -> str:
    """The code to group *entry* under: B2 for a degree-less pre-collegiate
    B1 row (`_is_precollegiate_without_degree`), whose element_idx_start is
    appended to *moved*; *code* otherwise."""
    if code != PRECOLLEGIATE_SOURCE_CODE or not _is_precollegiate_without_degree(entry):
        return code
    entry.setdefault('taxonomy_code_original', code)
    entry['taxonomy_code'] = PRECOLLEGIATE_TARGET_CODE
    moved.append(entry.get('element_idx_start'))
    return PRECOLLEGIATE_TARGET_CODE


def precollegiate_reroute_warnings(moved: list[object]) -> list[dict[str, Any]]:
    """One INFO render-warnings record naming every B1 row moved to B2 by
    `_route_precollegiate_education`, by element_idx_start only (never CV
    text); none when nothing moved."""
    if not moved:
        return []
    return [{
        'check': PRECOLLEGIATE_REROUTE_CHECK,
        'code': PRECOLLEGIATE_SOURCE_CODE,
        'section': None,
        'message': (f"pre-collegiate education with no degree moved "
                    f"{PRECOLLEGIATE_SOURCE_CODE}->{PRECOLLEGIATE_TARGET_CODE}: "
                    f"{len(moved)} entr{'y' if len(moved) == 1 else 'ies'}"),
        'evidence': [f"element_idx_start {idx}" for idx in moved],
        'severity': 'INFO',
    }]


# #1574 (YUYVIG RLADNC-07, LTTYWI-06, SQMWHM-11, IZIXVF-01): stage 3b still
# codes some trainees with the bare parent N3, which has no renderer -- only
# its children N3A (current) and N3B (past) do -- so they went to the
# Appendix, and one list coded partly N3B and partly N3 split between Past
# Mentees and the Appendix. A bare N3 entry that names a mentee, or states a
# year (an aggregate line such as a supervision period), takes the code most
# of its N3A/N3B siblings under the same heading carry, so one list renders in
# one place. With no clear sibling majority it is N3A, and
# `_partition_mentoring_entries` moves it to Past when its own dates ended:
# the past/current rule every N3A already gets. A bare N3 that does neither --
# a column-header row, a lead-in label, "Not applicable" -- is not a mentee
# and stays N3, so it still reaches the Appendix. Nor is a line that is only
# its dates ("2014 - 2016", split from its record at stage 2: EBYSBC VGHNZD),
# which would render as a bare date under Past Mentees.
BARE_MENTEE_CODE = 'N3'
CURRENT_MENTEE_CODE = 'N3A'
PAST_MENTEE_CODE = 'N3B'
BARE_MENTEE_RESOLVE_CHECK = 'bare_mentee_code_resolved'
_MENTEE_DATE_FIELDS = ('start_date', 'end_date')
_WORD_RE = re.compile(r"[A-Za-z]{3,}")
_DATE_WORDS = frozenset(_MONTH_NAME_TO_NUM) | _SEASON_TOKENS | CURRENT_DATE_VALUES


def _heading_path(entry: Mapping[str, Any]) -> tuple[str, ...]:
    """The entry's stage-2 heading path, the key its siblings share."""
    return tuple(str(heading) for heading in entry.get('hierarchy') or ())


def _mentee_sibling_codes(entries: Sequence[Mapping[str, Any]]) -> dict[tuple[str, ...], Counter[str]]:
    """{heading path: how many N3A and N3B entries stage 3b coded under it}."""
    siblings: dict[tuple[str, ...], Counter[str]] = defaultdict(Counter)
    for entry in entries:
        code = entry.get('taxonomy_code')
        if code in (CURRENT_MENTEE_CODE, PAST_MENTEE_CODE):
            siblings[_heading_path(entry)][code] += 1
    return siblings


def _states_a_mentee_year(entry: Mapping[str, Any]) -> bool:
    """Whether stage 4 wrote a start or end date with a readable year, and
    the entry's text says something besides its dates."""
    fields = entry.get('extracted_fields')
    if not isinstance(fields, Mapping):
        return False
    words = _WORD_RE.findall(str(entry.get('text') or ''))
    return (any(word.lower() not in _DATE_WORDS for word in words)
            and any(_parse_date_components(str(fields.get(key) or ''))[0] is not None
                    for key in _MENTEE_DATE_FIELDS))


def _route_bare_mentee(entry: dict[str, Any], code: str,
                       siblings: Mapping[tuple[str, ...], Counter[str]],
                       resolved: list[tuple[object, str]]) -> str:
    """The code to group *entry* under: N3A or N3B for a bare N3 that names a
    mentee or states a year (see the comment above), whose element_idx_start
    and new code are appended to *resolved*; *code* otherwise."""
    if code != BARE_MENTEE_CODE or not (_is_mentee_record(entry) or _states_a_mentee_year(entry)):
        return code
    ranked = siblings.get(_heading_path(entry), Counter()).most_common(2)
    has_majority = bool(ranked) and (len(ranked) == 1 or ranked[0][1] > ranked[1][1])
    target = ranked[0][0] if has_majority else CURRENT_MENTEE_CODE
    entry.setdefault('taxonomy_code_original', code)
    entry['taxonomy_code'] = target
    resolved.append((entry.get('element_idx_start'), target))
    return target


def bare_mentee_resolution_warnings(resolved: list[tuple[object, str]]) -> list[dict[str, Any]]:
    """One INFO render-warnings record per target code naming the bare N3
    entries `_route_bare_mentee` resolved to it, by element_idx_start only
    (never CV text); none when nothing was resolved."""
    by_target: dict[str, list[str]] = defaultdict(list)
    for idx, target in resolved:
        by_target[target].append(f"element_idx_start {idx}")
    return [{
        'check': BARE_MENTEE_RESOLVE_CHECK,
        'code': BARE_MENTEE_CODE,
        'section': None,
        'message': (f"bare mentee code resolved {BARE_MENTEE_CODE}->{target}: "
                    f"{len(evidence)} entr{'y' if len(evidence) == 1 else 'ies'}"),
        'evidence': evidence,
        'severity': 'INFO',
    } for target, evidence in sorted(by_target.items())]


# #1731 (TJDPJE 46-49, 50-54): stage 3b codes a whole hospital-employment
# paragraph D2, and stage 4 splits it into one record per title. A record
# whose title opens with a leadership title -- Director, Site Director,
# Medical Director, Chief, Chair, Head -- then rendered under Hospital
# Appointments, whose template instruction says "Do not list administrative
# titles, such as Director or Chair here". It renders under Clinical
# Leadership (L3) instead, whose instruction names "director/head of
# service/clinic or procedure area": a D2 record is a hospital post, so its
# leadership is clinical. Only a split record (`FANNED_OUT_FROM` /
# `LAST_STAGE4_RECORD`) moves: stage 3b codes the entry, never the records
# stage 4 later makes of it, so it cannot code them apart. A one-record D2
# entry keeps the model's code. The title must OPEN with the leadership word,
# so "Attending Physician, Section Head: ..." stays, and a chief or head
# trainee ("Chief Resident", "Chief Medical Resident") stays.
HOSPITAL_APPOINTMENT_CODE = 'D2'
D2_LEADERSHIP_TARGET_CODE = 'L3'
D2_LEADERSHIP_REROUTE_CHECK = 'd2_leadership_title_reroute'
_LEADERSHIP_TITLE_RE = re.compile(
    r"^\W*(?:(?:interim|acting|associate|assistant|deputy|co|vice|senior|executive"
    r"|medical|clinical|site|program|section|division|service|unit)[\s-]+)*"
    r"(?:director|chair(?:man|person|woman)?"
    r"|(?:chief|head)(?!\W+(?:\w+\W+)?(?:resident|fellow|intern|registrar|house)s?\b))\b",
    re.IGNORECASE)
# D2 field -> the L3 field its renderer writes the same value from.
_D2_TO_L3_FIELDS: Mapping[str, str] = MappingProxyType({
    'title': 'leadership_role', 'department': 'unit_program'})


# #1580 (QQGKXR 679): an extramural grant review coded P, under a grant-review
# heading whose other rows are Q3, rendered as an institutional committee.
# It renders under Grant Reviewing, as #1613 routes a Q2 one
# (`service.is_p_grant_review`), its committee_name carried as the Q3
# panel_name. Only a row with a committee_name that names its institution,
# if any, moves: the P writer folds the institution into that cell and Grant
# Reviewing has none for it, so a row without one would lose the body it
# reviewed for.
P_GRANT_REVIEW_SOURCE_CODE = 'P'
P_GRANT_REVIEW_REROUTE_CHECK = 'p_grant_review_reroute'


def _route_p_grant_review(entry: dict[str, Any], code: str, moved: list[object]) -> str:
    """The code to group *entry* under: Q3 for a P grant review under a
    grant-review heading (see the comment above), its element_idx_start
    appended to *moved*; *code* otherwise."""
    if code != P_GRANT_REVIEW_SOURCE_CODE or not is_p_grant_review(entry):
        return code
    fields = entry.get('extracted_fields')
    if not isinstance(fields, dict):
        return code
    committee = _committee_cell_text(fields.get('committee_name') or '')
    institution = _committee_cell_text(fields.get('institution') or '')
    if not committee or (institution and _name_with_institution(committee, institution) != committee):
        return code
    if not fields.get('panel_name'):
        fields['panel_name'] = committee
    entry.setdefault('taxonomy_code_original', code)
    entry['taxonomy_code'] = GRANT_REVIEWING_CODE
    moved.append(entry.get('element_idx_start'))
    return GRANT_REVIEWING_CODE


def p_grant_review_reroute_warnings(moved: list[object]) -> list[dict[str, Any]]:
    """One INFO render-warnings record naming every P grant review moved to
    Q3 by `_route_p_grant_review`, by element_idx_start only (never CV
    text); none when nothing moved."""
    if not moved:
        return []
    return [{
        'check': P_GRANT_REVIEW_REROUTE_CHECK,
        'code': P_GRANT_REVIEW_SOURCE_CODE,
        'section': None,
        'message': (f"grant review under a grant-review heading moved "
                    f"{P_GRANT_REVIEW_SOURCE_CODE}->{GRANT_REVIEWING_CODE}: "
                    f"{len(moved)} entr{'y' if len(moved) == 1 else 'ies'}"),
        'evidence': [f"element_idx_start {idx}" for idx in moved],
        'severity': 'INFO',
    }]


def _route_honor_listed_as_funding(entry: dict[str, Any], code: str, moved: list[object]) -> str:
    """The code to group *entry* under: H for an award listed under honors
    that has nothing a funding table needs (`is_honor_listed_as_funding`,
    #1577), its element_idx_start appended to *moved*; *code* otherwise.
    Honors reads the funder as `granting_body`, so a stage-4 `agency` fills
    an empty one; the award's name and year come from its line and dates."""
    if not is_honor_listed_as_funding(entry, code):
        return code
    fields = dict(entry.get('extracted_fields') or {})
    if _is_blank_value(fields.get('granting_body')) and not _is_blank_value(fields.get('agency')):
        fields['granting_body'] = fields['agency']
    entry['extracted_fields'] = fields
    entry.setdefault('taxonomy_code_original', code)
    entry['taxonomy_code'] = HONOR_CODE
    moved.append(entry.get('element_idx_start'))
    return HONOR_CODE


# #1580: stage 3b's non-seat pin (`header_pin.non_seat_pin_code`) recodes a Q2
# or P row that is no seat on a body D3 (consulting) or B2 (a meeting
# attended), the model's code kept in pre_pin_code; no other stage-3b step
# makes D3 or B2 out of Q2 or P. Two things in stage 6 would undo it:
# - the hierarchy-mismatch reroute, under the committee heading the row was
#   listed under, sends a low-confidence D3 back to Q2 (EYTHNB 427, 459, 465
#   on a simulated arm), so a pinned row is not rerouted;
# - the D3 and B2 writers read title / organization and program_name /
#   institution, so a row whose stage 4 read it as Q2 or P, or found no
#   fields at all, would render a blank Title or be dropped where Q2 printed
#   its line (BMHBJZ 969, WBZIDP 46). Such a row's empty target fields are
#   filled from its Q2 or P ones (`_carry_non_seat_fields`), else from its
#   line less its dates; a field stage 4 filled is kept.
NON_SEAT_PIN_SOURCE_CODES = frozenset({'Q2', 'P'})
NON_SEAT_CONSULTING_CODE = 'D3'
NON_SEAT_ATTENDED_CODE = 'B2'
_B2_PROGRAM_KEYS = ('program_name', 'program_type', 'title')


def is_non_seat_pin(entry: Mapping[str, Any]) -> bool:
    """Whether stage 3b's non-seat pin made *entry* D3 or B2 out of Q2 or P."""
    return (entry.get('pre_pin_code') in NON_SEAT_PIN_SOURCE_CODES
            and entry.get('taxonomy_code') in (NON_SEAT_CONSULTING_CODE, NON_SEAT_ATTENDED_CODE))


def _joined_cells(*parts: str) -> str:
    """The non-empty parts joined by ", ", a part another already holds left out."""
    kept: list[str] = []
    for part in parts:
        if part and not any(part.lower() in other.lower() for other in kept):
            kept = [other for other in kept if other.lower() not in part.lower()] + [part]
    return ', '.join(kept)


def _carry_non_seat_fields(entry: dict[str, Any]) -> None:
    """Fill the empty D3 or B2 fields of a non-seat pin (`is_non_seat_pin`)
    from its Q2 or P fields, else from its line less its dates (see the
    comment above). D3: organization from organization or institution, else
    the committee name; title from the role and the committee name the
    organization did not take. B2: program_name from the committee name,
    else the organization; institution from the organization the program did
    not take (a P row's institution is B2's own field already)."""
    fields = dict(entry.get('extracted_fields') or {})
    cell = {key: _committee_cell_text(fields.get(key) or '')
            for key in ('role', 'committee_name', 'organization', 'institution')}
    line = _line_without_shown_role_and_dates(
        str(entry.get('text') or ''), None, fields.get('start_date'), fields.get('end_date'))
    if entry.get('taxonomy_code') == NON_SEAT_CONSULTING_CODE:
        organization = cell['organization'] or cell['institution'] or cell['committee_name']
        fields['organization'] = organization
        if _is_blank_value(fields.get('title')):
            committee = '' if organization == cell['committee_name'] else cell['committee_name']
            fields['title'] = (_joined_cells(cell['role'], committee)
                               or ('' if line.strip() == organization else line))
    elif all(_is_blank_value(fields.get(key)) for key in _B2_PROGRAM_KEYS):
        fields['program_name'] = cell['committee_name'] or cell['organization'] or line
        if cell['committee_name'] and _is_blank_value(fields.get('institution')):
            fields['institution'] = cell['organization']
    entry['extracted_fields'] = fields


# #1577 shape 3: a credential stage 3b's credential pin recoded
# (`core.credential_lines`), or one stage 6's licensure guard regroups
# (`licensure.credential_listed_as_licence`), renders under its new code's
# writer, which reads that code's stage-4 fields. A fresh run's stage 4
# extracts them; a record stage 4 read under the old code, or found no
# fields for, would render a blank row or none (B2 drops a row with no
# program and no institution). Its empty target fields are filled from its
# old code's fields, else from its line less its dates; a field stage 4
# filled is kept (`_carry_credential_fields`):
# - B2: program_name from the line less its dates; start and end dates from
#   a licence's issue and expiration dates or a board's certification and
#   recertification dates. A line of several cells (a tab or a table's
#   " | " between them) is no name: a board record's specialty is its
#   program_name and its certifying board its institution instead
#   (`_cells_line_fields`; EM8CVG 31, a tab-separated list of life-support
#   certificates under a "various - present" date, printed the line with
#   its tab gaps and that date in the Description cell);
# - F2: certificate_number from the licence number, year_certified from the
#   issue or start date, recertification_date from a dated expiration or end
#   date (the year the name no longer shows: "<board>, Recertified 2010";
#   an open "present" end is no recertification),
#   specialty from the line less its dates and number;
# - F1: license_number from the certificate number, issue and expiration
#   dates from the certification or start and end dates, and license_type
#   from the profession other than medicine the line names
#   (`core.credential_lines.licensed_profession`), which Licensure writes
#   after the state: the table has no column for it, and stage 4 does not
#   extract it ("Licensed to practise Veterinary Medicine and Surgery").
# The name of one record of a multi-record entry built from its fields
# ("<board> | <specialty>") joins the values with a comma, as the board
# table joined them.
# A pinned record is not rerouted by the hierarchy mismatch either: under
# the Licensure heading the row was listed under, a low-confidence B2 went
# back to F1, as #1580's non-seat pin found for D3 under committee headings.
_CREDENTIAL_NUMBER_KEYS = ('license_number', 'certificate_number', 'number')
_CREDENTIAL_START_KEYS = ('issue_date', 'year_certified', 'start_date', 'year', 'date')
_CREDENTIAL_END_KEYS = ('expiration_date', 'recertification_date', 'end_date')
_B2_DATE_KEYS = ('start_date', 'end_date', 'year', 'year_awarded')
_BOARD_NAME_KEYS = ('certifying_board', 'specialty')
#: What sets one cell of a source line off from the next: a tab, or the
#: " | " stage 2 writes between a table row's cells.
_LINE_CELL_GAP_RE = re.compile(r'\t| \| ')


def _cells_line_fields(fields: Mapping[str, Any], line: str) -> dict[str, str]:
    """The B2 program_name and institution of a board record whose `line`
    is several cells (`_LINE_CELL_GAP_RE`): its specialty and its
    certifying board, each when stage 4 filled it; {} for a one-cell line
    or a record with no specialty (see the comment above)."""
    specialty = _first_field_text(fields, ('specialty',))
    if not specialty or _LINE_CELL_GAP_RE.search(line) is None:
        return {}
    board = _first_field_text(fields, ('certifying_board',))
    return {'program_name': specialty, **({'institution': board} if board else {})}


def _first_field_text(fields: Mapping[str, Any], keys: Sequence[str]) -> str:
    """The first of `keys` whose value is a non-blank string or number."""
    for key in keys:
        value = fields.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
            return str(value).strip()
    return ''


def _carry_credential_fields(entry: dict[str, Any], target_code: str, line: str) -> None:
    """Fill the empty `target_code` (B2, F2 or F1) fields of a credential
    record from its other fields, else from `line` (see the comment above)."""
    fields = dict(entry.get('extracted_fields') or {})
    number = _first_field_text(fields, _CREDENTIAL_NUMBER_KEYS)
    start = _first_field_text(fields, _CREDENTIAL_START_KEYS)
    end = _first_field_text(fields, _CREDENTIAL_END_KEYS)
    if is_split_record(entry):
        line = line.replace(BUILT_TEXT_SEPARATOR, ', ')
    name = line_without_edge_dates(line, start, end)
    blank = {key for key, value in fields.items() if _is_blank_value(value)} | (
        set(_B2_PROGRAM_KEYS + _B2_DATE_KEYS + _BOARD_NAME_KEYS) - set(fields))
    if target_code == OTHER_EDUCATION_CODE:
        if blank.issuperset(_B2_PROGRAM_KEYS):
            cells = _cells_line_fields(fields, line)
            fields['program_name'] = cells.get('program_name', name)
            if 'institution' in cells and _is_blank_value(fields.get('institution')):
                fields['institution'] = cells['institution']
        if blank.issuperset(_B2_DATE_KEYS):
            fields.update({key: value for key, value in (('start_date', start), ('end_date', end)) if value})
    elif target_code == BOARD_CODE:
        if blank.issuperset(_BOARD_NAME_KEYS):
            fields['specialty'] = line_without_number(name, number)
        recertified = end if YEAR_RE.search(end) else ''
        fields.update({key: value for key, value in (('certificate_number', number), ('year_certified', start),
                                                     ('recertification_date', recertified))
                       if value and _is_blank_value(fields.get(key))})
    elif target_code == LICENCE_CODE:
        fields.update({key: value for key, value in (('license_number', number), ('issue_date', start),
                                                     ('expiration_date', end),
                                                     ('license_type', licensed_profession(line)))
                       if value and _is_blank_value(fields.get(key))})
    entry['extracted_fields'] = fields


def _route_credential_listed_as_licence(entry: dict[str, Any], code: str,
                                        moved: list[tuple[object, str, str]]) -> str:
    """The code to group *entry* under: its credential's own code for a
    licence or board record whose line names another credential
    (`credential_listed_as_licence`, #1577), its fields carried
    (`_carry_credential_fields`) and its element_idx_start and move
    appended to *moved*; *code* otherwise, and always for a record stage
    3b's credential pin already recoded."""
    if is_credential_pin(entry):
        return code
    reroute = credential_listed_as_licence(entry, code)
    if reroute is None:
        return code
    target = reroute.home.code
    _carry_credential_fields(entry, target, reroute.line)
    entry.setdefault('taxonomy_code_original', code)
    entry['taxonomy_code'] = target
    moved.append((entry.get('element_idx_start'), code, target))
    return target


def _split_record_position(entry: Mapping[str, Any]) -> tuple[int, int] | None:
    """(index, count) of a record fanned out of a multi-record entry, or None."""
    origin = entry.get(FANNED_OUT_FROM) or entry.get(LAST_STAGE4_RECORD)
    if not isinstance(origin, Mapping):
        return None
    return origin.get('index'), origin.get('count')


def _route_d2_leadership_title(entry: dict[str, Any], code: str,
                               moved: list[tuple[object, tuple[int, int]]]) -> str:
    """The code to group *entry* under: L3 for a split D2 record whose title
    opens with a leadership title (see the comment above), its fields renamed
    to L3's (`_D2_TO_L3_FIELDS`) and its element_idx_start and record position
    appended to *moved*; *code* otherwise."""
    position = _split_record_position(entry)
    if code != HOSPITAL_APPOINTMENT_CODE or position is None:
        return code
    fields = entry['extracted_fields']  # fan-out gives every record a dict
    title = fields.get('title')
    if not isinstance(title, str) or not _LEADERSHIP_TITLE_RE.match(title):
        return code
    for d2_key, l3_key in _D2_TO_L3_FIELDS.items():
        if d2_key in fields and _is_blank_value(fields.get(l3_key)):
            fields[l3_key] = fields.pop(d2_key)
    entry.setdefault('taxonomy_code_original', code)
    entry['taxonomy_code'] = D2_LEADERSHIP_TARGET_CODE
    moved.append((entry.get('element_idx_start'), position))
    return D2_LEADERSHIP_TARGET_CODE


def _holds_stage4_records(entry: Mapping[str, Any]) -> bool:
    """Stage 4 already separated *entry*'s records: an extracted field holds a
    list of records, or the entry is one fan-out made. Their renderers and
    dedup read those records, not the text's lines (#983: a split entry's
    lines made dedup drop a mentee table that its `mentees` list rendered)."""
    fields = entry.get('extracted_fields')
    record_lists = isinstance(fields, Mapping) and any(
        isinstance(value, list) and any(isinstance(item, Mapping) for item in value)
        for value in fields.values())
    return record_lists or FANNED_OUT_FROM in entry or LAST_STAGE4_RECORD in entry


# A phone, an email or an ID-like run of five or more digits. The PII
# vocabulary withholds none of them in a routed code (third-party contact
# details render by policy), and the O/P line parser reads the last four
# digits of "(212) 555-0147" or "X1234567" as a date column (`_TRAILING_DATE`),
# cutting the number across two cells. An entry holding one keeps its tabs,
# so it renders as on dev (#983 review round 3).
_CONTACT_OR_ID_RE = re.compile(rf'{_BARE_PHONE_SHAPE}|{_BARE_EMAIL_SHAPE}|\d{{5,}}')


def _split_date_led_siblings(entry: dict[str, Any], code: str) -> None:
    """Put each date-led sibling record of *entry*'s text on its own line
    (`split_date_led_records`, #983), so a section that renders the text
    renders one line per record, and keep stage 2's text under
    `DATE_LED_SOURCE_TEXT` for the unrendered-record pass. An entry whose
    single-record fields render is split too: its renderer then writes the
    lines, so the sibling records the fields left out reach the page.
    Not for:
    - a grant: one grant's paragraphs can each open with a date, and a
      newline join collapsed a grant section in the 2026-09-29 scoping;
    - a teaching entry: its renderer splits the text on its tabs, so the
      corpus render put one split K2 entry's lines into a single paragraph;
    - records stage 4 already separated (`_holds_stage4_records`);
    - protected data: an entry the PII pass cut, or whose text holds a
      fragment the full Personal Data / Appendix scope withholds -- since
      #1859 that includes a label after a leading date ("2005 Spouse: ...").
      A routed code withholds less, and dev rendered such an entry's fields,
      not its lines (#983 review rounds 2 and 3);
    - contact details or an ID number (`_CONTACT_OR_ID_RE`)."""
    text = entry.get('text')
    if (code in supplementary.GRANT_CODES or code in TEACHING_CODES
            or not isinstance(text, str) or _holds_stage4_records(entry)
            or entry.get(PII_WITHHELD_KEY) or _pii_fragments(text)
            or _CONTACT_OR_ID_RE.search(text)):
        return
    split = split_date_led_records(text)
    if split != text:
        entry[DATE_LED_SOURCE_TEXT] = text
        entry['text'] = split


def _split_date_led_groups(entries_by_code: Mapping[str, Sequence[dict[str, Any]]]) -> None:
    """`_split_date_led_siblings` over every grouped entry. `generate()` calls
    it AFTER the PII deny pass (#983 review round 2): that pass's bare-label
    and continuation-cell cuts stop at a line break and run on over a tab,
    so it must see stage 2's tabs, as on dev. An entry that pass cut is not
    split at all, so it renders, and is recovered, as on dev."""
    for code, entries in entries_by_code.items():
        for entry in entries:
            _split_date_led_siblings(entry, code)


def d2_leadership_reroute_warnings(
        moved: list[tuple[object, tuple[int, int]]]) -> list[dict[str, Any]]:
    """One INFO render-warnings record naming every D2 record moved to L3 by
    `_route_d2_leadership_title`, by element_idx_start and record position
    only (never CV text); none when nothing moved."""
    if not moved:
        return []
    return [{
        'check': D2_LEADERSHIP_REROUTE_CHECK,
        'code': HOSPITAL_APPOINTMENT_CODE,
        'section': None,
        'message': (f"leadership title in a hospital appointment moved "
                    f"{HOSPITAL_APPOINTMENT_CODE}->{D2_LEADERSHIP_TARGET_CODE}: "
                    f"{len(moved)} record{'' if len(moved) == 1 else 's'}"),
        'evidence': [f"element_idx_start {idx} record {index + 1} of {count}"
                     for idx, (index, count) in moved],
        'severity': 'INFO',
    }]


def reroute_warnings(decisions: list[RerouteDecision]) -> list[dict[str, Any]]:
    """One render-warnings record per (outcome, assigned, target), naming the
    entries by element_idx_start only (never CV text). Sorted, so the sidecar
    is deterministic."""
    grouped: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for decision in decisions:
        key = (decision.outcome, decision.assigned_code, decision.target_code)
        grouped[key].append(str(decision.element_idx_start))
    return [{
        'check': REROUTE_CHECK,
        'code': assigned,
        'section': None,
        'message': (f"hierarchy-mismatch reroute {assigned}->{target} {outcome.replace('_', ' ')}: "
                    f"{len(idxs)} entr{'y' if len(idxs) == 1 else 'ies'}"),
        'evidence': [f"element_idx_start {idx}" for idx in idxs],
        'severity': _REROUTE_SEVERITY[outcome],
    } for (outcome, assigned, target), idxs in sorted(grouped.items())]


def _record_reroute(decisions: list[RerouteDecision] | None, entry: Mapping[str, Any],
                    assigned_code: str, target_code: str, outcome: str) -> None:
    """Append one reroute decision when the caller collects them."""
    if decisions is not None:
        decisions.append(RerouteDecision(entry.get('element_idx_start'), assigned_code,
                                         target_code, outcome))


def _merge_appendix_diversion_warnings(
    issues: list[dict], written: list[UnmappedEntry], recovered: list[RecoveredLine],
    summary_rendered: bool, cv_owner: Mapping[str, object] | None = None,
) -> list[dict]:
    """Append #531/#531-R2 per-(code, reason) Appendix-diversion warnings
    (from what `_fill_appendix`/`_add_remaining_to_appendix` report they
    wrote, never re-derived from the document) to *issues*; unchanged when
    there is nothing to add. Passes `PASSTHROUGH_CODES` down rather than
    letting `appendix.py` import it from `passthrough.py` directly -- both
    are `stage6/sections/*` peers (CODING_STANDARDS.md 1.3, `[gate]`); this
    module is not a peer of either and is free to import both (#531-R3
    task 4). *summary_rendered* is whether the research summary rendered,
    which decides why an M1 entry is in the Appendix (E27). *cv_owner* names
    the owner whose banner a recovered A line may repeat (#1221)."""
    if not written and not recovered:
        return issues
    return issues + build_appendix_diversion_warnings(
        written, recovered, RENDER_ROUTED_CODES, PASSTHROUGH_CODES,
        _owner_signature_tokens(cv_owner), summary_rendered=summary_rendered)


def _log_validation_warnings(all_warnings: list[dict]) -> None:
    """Bannered `logger.warning` echo of `generate()`'s merged section
    failures + self-check findings, pulled out of `generate()` as a pure
    move (#839 -- keeps the ratchet-tracked §9 oversized-function row from
    rising) so it has its own name rather than growing that function."""
    if not all_warnings:
        return
    logger.warning("!" * 60)
    logger.warning("VALIDATION WARNINGS")
    logger.warning("!" * 60)
    for issue in all_warnings:
        logger.warning(f"  ⚠ {issue['message']}")
    logger.warning("!" * 60)


# Personal data that must not be carried onto a WCM CV. Source CVs routinely
# carry date/place of birth, marital status and family members' names in their
# contact block; a WCM CV must not.
#
# Matched as a LABEL PREFIX terminated by a colon, against fragments split out
# of the entry text. The colon terminator is load-bearing and must not be
# relaxed: allowing '-'/en-dash as a terminator, or slop before the colon,
# produces false positives on real CV content elsewhere in the corpus
# ("Children's Oncology Group - Emeritus", "Children and Fire: Research ...",
# "Children's Hospital Colorado - Pillar Award").
#
# Deliberately EXCLUDES gender/sex/race/ethnicity/religion. Those are ordinary
# research vocabulary -- a publication titled "Gender: A Review" would be one
# colon away from deletion -- and none occurs as a personal-data label anywhere
# in the corpus. Residual gap, accepted: a label written without a colon
# ("Date of Birth<tab>12/13/1947") evades this. Colon-less labels do occur in
# the corpus, just not yet on a PII label.

# Anchored whole-key match, so 'institutional_email' and friends can never hit.
# Needed alongside the label pattern: stage 4 leaves extracted_fields empty for
# most PII entries (caught by the label), but names some of them explicitly
# (marital_status_spouse, birthplace) where the source label is unusual.
# Every person stem takes the same optional suffix, so 'wife_name' is caught
# wherever 'spouse_name' is; the anchoring, not the suffix, is what keeps
# ordinary keys out.


# PII_REDACTED_NOTICE moved to `stage6/pii_pass.py` (#820 round 2) so the
# doctor lint can skip the notice paragraph without importing this module;
# re-exported above for the existing importers.









#: Dedup metrics whose two entries share a PMID, DOI or PMCID: one paper.
_PROVEN_COPY_METRICS = frozenset({'citation_pmid', 'citation_doi', 'citation_pmcid'})


def _words(text: str | None) -> list[str]:
    return re.findall(r'\w+', norm(text))


def _is_exact_copy(decision: Mapping[str, Any], dropped: Mapping[str, Any], kept: Mapping[str, Any]) -> bool:
    """A dedup drop that is surely a copy (#2174): the two entries hold the
    same words in the same order, or share a PMID, DOI or PMCID."""
    return decision.get('metric') in _PROVEN_COPY_METRICS or _words(dropped.get('text')) == _words(kept.get('text'))


_CELL_SPLIT_RE = re.compile(r'\t|\n| \| ')
# A field label is short and dateless ("Number:", "Name of PD/PI:"). A longer
# or dated cell ending in a colon is a heading with content of its own
# (web051 K1 "Radiology resident teaching (2009-2010):"), not a label (#2174).
_LABEL_MAX_WORDS = 4


def _is_label_shape(cell: str) -> bool:
    return cell.endswith(':') and len(_words(cell)) <= _LABEL_MAX_WORDS and not re.search(r'\d', cell)


def _is_label(cell: str, kept_words: str) -> bool:
    return _is_label_shape(cell) and f" {' '.join(_words(cell))} " in kept_words


def _cells(text: str | None) -> list[str]:
    return [cell.strip() for cell in _CELL_SPLIT_RE.split(text or '') if cell.strip()]


def _label_fragment(dropped: Mapping[str, Any], kept: Mapping[str, Any]) -> bool:
    """True when every cell of `dropped` is a field label (`_is_label`) that
    the kept entry's text also holds (#2174): "Number:" or "Project
    Title:\tRole:" split off a grant's table, with no value word."""
    cells = _cells(dropped.get('text'))
    kept_words = f" {' '.join(_words(kept.get('text')))} "
    return bool(cells) and all(_is_label(cell, kept_words) for cell in cells)


def _bare_labels(text: str | None) -> bool:
    """True when every cell of *text* has #2174's label shape
    (`_is_label_shape`): "Previous:", "Posters:", with no value word."""
    cells = _cells(text)
    return bool(cells) and all(_is_label_shape(cell) for cell in cells)


# #2237: a word this short ("of", "MD", a page number) proves nothing either
# way, so the absence check reads only longer words.
UNRENDERED_WORD_MIN_CHARS = 3
# #2237: an entry is absent from the page when fewer than this share of its
# words appear anywhere on it. Unit A's measure: over 454 farm runs it splits
# the receipts' 940 lost entries into 180 absent and 760 whose words the page
# prints (written by a section whose receipts are incomplete, or reworded by
# enrichment), and only the absent ones are copied.
UNRENDERED_PRINTED_SHARE = 0.8
# #2237: the section label `generate` dispatches M1 under.
_RESEARCH_SUMMARY_SECTION = 'research_summary'
# #2237: fewer words than this prove no record absent. On the 454-run farm
# every lost entry with one such word is furniture: a label ("Current:"),
# an empty section's note ("None"), a header cell ("Appl. No.", AXZDIK).
UNRENDERED_MIN_WORDS = 2
# #2237: the reviewer comment on an entry copied into the Appendix because its
# section rendered no row for it.
UNRENDERED_ENTRY_COMMENT = ("Recovered: this entry from the source CV was classified {code}, but its "
                            "section rendered no row for it. Copied here verbatim; move it to its "
                            "section or delete it.")


def _printed_as_run(word: str, printed: set[str]) -> bool:
    """True when *word*, all letters, is two or more printed words of
    `UNRENDERED_WORD_MIN_CHARS` letters or more run together: source table
    cells joined with no space ("andchief", "laboratorydirector", EH4XXA,
    #2237). Digits never split, so an unprinted number stays unprinted."""
    if not word.isalpha():
        return False
    reachable = {0}  # prefix lengths that split into printed words
    for end in range(UNRENDERED_WORD_MIN_CHARS, len(word) + 1):
        if any(word[start:end] in printed for start in reachable
               if end - start >= UNRENDERED_WORD_MIN_CHARS and (start or end < len(word))):
            reachable.add(end)
    return len(word) in reachable


def _provably_unrendered(text: str | None, printed: set[str]) -> bool:
    """True when fewer than `UNRENDERED_PRINTED_SHARE` of *text*'s words of
    `UNRENDERED_WORD_MIN_CHARS` or more are printed, each in *printed* (the
    words on the page) or run together from them (`_printed_as_run`)
    (#2237). Text with fewer than `UNRENDERED_MIN_WORDS` such words is
    never provably absent."""
    words = [word for word in _words(text) if len(word) >= UNRENDERED_WORD_MIN_CHARS]
    shown = sum(word in printed or _printed_as_run(word, printed) for word in words)
    return len(words) >= UNRENDERED_MIN_WORDS and shown < UNRENDERED_PRINTED_SHARE * len(words)


def _printed_by(dropped: Mapping[str, Any], elements: Sequence[Any]) -> bool:
    """True when the kept entry's rendered rows (a cell paragraph read as its
    whole row) print every word of `dropped`, each as often (#2174). Read on
    the page, not on the kept entry's text: a fused kept entry's text can
    hold a separate record no field of its row prints (WRHUNM, BRAQDE)."""
    rows = {id(row): row for row in (next(element.iterancestors(qn('w:tr')), element) for element in elements)}
    printed = Counter(_words(' '.join(
        t.text or '' for row in rows.values() for t in row.iter(qn('w:t')))))
    return not Counter(_words(dropped.get('text'))) - printed


class WCMTemplateGenerator(AdministrativeActivitiesSection, AppendixSection,
                          BibliographySection, BoardCertificationSection,
                          ClinicalPracticeSection, EducationSection,
                          HonorsSection, LeadershipSection, LicensureSection,
                          MembershipsSection, MentoringSection,
                          OtherEducationSection, PassthroughSection,
                          PatentsSection, PersonalDataSection,
                          PositionsSection, PostdocTrainingSection,
                          PresentationsSection, ResearchSummarySection,
                          ResearchSupportSection, ResearcherProfilesSection,
                          ServiceSection, TeachingSection):
    """
    Generates WCM Word documents from enriched CV data.
    """

    # Which entry each written row renders (#534). `__init__` and every
    # `generate` set a fresh one; this default only serves an instance built
    # without `__init__`, and records nothing.
    _row_receipts: RowReceiptLedger = DiscardingLedger()

    def __init__(self, template_path: str | None = None, verbose: bool = True,
                 emit_track_changes: bool = True, emit_comments: bool = False,
                 strip_template_instructions: bool = True,
                 recover_unrendered_records: bool = True,
                 llm_usage: LlmUsage | None = None,
                 supplementary_subpoints: bool = False,
                 answers: RenderAnswers | None = None):
        # Priced result of every call_llm this render makes (geographic scope,
        # appendix reclassification). The caller passes its own to read the
        # total back; run_stage6 returns a path, so there is no other channel
        # for it (#1177).
        self.llm_usage = llm_usage if llm_usage is not None else LlmUsage()
        # Find a valid template path
        self.template_path = self._find_template(template_path)
        self.verbose = verbose
        self.doc = None

        # When True, drop the WCM template's leading gray "instruction box"
        # (table[0]) from the generated document. That box is template
        # scaffolding baked into the .docx, not extracted CV content, so the
        # Stage 2 entry filter never sees it — it has to be removed here.
        self.strip_template_instructions = strip_template_instructions

        # Output-rendering options (issue #153). Defaults mirror the Run model
        # column defaults: track changes ON, classification comments OFF.
        # When emit_track_changes is False, insertions/deletions render as plain
        # runs (final text only) so the document stays valid and readable.
        # When emit_comments is False, no commentReference is emitted and no
        # comments.xml part is created.
        self.emit_track_changes = emit_track_changes
        self.emit_comments = emit_comments

        # Post-render safety net (#221): after all sections render, re-emit
        # record lines of fused multi-record entries that provably did not
        # surface anywhere in the document (the structured-fields-only render
        # paths keep the extracted record and drop the remainder).
        self.recover_unrendered_records = recover_unrendered_records

        # #1205: an entry's prose no section renders, written under it as a
        # tracked deletion (stage6/supplementary.py). Off unless asked for
        # here; `run_stage6`, the entry both drivers use, asks by default. A
        # deletion means nothing without track changes, so it also needs
        # emit_track_changes.
        self.supplementary_subpoints = supplementary_subpoints
        # The appointment-title duties the positions writer wrote as
        # sub-points, each with its row, which the sub-point pass and the
        # #221 recovery read as rendered; the planned sub-points' lines as
        # the CV wrote them (`SubPoint.source_lines`), which the recovery
        # reads only as a record line, of any entry, that is no record of its
        # own and that they are part of (`supplementary.held_by_subpoint`);
        # and the entries either was written for, which the overflow skips.
        self._subpoint_lines: list[str] = []
        self._subpoint_prose: list[str] = []
        self._subpoint_entry_ids: set[int] = set()
        # Whose each written sub-point is, for the render-warnings sidecar.
        self._subpoint_placements: list[supplementary.SubpointPlacement] = []
        # Tables of a code the sub-points exclude, whatever code the entries
        # written into them carry: Journal Reviewing (Q4D), which also takes
        # the Q2 entries `_route_q2_entries` reroutes there.
        self._subpoint_excluded_tables: list[BaseOxmlElement] = []

        # CV owner location context for geographic scope classification
        self.cv_owner_location = None

        # Track changes and comments
        self._comment_id = 0
        self._revision_id = 0
        self._comments = []  # Store comments to add to comments.xml

        # What the #820 pre-render pass withheld this run -- set by generate();
        # empty means no notice and no comment. Per-instance, never shared.
        self._pii_result = PiiPassResult()
        # Entry indexes whose non-withheld residual rendered in the Appendix
        # (#848); the withheld comment names "Appendix" for their items.
        self._appendix_withheld_entry_indexes: set[int] = set()

        # Content overflow tracking: entries where extraction lost significant content
        self._overflow_entries = []  # List of (entry, para, taxonomy_code) tuples

        # Appendix entries pending reconsideration
        self._appendix_pending = []  # List of (entry, coverage_pct) tuples

        # Per-section render failures caught by _render_section (#565): one
        # dict per isolated section that raised, merged into the
        # render-warnings sidecar ahead of the self-check findings. Reset at
        # the top of generate(), declared here for typing/reuse across renders.
        self._section_failures: list[dict[str, Any]] = []

        # Record lists fan-out kept whole that `_validate_output` checks
        # against the rendered document (#1187). Set by
        # `_group_entries_by_code`, declared here for typing/reuse.
        self._declined_lists: list[DeclinedList] = []

        # Grant entries `_create_grant_table` declined as too sparse (#839),
        # and mentee entries named only by an award title (#1702) --
        # appended to `unmapped_entries` at `generate()`'s Appendix fill so
        # they still reach the Appendix and the `renderer_declined` warning
        # instead of vanishing. Reset at the top of generate(), declared here
        # for typing/reuse across renders.
        self._declined_grant_entries: list[dict] = []

        # Taxonomy codes owned by a section that raised (#842): removed from
        # mapped_codes before the unmapped sweep so a failed section's
        # entries fall to the Appendix instead of vanishing. Reset alongside
        # _section_failures.
        self._failed_section_codes: set[str] = set()

        # The render's model answers; the caller's own when it renders again.
        self._answers = answers if answers is not None else RenderAnswers()

        # Statistics
        # Tables already cleared this render, held as the `CT_Tbl` elements
        # themselves. Guards against one filler wiping another's rows when both
        # resolve to the same table (#454). Not `id(table._element)`: lxml frees
        # a proxy nobody references, so a later lookup of the same table builds
        # a new proxy with a different id. Holding the element keeps its proxy
        # alive, so every later lookup returns this very object.
        self._cleared_tables: set[CT_Tbl] = set()
        # Body paragraphs `_insert_bulleted_entry` wrote this render. A header
        # anchor must never resolve to one of them (#548): an ALL-CAPS bullet
        # (the writer does not bold, but the shape test accepts bold too) would pass `_find_header_paragraph`'s shape test.
        self._bullet_paras = set()
        # (text, lines) of paragraphs the #1205 planner's haystack reads as
        # those lines (`_rendered_output_lines(joined_as_lines=True)`): a joined
        # entry paragraph (#2019), a citation without #1570's additions
        # (`_plan_citation_as`), a Mentoring Period cell without its class-of
        # phrase (`_plan_period_as`, #2004). Keyed by element, as
        # `_bullet_paras` is.
        self._planner_lines: dict[BaseOxmlElement, tuple[str, tuple[str, ...]]] = {}
        # Which entry each written row renders (#534); fresh per render.
        self._row_receipts = RowReceiptLedger()
        self.stats = {
            'sections_filled': 0,
            'entries_inserted': 0,
            'tables_populated': 0,
            'target_names_bolded': 0,
            'comments_added': 0,
            'track_changes_added': 0,
            'overflow_bullets_added': 0,
            'overflow_to_appendix': 0,
            'appendix_segments_reconsidered': 0,
            'unrendered_records_recovered': 0,
            GEO_SCOPE_FAILURE_STAT: 0,
            RECLASSIFY_FAILURE_STAT: 0,
        }

    def _find_template(self, template_path: str | None = None) -> str:
        """Find a valid template file."""
        if template_path and os.path.exists(template_path):
            return template_path

        # Try primary template
        if TEMPLATE_PATH.exists():
            return str(TEMPLATE_PATH)

        # Try fallbacks
        for fallback in FALLBACK_TEMPLATES:
            if fallback.exists():
                return str(fallback)

        raise FileNotFoundError(
            f"Could not find WCM template. Tried:\n"
            f"  - {TEMPLATE_PATH}\n"
            f"  - {FALLBACK_TEMPLATES}"
        )

    def _correct_mismatch_if_needed(self, entry: dict, assigned_code: str,
                                    decisions: list[RerouteDecision] | None = None) -> str:
        """Correct taxonomy code routing when hierarchy mismatch flag indicates a likely misclassification.

        Conservative correction rules:
        - Same-family reroutes (e.g., K3→K1): applied only when every expected
          code renders in one WCM section, and the pair is not one the
          taxonomy warns about (`_TAXONOMY_WARNED_CONFUSIONS`). A heading that
          names codes in several sections ("Committees" -> P, Q2, O) does not
          say which one it means, and the longest-code pick only favoured the
          two-character code (#946 item 3: 200 corpus reroutes, most wrong).
          Nor when the record fills a field that makes it the assigned code's
          kind (`_SAME_FAMILY_KIND_FIELDS`: a chapter's book, EBYSBC E18).
        - Cross-family reroutes (e.g., C→K1): only applied when the LLM's confidence
          was low (< 0.7), since the content analysis may have been uncertain,
          and `_cross_family_refusal` finds no reason to refuse: a mentee
          never becomes an owner record, and the record's stage-4 fields
          must fit the target's renderer (`_fields_fit_reroute_target`):
          mentee, course and committee records rerouted to S8 rendered as
          bare numbered items, 28 of them on 2 of 10 CVs (class 3,
          AUTOPSY-s7ab-batch-2026-10-02).
          Nor when the heading, read by the flagger's current table, names
          the assigned code after all, or when the move would drop a field
          the assigned code's renderer writes and the target's does not
          (`_fields_lost_in_reroute`, #1428), or when the record fills a
          field marking it as the assigned code's kind
          (`_CROSS_FAMILY_KIND_FIELDS`: a committee's name, SIYORB 462).
        - Never: a status-routed code (`_STATUS_ROUTED_CODES`, S7), or a
          heading whose expected codes tie across WCM sections
          (`_pick_mismatch_target`) (#946).

        Every reroute applied, and every one refused for the record's fields
        or kind, is appended to *decisions* (`reroute_warnings` turns them
        into render-warnings records).

        Returns:
            The (possibly corrected) taxonomy code to use for routing.
        """
        if not entry.get('hierarchy_mismatch_flag') or assigned_code in _STATUS_ROUTED_CODES:
            return assigned_code

        detail = entry.get('hierarchy_mismatch_detail', {})
        expected_codes = detail.get('expected_codes', [])
        if not expected_codes:
            return assigned_code

        best_expected = _pick_mismatch_target(expected_codes)

        # Check if correction would change the WCM section (None: no target)
        assigned_section = TAXONOMY_TO_SECTION.get(assigned_code)
        expected_section = TAXONOMY_TO_SECTION.get(best_expected)
        if not expected_section or assigned_section == expected_section:
            return assigned_code

        # Same family: LLM got the broad category right, hierarchy knows the sub-type
        assigned_family = assigned_code[0] if assigned_code else ''
        expected_family = best_expected[0] if best_expected else ''
        confidence = entry.get('taxonomy_confidence', 1.0)

        if assigned_family == expected_family:
            if ((assigned_code, best_expected) in _TAXONOMY_WARNED_CONFUSIONS
                    or len({TAXONOMY_TO_SECTION.get(code) for code in expected_codes}) > 1):
                return assigned_code
            if _holds_assigned_kind_fields(entry, assigned_code, best_expected):
                _record_reroute(decisions, entry, assigned_code, best_expected,
                                REROUTE_REFUSED_FIELDS)
                return assigned_code
            if self.verbose:
                logger.info(f"    Mismatch correction: {assigned_code}→{best_expected} "
                      f"(same family, hierarchy-guided) [{entry.get('text', '')[:60]}...]")
            entry['taxonomy_code_original'] = assigned_code
            entry['taxonomy_code'] = best_expected
            _record_reroute(decisions, entry, assigned_code, best_expected,
                            REROUTE_ACCEPTED_SAME_FAMILY)
            return best_expected

        # Cross-family: only if LLM confidence was low
        if confidence < 0.7:
            refusal = _cross_family_refusal(entry, assigned_code, best_expected)
            if refusal is not None:
                logger.info("    Mismatch correction refused: %s→%s (cross-family, %s) "
                            "[element_idx_start %s]", assigned_code, best_expected,
                            refusal, entry.get('element_idx_start'))
                _record_reroute(decisions, entry, assigned_code, best_expected, refusal)
                return assigned_code
            if self.verbose:
                logger.info(f"    Mismatch correction: {assigned_code}→{best_expected} "
                      f"(cross-family, low confidence {confidence:.2f}) [{entry.get('text', '')[:60]}...]")
            entry['taxonomy_code_original'] = assigned_code
            entry['taxonomy_code'] = best_expected
            _record_reroute(decisions, entry, assigned_code, best_expected,
                            REROUTE_ACCEPTED_CROSS_FAMILY)
            return best_expected

        return assigned_code

    def _merge_stage_5c_entries(self, base_entries: list[dict], stage_5c_entries: list[dict]) -> list[dict]:
        """Merge Stage 5c K-code entries as overrides into base entries.

        Stage 5c contains only K-code entries with LLM formatting.
        We replace matching K-code entries in base with the Stage 5c versions.

        Args:
            base_entries: Full entry list from Stage 5/5b/4
            stage_5c_entries: K-code entries from Stage 5c (override layer)

        Returns:
            Merged entry list with K-codes from Stage 5c
        """
        # Build lookup for Stage 5c entries by element_idx_start (unique identifier)
        stage_5c_by_idx = {}
        for entry in stage_5c_entries:
            idx = entry.get('element_idx_start')
            if idx is not None:
                stage_5c_by_idx[str(idx)] = entry

        # Replace K-code entries in base with Stage 5c versions
        merged = []
        k_codes = {'K1', 'K2', 'K3', 'K4', 'K5'}
        replaced_count = 0

        for entry in base_entries:
            code = entry.get('taxonomy_code', '')
            idx = str(entry.get('element_idx_start', ''))

            if code in k_codes and idx in stage_5c_by_idx:
                # Replace with Stage 5c version
                merged.append(stage_5c_by_idx[idx])
                replaced_count += 1
            else:
                merged.append(entry)

        if self.verbose and replaced_count > 0:
            logger.info(f"  Replaced {replaced_count} K-code entries with Stage 5c formatted versions")

        return merged

    # Distinctive header of the WCM template's gray instruction box. This
    # phrase never appears in real CV content, so a substring match on it
    # uniquely identifies the box and nothing else.
    _INSTRUCTION_BOX_SIGNATURE = "when preparing the wcm cv template"

    def _is_instruction_box_table(self, tbl: Table) -> bool:
        """True when `tbl` is the WCM template's gray "instruction box" —
        matched by its distinctive header text rather than by index, so a
        real content table is never mistaken for it.

        Shared by `_remove_instruction_box` (deletes it) and
        `_rendered_output_lines` (round 4, A5IZ6Q: can be asked to skip it
        entirely rather than reading its boilerplate as rendered content).
        """
        text = " ".join(
            cell.text for row in tbl.rows for cell in row.cells
        ).lower()
        return self._INSTRUCTION_BOX_SIGNATURE in text

    def _remove_instruction_box(self) -> None:
        """Remove the leading gray "instruction box" table(s) from self.doc.

        The box is a shaded table baked into the template that tells the author
        how to fill it in ("When preparing the WCM CV template ... delete this
        instruction box"). We match it by its distinctive header text rather
        than by index so real content tables are never touched.
        ponytail: signature-substring match on one table; upgrade to a phrase
        set only if a future template ships a differently-worded box.
        """
        removed = 0
        for tbl in list(self.doc.tables):
            if self._is_instruction_box_table(tbl):
                tbl._element.getparent().remove(tbl._element)
                removed += 1
        if removed and self.verbose:
            logger.info(f"Removed {removed} WCM-template instruction box(es)")

    def _load_cv_owner_location_from_stage4(self, document_uid: str, cv_owner_location: dict[str, Any]) -> dict[str, Any]:
        stage4_dir = Path(__file__).parent / "outputs" / "stage_4_field_extraction"
        stage4_candidates = list(stage4_dir.glob(f"*{document_uid}*_fields.json"))
        if stage4_candidates:
            try:
                with open(stage4_candidates[0], 'r', encoding='utf-8') as f:
                    stage4_data = json.load(f)
                cv_owner_location = stage4_data.get('cv_owner_location', {})
                if cv_owner_location and cv_owner_location.get('inference_success') and self.verbose:
                    logger.info("Loaded cv_owner_location from Stage 4 output")
            except (OSError, ValueError) as e:
                # Non-fatal: geographic-scope classification just falls back to its
                # default. Still say so -- a permission error or a truncated stage-4
                # JSON should not vanish without a trace. Only file and JSON errors
                # are expected here; a code bug must surface, not read as a missing
                # file (#531 review).
                if self.verbose:
                    logger.warning("Could not load cv_owner_location from Stage 4: %s", redacted_error_label(e))
                    logger.debug("Could not load cv_owner_location from Stage 4: %s", e)
        return cv_owner_location

    def _resolve_original_doc_path(
            self, document_uid: str, original_doc_path: str | None,
            discover_original_doc: bool = True,
    ) -> str | None:
        """The original document path if not already given, or None.

        Both drivers pass one since #550, so this guess is reached only by a
        direct generate() call without it. Anchored on the module-relative
        `SAMPLE_CV_DIR` constant plus the process CWD, instead of a stack of
        brittle '..'/.parent chains that broke silently on any restructure.

        `discover_original_doc=False` skips the guess entirely (#732): the
        result is then exactly what the caller passed, so the render cannot
        depend on the launch directory or checkout. Default True keeps every
        other caller unchanged.

        Split out of `generate()` as a PURE move (#820 R3, §3.2); the
        `discover_original_doc` early return is the only addition.
        """
        if original_doc_path or not discover_original_doc:
            return original_doc_path
        possible_paths = [
            SAMPLE_CV_DIR / f"{document_uid}.docx",
            SAMPLE_CV_DIR / f"{document_uid}.doc",
            Path('data/sample_cvs/word') / f"{document_uid}.docx",  # relative to CWD
        ]
        for path in possible_paths:
            if path.exists():
                original_doc_path = str(path.resolve())
                if self.verbose:
                    logger.info(f"Found original document: {original_doc_path}")
                break
        else:
            if self.verbose:
                logger.info(f"No original document found for {document_uid} in "
                            f"{SAMPLE_CV_DIR} or ./data/sample_cvs/word")
        return original_doc_path

    def _load_research_summary_data(
            self, research_summary_path: str | None, input_path: str,
            document_uid: str) -> dict | None:
        """Stage 4.5 research-summary JSON, given explicitly or auto-found
        next to `input_path`; None when neither exists.

        Split out of `generate()` as a PURE move (#820 R3, §3.2): identical
        body, no behaviour change.
        """
        if research_summary_path and os.path.exists(research_summary_path):
            with open(research_summary_path, 'r', encoding='utf-8') as f:
                research_summary_data = json.load(f)
            if self.verbose:
                logger.info(f"Loaded research summary from Stage 4.5: {research_summary_path}")
            return research_summary_data

        # Try to find it automatically
        input_dir = Path(input_path).parent.parent
        auto_summary_path = input_dir / "stage_4_5_research_summary" / f"{document_uid}_research_summary.json"
        if auto_summary_path.exists():
            with open(auto_summary_path, 'r', encoding='utf-8') as f:
                research_summary_data = json.load(f)
            if self.verbose:
                logger.info(f"Auto-loaded research summary from: {auto_summary_path}")
            return research_summary_data
        return None

    def _group_entries_by_code(
        self, entries: list[dict[str, Any]]
    ) -> dict[str, list[dict[str, Any]]]:
        """Group entries by taxonomy code, applying mismatch corrections.

        Split out of what #843 landed as `_group_and_dedup_entries` (itself
        a pure move out of `generate()`, #565 §3.2a) so the #820 piece-2 PII
        deny pass can run on the freshly-grouped `entries_by_code`, between
        this and `_dedup_grouped_entries` below -- a near-duplicate dedup is
        about to drop is still re-scanned by `_recover_unrendered_records`
        (`stage6/pii_pass.py`), so it needs its own strip too, before dedup
        ever removes it.

        #983: an entry whose stage-4 records sit under a key the schema does
        not define is first fanned out into one entry per record
        (`stage6/fan_out.py`), so grouping, the PII pass and dedup all see the
        records individually.
        """
        entries_by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
        mismatch_corrections = 0
        reroutes: list[RerouteDecision] = []
        precollegiate_moved: list[object] = []
        bare_mentees_resolved: list[tuple[object, str]] = []
        leadership_moved: list[tuple[object, tuple[int, int]]] = []
        grant_reviews_moved: list[object] = []
        honors_moved: list[object] = []
        credentials_moved: list[tuple[object, str, str]] = []
        self._declined_lists = []
        # MOCDRL-01: an award's own closed dates beat the project's open end
        # stage 4 copied onto it; read before fan-out splits the entry's text.
        entries = close_open_award_ends(entries, STAGE4_RECORDS_KEY)
        entries = fan_out_multi_record_entries(
            entries, FIELD_SCHEMAS, warnings=self._section_failures,
            records_key=STAGE4_RECORDS_KEY, declined=self._declined_lists)
        mentee_siblings = _mentee_sibling_codes(entries)
        coded: list[tuple[dict[str, Any], str]] = []
        for entry in entries:
            code = normalize_retired_code(entry)
            if is_non_seat_pin(entry):
                _carry_non_seat_fields(entry)
            elif is_credential_pin(entry):
                _carry_credential_fields(entry, code, record_line(entry))
            else:
                code = self._correct_mismatch_if_needed(entry, code, reroutes)
            code = _route_precollegiate_education(entry, code, precollegiate_moved)
            code = _route_bare_mentee(entry, code, mentee_siblings, bare_mentees_resolved)
            code = _route_d2_leadership_title(entry, code, leadership_moved)
            code = _route_p_grant_review(entry, code, grant_reviews_moved)
            code = _route_honor_listed_as_funding(entry, code, honors_moved)
            code = _route_credential_listed_as_licence(entry, code, credentials_moved)
            if code != entry.get('taxonomy_code', 'T'):
                mismatch_corrections += 1
            entries_by_code[code].append(entry)
            coded.append((entry, code))
        self._section_failures.extend(reroute_warnings(reroutes))
        self._section_failures.extend(precollegiate_reroute_warnings(precollegiate_moved))
        self._section_failures.extend(bare_mentee_resolution_warnings(bare_mentees_resolved))
        self._section_failures.extend(d2_leadership_reroute_warnings(leadership_moved))
        self._section_failures.extend(p_grant_review_reroute_warnings(grant_reviews_moved))
        self._section_failures.extend(honor_listed_as_funding_warnings(honors_moved))
        self._section_failures.extend(credential_reroute_warnings(credentials_moved))
        self._section_failures.extend(outcome_mentee_warnings(annotate_outcome_mentees(coded)))
        mark_interrupted_mentee_headings(coded)
        consume_institution_headings(coded, entries_by_code, _is_heading_shaped, warnings=self._section_failures)

        if self.verbose:
            logger.info(f"Taxonomy codes found: {sorted(entries_by_code.keys())}")
            if mismatch_corrections > 0:
                logger.info(f"  Hierarchy mismatch corrections applied: {mismatch_corrections}")
        return entries_by_code

    def _dedup_grouped_entries(
        self, entries_by_code: dict[str, list[dict[str, Any]]]
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
        """Snapshot `entries_by_code` pre-dedup, then deduplicate within each
        taxonomy-code group. Second half of what #843 landed as
        `_group_and_dedup_entries` (see `_group_entries_by_code` for the
        first half and why the two were split). Behaviour unchanged.

        Returns (entries_by_code, pre_dedup_entries_by_code, dedup_decisions).
        ``pre_dedup_entries_by_code`` is the snapshot the #221 recovery pass
        scans: dedup keeps the longer near-duplicate, which can eat a unique
        record line fused into the dropped entry, so recovery needs the
        pre-dedup groups to re-verify against.
        """
        pre_dedup_entries_by_code = {code: list(group)
                                     for code, group in entries_by_code.items()}
        total_deduped = 0
        dedup_decisions: list[dict[str, Any]] = []
        document = [entry for group in pre_dedup_entries_by_code.values()
                    for entry in group]
        dropped_ids: set[int] = set()
        for code in list(entries_by_code.keys()):
            before = len(entries_by_code[code])
            date_aware = code in _DATE_AWARE_DEDUP_CODES
            group_decisions: list[dict[str, Any]] = []
            entries_by_code[code] = deduplicate_entries(
                entries_by_code[code], verbose=self.verbose,
                require_date_overlap=date_aware,
                decisions=group_decisions, code=code, document=document,
                dropped_ids=dropped_ids)
            for decision in group_decisions:
                decision["code"] = code
            dedup_decisions.extend(group_decisions)
            removed = before - len(entries_by_code[code])
            if removed > 0:
                total_deduped += removed
        total_deduped += deduplicate_record_groups(entries_by_code, dedup_decisions,
                                                   dropped_ids)
        pairs = [(decision, *decision.pop(DEDUP_PAIR_KEY)) for decision in dedup_decisions]
        self._dedup_pairs = restore_kept(pairs, entries_by_code, pre_dedup_entries_by_code)
        dedup_decisions = [decision for decision, _dropped, _kept in self._dedup_pairs]
        if self.verbose and total_deduped > 0:
            logger.info(f"  Deduplicated: {total_deduped} near-duplicate entries removed")

        return entries_by_code, pre_dedup_entries_by_code, dedup_decisions

    def _group_and_cut_entries(
        self, entries: list[dict[str, Any]]
    ) -> dict[str, list[dict[str, Any]]]:
        """`_group_entries_by_code`, then `_run_pii_deny_pass` on the groups,
        then the #983 date-led split (`_split_date_led_groups`), in that order:
        the PII pass must see stage 2's tabs, as on dev (#983 review round 2)."""
        entries_by_code = self._group_entries_by_code(entries)
        self._run_pii_deny_pass(entries_by_code)
        _split_date_led_groups(entries_by_code)
        return entries_by_code

    def _run_pii_deny_pass(
        self, entries_by_code: dict[str, list[dict[str, Any]]]
    ) -> None:
        """Run the pre-render PII deny pass over every entry, every code,
        and store its result onto `self._pii_result`.

        #820 piece 2: called from `generate()` on the freshly-grouped
        `entries_by_code`, BEFORE `_dedup_grouped_entries`'s pre-dedup
        snapshot -- a near-duplicate dedup is about to discard is still
        re-scanned by `_recover_unrendered_records` (`stage6/pii_pass.py`),
        so it needs this pass's strip too. Scope comes from the SAME
        routing set the appendix batch is built from. Read by the notice,
        the comment on it, and `_fill_personal_data`'s docx recovery (which
        appends).
        """
        self._pii_result = run_pii_pass(
            entries_by_code, routed_codes=RENDER_ROUTED_CODES,
            section_names=TAXONOMY_TO_SECTION)
        self._appendix_withheld_entry_indexes = set()

    def _drop_recovered_row_duplicates(
        self, entries: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Filter a structurally recovered table row (#420) out of `entries`
        when every non-trivial value cell of its own raw text is already
        printed somewhere in the document ALREADY rendered (A5IZ6Q).

        Split out of `generate()` (#3.2a) purely so the lookup this needs
        doesn't grow that function further -- the filtering itself is new
        with this method, not a relocation.

        `recover_unclaimed_table_rows` (stage_2_entry_extraction.py) emits
        one entry per table row no delimiter claimed, independently of
        whatever delimiter DID claim the surrounding table -- so a wide,
        multi-row table delimiter (one grant's whole label/value block) and
        the individual rows inside it can both survive as separate entries
        under different taxonomy codes, and each single-field recovered row
        is otherwise a verbatim duplicate of content the reader already saw.
        `deduplicate_entries` never sees the pair (parent and row land in
        different taxonomy-code groups) and `segment_already_rendered` is
        tuned for a segment against its OWN entry's `extracted_fields`, not
        an unrelated entry's raw text -- see `recovered_row_already_rendered`
        (`stage6/dedup.py`) for the actual check.

        Round 3 (simplify, per-parent scoping removed): earlier rounds first
        scoped a row to the one parent entry its raw text came from, then
        confirmed that SAME parent's own rendered block. Content loss was
        still reachable through it -- two grants sharing an agency could
        resolve to the same rendered block, so a grant whose own table
        rendered nothing for a field could still lose its recovered row to
        a same-agency sibling's render. `recovered_row_already_rendered` is
        provenance-blind by design: it asks only whether the row's own value
        is printed anywhere in the document already rendered (never the
        Appendix, not yet written), which is the actual guarantee this drop
        needs and cannot lose content the reader hasn't already seen it.

        Round 4 (content-loss fix): this call excludes the WCM template's own
        gray instruction box from that "already rendered" haystack, which
        `generate()` deletes only much later (after every content-search fill
        has run -- see `_remove_instruction_box`'s call site). Before this
        fix, a recovered row whose value happened to match the box's own
        prompt text (it literally reads "...enter 'Not Applicable' or
        'N/A'"... "'Local' refers to..." ... "04/2022") was vouched for by
        the box, dropped here, and then the box itself was deleted before
        save -- the value then appeared nowhere in the output. Excluding the
        box can only ever make this drop MORE conservative (fewer false
        "already rendered" verdicts), never less, so it cannot itself cause
        content loss. `_recover_unrendered_records` (the other
        `_rendered_output_lines` caller, below) does not opt into this
        exclusion: its own box-text-vouching exposure predates this branch
        entirely and is unaudited, out-of-scope blast radius for this fix.
        """
        rendered_lines = self._rendered_output_lines(exclude_instruction_box=True)
        return [e for e in entries
                if not recovered_row_already_rendered(e, rendered_lines)]

    def _m1_appendix_entries(self, entries_by_code: dict[str, list[dict]], mapped_codes: set[str],
                             research_summary_data: dict | None) -> list[dict]:
        """M1 entries a rendered research summary leaves off the page, bound for
        the Appendix in source order. Empty unless `_summary_paraphrases_m1`.

        Two kinds. Every entry stage 3b's T-validation recoded from T
        (AUTOPSY-s7ab-batch-2026-10-02 class 11). And every record
        (`_m1_record_ids`) that no part of the document rendered so far carries,
        the summary paragraph included (AUTOPSY-EBYSBC-batch-2026-10-02 E27: a
        generated summary that never mentions a position or a project). The
        render check is `m1_record_rendered`: a record that surfaces as a
        whole, verbatim or by token overlap with one output line, stays out,
        and so does one too short to verify, so the Appendix never repeats
        what the reader already sees. One fragment no longer vouches for the
        record (#1429): its date-and-department fragment matched appointment
        rows and its title matched a summary sharing its topic words. Prose M1
        entries are what the summary restates; they stay out too.
        """
        m1_entries = entries_by_code.get('M1', [])
        if not m1_entries or not _summary_paraphrases_m1(mapped_codes, research_summary_data):
            return []
        lines = self._rendered_output_lines(exclude_instruction_box=True, include_tracked_insertions=True)
        haystack = "\x00".join(_squash(line) for line in lines)
        line_token_sets = [set(_RENDER_TOKEN_RE.findall(_norm(line))) for line in lines]
        line_pair_sets = [token_pairs(line) for line in lines]
        record_ids = _m1_record_ids(m1_entries)
        return [entry for entry in m1_entries
                if is_t_validation_recoded_m1(entry)
                or (id(entry) in record_ids
                    and m1_record_rendered(str(entry.get('text') or ''), haystack,
                                           line_token_sets, line_pair_sets) is False)]

    def generate(self, input_path: str, output_path: str | None = None, research_summary_path: str | None = None,
                 original_doc_path: str | None = None, discover_original_doc: bool = True) -> str:
        """
        Main entry point: Generate WCM document from pipeline output.

        Each stage output is self-contained with complete state, so Stage 6
        simply reads from the latest stage output (5c > 5b > 5 > 4).

        Args:
            input_path: Path to pipeline JSON output (Stage 5c/5b/5/4)
            output_path: Optional output path
            research_summary_path: Optional path to Stage 4.5 research summary JSON
            original_doc_path: Optional path to original Word document (for fallback email extraction)

        Returns:
            Path to generated document
        """
        # Reset per-render section-failure tracking (#565) and the sub-point
        # placements -- a generator instance can render more than once, and a
        # failure or placement from a prior render must never leak into this one's sidecar.
        self._section_failures, self._failed_section_codes, self._declined_grant_entries, self._subpoint_placements = [], set(), [], []
        self._row_receipts = RowReceiptLedger()
        # An A entry's ORCID iD for the S0 renderer, set by _fill_personal_data (#817).
        self._a_researcher_profiles = []

        # Load input data - each stage output is self-contained
        with open(input_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        document_uid = data.get('document_uid', 'unknown')
        entries = data.get('entries', [])
        cv_owner = data.get('cv_owner', {})
        cv_owner_location = data.get('cv_owner_location', {})

        # If cv_owner_location not in input file, try to load from Stage 4 output
        if not cv_owner_location or not cv_owner_location.get('inference_success'):
            cv_owner_location = self._load_cv_owner_location_from_stage4(document_uid, cv_owner_location)

        # Store location context for geographic scope classification
        self.cv_owner_location = cv_owner_location if cv_owner_location and cv_owner_location.get('inference_success') else None
        if self.cv_owner_location and self.verbose:
            metro = self.cv_owner_location.get('metro_area', '')
            primary = self.cv_owner_location.get('primary_location', {})
            if primary:
                logger.info(f"CV Owner Location: {primary.get('city', '')}, {primary.get('state', '')} (metro: {metro})")

        # Original-document discovery and the Stage 4.5 research-summary load are
        # lifted out to their own helpers (#820 R3, pure moves -- §3.2): identical bodies, no behaviour change.
        original_doc_path = self._resolve_original_doc_path(
            document_uid, original_doc_path, discover_original_doc)
        research_summary_data = self._load_research_summary_data(
            research_summary_path, input_path, document_uid)

        if self.verbose:
            logger.info(f"\n{'='*60}")
            logger.info(f"Stage 6: WCM Template Generation - {document_uid}")
            logger.info(f"{'='*60}")
            logger.info(f"Total entries: {len(entries)}")

        # Group entries by taxonomy code (#843, split into
        # _group_entries_by_code / _dedup_grouped_entries so the #820
        # piece-2 PII deny pass can run between them -- see
        # _run_pii_deny_pass's docstring for why the ordering matters). The
        # #983 date-led split runs after that pass, on the already-cut text.
        entries_by_code = self._group_and_cut_entries(entries)
        entries_by_code, pre_dedup_entries_by_code, dedup_decisions = \
            self._dedup_grouped_entries(entries_by_code)

        # Load template, and record it as shipped: which slots end up empty is read against this (#1942).
        self.doc = Document(self.template_path)
        template_snapshot = snapshot_template(self.doc.element.body)

        # Flatten all entries for fallback searches
        all_entries = [entry for entries in entries_by_code.values() for entry in entries]

        # Fill each section. _fill_personal_data is FATAL and stays outside
        # the boundary below by deliberate judgement call (#565): a document
        # with no owner on it is worse than a failed run, so its raise still
        # propagates out of generate() and no docx is written. Every other
        # section -- including passthrough and the appendix below -- runs
        # through _render_section, so one section raising costs that section
        # only; the rest still render and the run still produces a document.
        self._fill_personal_data(entries_by_code.get('A', []), cv_owner, document_uid, all_entries, original_doc_path,
                                 records_key=STAGE4_RECORDS_KEY)

        # (label, codes, callable), SAME order as the flat dispatch this
        # replaced (order pinned by test_stage6_section_boundary.py); codes are dropped from mapped_codes on failure (#842).
        section_dispatch: list[tuple[str, frozenset[str], Callable[[], Any]]] = [
            ('researcher_profiles', frozenset({'S0'}), lambda: self._fill_researcher_profiles(entries_by_code.get('S0', []) + self._a_researcher_profiles)),  # S0 section for ORCID, etc.; plus an A entry's ORCID (#817)
            ('education', frozenset({'B1'}), lambda: self._fill_education(entries_by_code.get('B1', []))),  # B1 = Academic Degrees only
            ('other_education', frozenset({'B2'}), lambda: self._fill_other_education(entries_by_code.get('B2', []))),  # B2 = Other Educational Experiences
            ('postdoc_training', frozenset({'C', 'C1', 'C2', 'C3'}), lambda: self._fill_postdoc_training(entries_by_code, all_entries, cv_owner)),
            ('positions', frozenset({'D1', 'D2', 'D3'}), lambda: self._fill_positions(entries_by_code)),
            ('licensure', frozenset({'F1'}), lambda: self._fill_licensure(entries_by_code.get('F1', []))),  # F1 = Licensure
            ('board_certification', frozenset({'F2'}), lambda: self._fill_board_certification(entries_by_code.get('F2', []))),  # F2 = Board Certification
            ('honors', frozenset({'H'}), lambda: self._fill_honors(entries_by_code.get('H', []))),  # H = Honors and Awards
            ('memberships', frozenset({'I'}), lambda: self._fill_memberships(entries_by_code.get('I', []))),  # I = Professional Memberships
            ('teaching', frozenset({'K1', 'K2', 'K3', 'K4', 'K5'}), lambda: self._fill_teaching(entries_by_code, original_doc_path)),  # K1-K5 = Teaching Activities
            ('research_summary', frozenset({'M1'}), lambda: self._fill_research_summary(research_summary_data, entries_by_code.get('M1', []))),  # Stage 4.5 output; M1 entries render verbatim when the CV has them
            ('research_support', frozenset({'M2A', 'M2B', 'M2C'}), lambda: self._fill_research_support(entries_by_code, cv_owner, document_uid)),
            # NOTE: Clinical trials now handled by _fill_research_support via M2A/M2B/M2C codes
            ('patents', frozenset({'M2D'}), lambda: self._fill_patents(entries_by_code.get('M2D', []))),
            ('mentoring', frozenset({'N1', 'N2', 'N3A', 'N3B', 'N4'}), lambda: self._fill_mentoring(entries_by_code, cv_owner=cv_owner, document_uid=document_uid)),
            ('clinical_practice', frozenset({'L1', 'L2', 'L3'}), lambda: self._fill_clinical_practice(entries_by_code)),  # L1, L2, L3 = Clinical Practice, Innovation, Leadership
            ('leadership', frozenset({'O'}), lambda: self._fill_leadership(entries_by_code.get('O', []))),  # O = Institutional Leadership
            ('administrative_activities', frozenset({'P'}), lambda: self._fill_administrative_activities(entries_by_code.get('P', []))),  # P = Administrative Committees
            ('service', frozenset({'Q1', 'Q2', 'Q3', 'Q4', 'Q4A', 'Q4B', 'Q4C', 'Q4D'}), lambda: self._fill_service(entries_by_code)),  # Q1-Q4D = Service Activities
            ('presentations', frozenset({'R'}), lambda: self._fill_presentations(entries_by_code.get('R', []))),  # R = Invited Presentations
            ('bibliography', frozenset({'S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8', 'S9'}), lambda: self._fill_bibliography(entries_by_code, cv_owner, document_uid)),
        ]
        # What each section is handed, snapshotted before any renders (#534).
        given_by_section = {label: [e for code in sorted(codes) for e in entries_by_code.get(code, [])]
                            for label, codes, _ in section_dispatch}
        # In dispatch order; research_support returns the T goals rows it placed in a grant table (#958).
        section_results = {label: self._render_section(label, fn, codes, progress=(done, len(section_dispatch)))
                           for done, (label, codes, fn) in enumerate(section_dispatch, 1)}
        research_summary_rendered = bool(section_results['research_summary'])

        # Fill passthrough sections (Employment Status, Institutional Affiliation,
        # Percent Effort) -- copied from source CV when it matches WCM (#294, #260).
        passthrough_result = self._render_section(
            'passthrough_sections', lambda: self._fill_passthrough_sections(all_entries, original_doc_path))
        consumed_ids = {id(e) for e in (passthrough_result or []) + (section_results['research_support'] or [])}

        # Add appendix for ALL unmapped content -- declined M2A/M2B/M2C
        # entries (#839) are appended at the fill below, not seeded here
        # (their code IS mapped). Local mutable copy of RENDER_ROUTED_CODES:
        # the M1 discard just below mutates it per-call, and a frozenset
        # shared across calls/runs would make that stick around (#580/#581).
        # Also drops any code a failed section owns (#842), so its entries fall to the Appendix.
        mapped_codes = set(RENDER_ROUTED_CODES) - self._failed_section_codes

        # M1 (Research Activities) entries are consumed by the Stage 4.5 research
        # summary. When that summary did NOT render (no Stage 4.5 output, empty
        # summary, or the template lacks a RESEARCH ACTIVITIES header), the M1
        # entries would otherwise render nowhere AND be excluded from the appendix
        # by being 'mapped' — a silent content loss (#317, C0ZGFW). Route them to
        # the appendix safety net instead; when it rendered, only the M1 entries it leaves out go.
        if not research_summary_rendered:
            mapped_codes.discard('M1')
        unmapped_entries = self._m1_appendix_entries(entries_by_code, mapped_codes, research_summary_data)

        # Collect ALL entries not in mapped codes, excluding passthrough-consumed ones (#294, #260) and claimed goals rows (#958).
        for code, entries in entries_by_code.items():
            if code not in mapped_codes:
                unmapped_entries.extend(e for e in entries if id(e) not in consumed_ids)
        unmapped_entries = self._drop_recovered_row_duplicates(unmapped_entries) + (section_results['bibliography'] or [])  # #420/A5IZ6Q; #446 declines

        # A stays in mapped_codes, but NOT because its entries are all consumed
        # -- that was the old assumption here and the corpus refutes it (145 of
        # 306 A entries reach no Personal Data slot, across 80 of 100 CVs).
        # Routing them here is wrong regardless: at this point the document is
        # only part-rendered, so "was this content already placed?" cannot be
        # answered yet, and the CV owner's own name banner would be appended a
        # second time. They are recovered after every section has rendered, by
        # _unconsumed_personal_data_batch.

        written_appendix_entries: list[UnmappedEntry] = []
        if unmapped_entries or self._declined_grant_entries:
            written_appendix_entries = self._render_section(
                'appendix', lambda: self._fill_appendix(unmapped_entries + self._declined_grant_entries, cv_owner)) or []

        # #1205 sub-points, then content-overflow entries as tracked-change bullets
        self._place_unrendered_prose(pre_dedup_entries_by_code)

        # Reconsider appendix entries (reclassify segments to other sections)
        # then recover unrendered records (#221, after reconsider so its
        # inserts count as rendered) -- both bullet leftover content into the
        # Appendix and report back each bullet's code and text (#531-R2 F1, #1221).
        recovered_appendix_lines = self._recover_appendix_lines(written_appendix_entries, pre_dedup_entries_by_code, cv_owner, given_by_section)
        self._finish_document(template_snapshot)

        # Determine output path
        if output_path is None:
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            output_path = str(OUTPUT_DIR / f"{document_uid}_wcm.docx")

        # Save
        self.doc.save(output_path)

        # Run post-generation validation to catch common issues. Section
        # failures caught by _render_section are merged in ahead of the
        # self-check findings (#565) -- one list feeds both the banner below
        # and the sidecar, so a missing section is never quieter than a
        # cosmetic self-check finding.
        validation_issues = self._validate_output(entries_by_code)

        # Appendix-diversion warnings (#531, #531-R2) -- see the helper's
        # own docstring for what it merges and why.
        validation_issues = _merge_appendix_diversion_warnings(
            validation_issues, written_appendix_entries, recovered_appendix_lines, research_summary_rendered, cv_owner)

        all_warnings = self._section_failures + validation_issues + self._llm_fallback_warnings()
        _log_validation_warnings(all_warnings)

        self._write_render_warnings_sidecar(output_path, document_uid, all_warnings, dedup_decisions,
                                            self._row_receipts.receipts(given_by_section))

        if self.verbose:
            self._log_generation_summary(output_path)

        return output_path

    def _finish_document(self, template_snapshot: TemplateSnapshot) -> None:
        """The passes over the whole document once every line is placed: N/A in
        each template slot nothing filled, then comments, table formatting and
        the instruction box. First, dedup's drops as tracked deletions: after
        the #221 recovery, so what it re-emits is unchanged (#2174)."""
        self._show_dedup_drops()
        # Last content written, so a slot something above fills never says N/A (#1942).
        filled = fill_empty_slots(self.doc.element.body, template_snapshot)
        logger.info("Empty template slots marked %s: %d paragraph, %d table",
                    NOT_APPLICABLE, filled.paragraphs, filled.tables)

        # Finalize comments (add to comments.xml)
        self._finalize_comments()

        # Apply vertical middle alignment to ALL table cells
        self._apply_vertical_alignment_to_all_tables()

        # Apply table styling (header background color, borders)
        self._apply_table_styling_to_all_tables()

        # Drop the WCM template's gray instruction box last, after all
        # content-search-based filling is done, so table removal can't shift
        # anything the fill logic relied on.
        if self.strip_template_instructions:
            self._remove_instruction_box()

        # Last of all: every writer and the removal above has had its say on
        # the blank paragraphs around the headings (#2140).
        evened = even_out_blank_lines(self.doc.element.body, template_snapshot)
        logger.info("Blank paragraphs added or removed around headings: %d", evened)

    def _log_generation_summary(self, output_path: str) -> None:
        """The verbose end-of-render stats block, lifted out of `generate`
        unchanged (#534, to hold §3.2a's excess-lines ratchet)."""
        logger.info(f"\n{'='*60}")
        logger.info("Generation Summary")
        logger.info(f"{'='*60}")
        logger.info(f"  Entries inserted: {self.stats['entries_inserted']}")
        logger.info(f"  Tables populated: {self.stats['tables_populated']}")
        logger.info(f"  Target names bolded: {self.stats['target_names_bolded']}")
        logger.info(f"  Track changes added: {self.stats['track_changes_added']}")
        logger.info(f"  Comments added: {self.stats['comments_added']}")
        if self.stats.get('overflow_bullets_added', 0) > 0:
            logger.info(f"  Overflow bullets added: {self.stats['overflow_bullets_added']}")
        if self.stats.get('overflow_to_appendix', 0) > 0:
            logger.info(f"  Overflow to appendix: {self.stats['overflow_to_appendix']}")
        if self.stats.get('appendix_segments_reconsidered', 0) > 0:
            logger.info(f"  Appendix segments reconsidered: {self.stats['appendix_segments_reconsidered']}")
        logger.info(f"\nSaved to: {output_path}")

    def _geo_scope_failure_warnings(self) -> list[dict[str, Any]]:
        """One sidecar WARN when any geographic-scope classification failed
        (#547), so the run doctor sees it. Empty when none failed."""
        failures = self.stats.get(GEO_SCOPE_FAILURE_STAT, 0)
        if not failures:
            return []
        return [{
            "check": GEO_SCOPE_FAILURE_STAT,
            "code": None,
            "section": "presentations/service",
            "message": (f"{failures} geographic scope classification(s) failed "
                        "and defaulted to National; the Regional/National/"
                        "International split may be wrong"),
            "evidence": [f"{GEO_SCOPE_FAILURE_STAT}={failures}"],
            "severity": "WARN",
        }]

    def _llm_fallback_warnings(self) -> list[dict[str, Any]]:
        """Sidecar WARNs for every counted LLM-fallback stat (#547, #652)."""
        return self._geo_scope_failure_warnings() + self._reclassify_failure_warnings()

    def _reclassify_failure_warnings(self) -> list[dict[str, Any]]:
        """One sidecar WARN when any appendix-entry segment reclassification
        failed (#652), so the run doctor sees it. Empty when none failed."""
        failures = self.stats.get(RECLASSIFY_FAILURE_STAT, 0)
        if not failures:
            return []
        return [{
            "check": RECLASSIFY_FAILURE_STAT,
            "code": None,
            "section": "appendix",
            "message": (f"{failures} appendix entry reclassification(s) failed or "
                        "came back incomplete; "
                        "those entries stayed in the appendix whole instead of "
                        "being split and routed to their sections"),
            "evidence": [f"{RECLASSIFY_FAILURE_STAT}={failures}"],
            "severity": "WARN",
        }]

    def _render_section(self, label: str, fn: Callable[[], Any],
                         codes: frozenset[str] = frozenset(),
                         progress: tuple[int, int] | None = None) -> Any:  # noqa: ANN401
        """Call one section-dispatch entry, isolating a raise to this section
        only (#565). Returns fn()'s result on success; on any Exception it
        logs the traceback, records a severity-carrying failure onto
        ``self._section_failures`` (merged into the render-warnings sidecar
        by generate()), returns None so the caller can fall back, and
        records *codes* -- the taxonomy codes this section owns -- onto
        ``self._failed_section_codes`` so generate() discards them from
        ``mapped_codes`` and routes them to the Appendix instead of dropping
        them (#842). Passthrough and appendix callers pass no codes:
        passthrough already falls through via its return-value fallback,
        and the appendix has none to discard.

        Never swallows: every caught exception gets both the log line and
        the record (§5.4) -- an isolated section must fail loudly, or the
        isolation trades a whole-document crash for a silent partial render,
        which is worse.

        *progress* ``(done, total)`` logs ``[done/total] sections rendered``
        once the section finishes, failed or not -- the parsed progress-bar
        contract (orchestrator PROGRESS_PATTERNS).
        """
        self._row_receipts.begin_section(label)  # rows written now are this section's (#534)
        try:
            return fn()
        except Exception as exc:
            logger.error(
                "Stage 6: section %s failed; rendering the remaining sections: %s",
                label, redacted_error_label(exc))
            logger.debug("Stage 6: section %s failed", label, exc_info=True)  # the traceback ends in str(e) (§4.7)
            evidence = [line[:200] for line in traceback.format_exc().splitlines()[-3:]]
            self._section_failures.append({
                "check": "section_render_failed",
                "code": None,
                "section": label,
                "message": f"section {label} failed: {type(exc).__name__}: {exc}",
                "evidence": evidence,
                "severity": "ERROR",
            })
            self._failed_section_codes |= codes
            return None
        finally:
            self._row_receipts.end_section()  # nor does its entry cursor (#534)
            if progress is not None:
                logger.info("[%d/%d] sections rendered", *progress)

    def _write_render_warnings_sidecar(self, output_path: str, document_uid: str,
                                        warnings: list[dict[str, Any]], dedup_decisions: list[dict[str, Any]],
                                        row_receipts: Sequence[SectionReceipt] = ()) -> None:
        """Persist the self-check + section-failure warnings and dedup
        decision trail next to the docx so the run doctor can re-emit them
        (#227/#228) — until now they only ever reached the pod log. Written
        even when empty, so the doctor can tell a clean run from a
        pre-sidecar build. Fail-soft: a sidecar failure must never fail the
        render. `row_receipts` is each section's given/written count (#534),
        which `lint_renderer_row_receipts` reads. Also records whose each
        #1205 sub-point is (`_subpoint_placements`), so the doctor counts a
        sub-point only for its own entry, and the line each paragraph cut of
        its restatement was written from (`SubpointPlacement.to_record`).
        """
        try:
            report_path = Path(output_path).with_name(
                f"{document_uid}_render_warnings.json")
            report_path.write_text(json.dumps({
                "document_uid": document_uid,
                "warnings": warnings,
                "dedup_decisions": dedup_decisions,
                "row_receipts": [receipt.to_json() for receipt in row_receipts],
                supplementary.SUBPOINT_PLACEMENTS_KEY: [
                    placement.to_record() for placement in self._subpoint_placements],
            }, indent=2))
        except Exception:
            logger.exception("could not write render-warnings sidecar")






    def _apply_vertical_alignment_to_all_tables(self):
        """Apply vertical middle alignment and paragraph spacing to ALL table cells.

        This ensures consistency across:
        - Pre-existing template table cells
        - Newly added table cells

        Sets:
        - Vertical alignment: center (middle)
        - Paragraph spacing: 4pt before and 4pt after
        """
        for table in self.doc.tables:
            if is_cviche_box(table):  # its own padding and paragraph spacing (#1388)
                continue
            for row in table.rows:
                for cell in row.cells:
                    _set_cell_vertical_alignment(cell, 'center')
                    # Set paragraph spacing for all paragraphs in cell
                    for para in cell.paragraphs:
                        _set_paragraph_spacing(para, before_pt=4, after_pt=4)

    def _apply_table_styling_to_all_tables(self):
        """Apply standard WCM table styling to ALL tables.

        Styling applied:
        - Header row (first row): Light gray background ("White, Background 1, Darker 25%" = D9D9D9)
        - All cells: Light gray borders (D9D9D9)
        """
        # Gray color for header background and borders (D9D9D9 = White, Background 1, Darker 25%)
        gray_color = "D9D9D9"

        for table in self.doc.tables:
            if not table.rows or is_cviche_box(table):  # CViche's note keeps its own lighter gray
                continue

            # Apply header row background color (first row). The PERSONAL DATA
            # table is label|value rows with no header, so its first row
            # ("Office address:") stays unshaded (faculty feedback 2026-09-15);
            # recognised by its "Work email:" cell, the same anchor
            # _write_personal_data_table_cells uses to find it.
            if not any("work email:" in c.text.lower() for r in table.rows for c in r.cells):
                for cell in table.rows[0].cells:
                    _set_cell_background(cell, gray_color)

            # Apply borders to all cells
            for row in table.rows:
                for cell in row.cells:
                    _set_cell_borders(cell, gray_color)



    def _classify_geographic_scope(self, entry: dict) -> str:
        """Classify an entry's geographic scope as Regional, National, or International.

        An entry takes the scope its CV heading names without a classifier
        call (#1579). A record fanned out of a multi-record entry keeps that
        scope unless the classifier, asked about that record alone, puts it in
        another country (EBYSBC E34). Any other entry takes the classifier's
        answer (`fan_out.record_scope`).
        """
        return record_scope(entry, self._classify_activity_scope)

    def _classify_activity_scope(self, entry: dict) -> str:
        """Classify one activity's geographic scope as Regional, National, or International.

        Two LLM steps. A body or meeting that names its own reach files there
        (`_named_reach`, #1579 item 4). Otherwise the activity is classified by
        its distance from the owner's institution(s) (`_distance_scope`), the
        prompt stage 6 has always used. Either step failing leaves the entry
        National, warned and counted (#547).
        """
        activity = self._scope_activity(entry)
        if activity is None:
            return GEO_SCOPE_DEFAULT
        if activity in self._answers.failed_scopes:
            self.stats[GEO_SCOPE_FAILURE_STAT] += 1
            return GEO_SCOPE_DEFAULT
        try:
            reach = self._named_reach(activity)
            return reach if reach is not None else self._distance_scope(activity)
        except LLMOutageError:  # provider down past the outage budget (#810): fail the run, don't degrade
            raise
        except Exception:
            # Never gated on verbose (#547): production runs are not verbose,
            # and an LLM outage would otherwise refile every presentation as
            # National with no record. The default itself is kept.
            logger.warning("Geographic scope classification failed; "
                           "defaulting to National", exc_info=True)
            self._answers.failed_scopes.append(activity)
            self.stats[GEO_SCOPE_FAILURE_STAT] += 1
            return GEO_SCOPE_DEFAULT

    def _scope_activity(self, entry: dict) -> ScopeActivity | None:
        """What the scope steps see of `entry`, or None when there is no owner
        location or nothing to classify (the entry then files National)."""
        if not self.cv_owner_location:
            return None
        fields = entry.get('extracted_fields', {}) or {}
        entry_location = fields.get('location', '') or fields.get('city', '') or ''
        entry_org = fields.get('organization', '') or fields.get('institution', '') or ''
        # A fanned-out record's own text, not its parent's (`fan_out.record_text`).
        entry_text = record_text(entry)
        location = entry_org or entry_location or entry_text[:200]
        if not location.strip():
            return None

        owner_institutions = []
        primary = self.cv_owner_location.get('primary_location', {})
        for loc in [primary, *self.cv_owner_location.get('locations', [])]:
            if loc.get('institution'):
                inst = loc.get('institution')
                city = loc.get('city', '')
                loc_str = f"{inst}, {city}, {loc.get('state', '')}" if city else inst
                if loc_str not in owner_institutions:
                    owner_institutions.append(loc_str)
        if not owner_institutions:
            return None
        return ScopeActivity(location=location, text=entry_text, owner_institutions=owner_institutions,
                             metro_area=self.cv_owner_location.get('metro_area', ''),
                             owner_state=primary.get('state', '') or '',
                             owner_country=primary.get('country', '') or '')

    def _named_reach(self, activity: ScopeActivity) -> str | None:
        """The scope the activity's own body or meeting names (a national
        society, a federal panel, the owner's own state's agency), or None
        when it names none (#1579 item 4)."""
        text = activity.text[:NAMED_REACH_TEXT_CHARS]
        cache_key = (activity.location[:100], text, activity.owner_state, activity.owner_country,
                     *activity.owner_institutions[:2])
        if cache_key in self._answers.named_reach:
            return self._answers.named_reach[cache_key]
        owner_state = activity.owner_state or 'Unknown'
        owner_country = activity.owner_country or 'Unknown'
        prompt = NAMED_REACH_PROMPT.format(
            owner_home=f"{owner_state}, {owner_country}", owner_country=owner_country,
            owner_institutions='; '.join(activity.owner_institutions),
            activity=activity.location, text=text, owner_state=owner_state)
        llm_result = call_llm(
            stage="stage_6",
            messages=[{"role": "system", "content": NAMED_REACH_SYSTEM_PROMPT},
                      {"role": "user", "content": prompt}],
            temperature=0.0,
            response_format={"type": "json_object"},
            keep_truncated=True)  # a cut-off reply fails to parse, as before
        self.llm_usage.add(llm_result)
        reach = json.loads(llm_result["content"]).get('reach')
        named = reach if reach in GEO_SCOPES else None
        self._answers.named_reach[cache_key] = named
        return named

    def _distance_scope(self, activity: ScopeActivity) -> str:
        """The activity's scope by its distance from the owner's institution(s):
        same metro area Regional, same country National, abroad International."""
        owner_institutions = activity.owner_institutions
        activity_location = activity.location
        metro_area = activity.metro_area
        # Create cache key to avoid repeated LLM calls for same location
        cache_key = f"{activity_location[:100]}|{','.join(owner_institutions[:2])}"
        if cache_key in self._answers.geographic_scope:
            return self._answers.geographic_scope[cache_key]

        prompt = f"""Classify the geographic scope of this academic activity relative to the CV owner's institution(s).

**CV Owner's Institution(s)**: {'; '.join(owner_institutions)}
**CV Owner's Metro Area**: {metro_area or 'Unknown'}

**Activity Location/Organization**: {activity_location}

**Classification Rules**:
- **Regional**: Activity is in the SAME metropolitan area as CV owner's institution
  - Examples: If owner is at Weill Cornell (NYC), then Columbia, NYU, Mount Sinai, Montefiore are Regional
  - Same city or nearby suburbs count as Regional
- **National**: Activity is in the SAME COUNTRY but DIFFERENT metropolitan area
  - Examples: If owner is in NYC, then Johns Hopkins (Baltimore), Stanford (SF), Mayo (Minnesota) are National
- **International**: Activity is in a DIFFERENT COUNTRY
  - Examples: Oxford (UK), Karolinska (Sweden), University of Toronto (Canada) are International

Return ONLY a JSON object: {{"scope": "Regional" | "National" | "International"}}"""

        llm_result = call_llm(
            stage="stage_6",
            messages=[
                {"role": "system", "content": "You are a geographic classification system. Use your knowledge of institution locations to classify scope. Return only valid JSON."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.0,
            response_format={"type": "json_object"},
            keep_truncated=True,  # a cut-off reply fails to parse, as before
        )
        self.llm_usage.add(llm_result)

        result = json.loads(llm_result["content"])
        scope = result.get('scope', GEO_SCOPE_DEFAULT)
        if scope not in GEO_SCOPES:
            scope = GEO_SCOPE_DEFAULT
        self._answers.geographic_scope[cache_key] = scope
        return scope



    def _insert_bulleted_entry(self, insert_idx: int, text: str, entry: dict | None = None,
                                add_blank_before: bool = False,
                                list_level: int | None = None,
                                entry_sibling_paras: list[Paragraph] | None = None,
                                bulleted: bool = True) -> Paragraph | None:
        """Insert a SINGLE bulleted entry paragraph as a real Word list item.

        NOTE: For multi-line content, use _insert_multiline_as_bullets() instead.

        Args:
            insert_idx: Index of paragraph to insert before
            text: The text content for the entry (should be single line)
            entry: Optional entry dict for adding comments
            add_blank_before: If True, add a blank line before this entry
            list_level: The ilvl passed to _apply_list_bullet (#474). Every
                call site is expected to pass this explicitly; omitting it
                defaults to level 0 rather than falling back to a literal
                "• " glyph prefix (#483 -- the last caller-omittable glyph
                path, closed alongside _add_remaining_to_appendix).
            entry_sibling_paras: The OTHER paragraphs this same entry already
                rendered into, when a caller is splitting one entry across
                several bullets and attaching the entry to this one. Passed on
                to `_add_entry_comments`, whose low-coverage overflow check has
                to weigh everything the entry rendered rather than this single
                paragraph (#476 review). A caller that renders an entry as one
                paragraph leaves it None and the check is unchanged.
            bulleted: False writes the entry without a bullet, at the indent
                the bullet's text would have had (`_apply_plain_list_indent`).
                The teaching and clinical-practice writers pass False (#1943).

        Returns:
            The created paragraph, or None if insertion failed
        """
        if insert_idx >= len(self.doc.paragraphs):
            return None

        # Create the bulleted entry paragraph first
        entry_para = self.doc.paragraphs[insert_idx].insert_paragraph_before("")
        self._bullet_paras.add(entry_para._p)

        # Add blank line before if requested (insert before the entry we just created)
        if add_blank_before:
            # Insert blank before entry_para (which pushes entry down, so blank is above entry)
            entry_para.insert_paragraph_before("")

        body = _clean_inline_tabs(_strip_taxonomy_code(text))
        run = entry_para.add_run(body)
        _set_font(run)
        level = list_level if list_level is not None else 0
        if bulleted:
            self._apply_list_bullet(entry_para, level=level)
        else:
            self._apply_plain_list_indent(entry_para, level=level)

        if entry:
            self._add_entry_comments(entry_para, entry,
                                     entry_paras=[entry_para, *(entry_sibling_paras or [])])

        self.stats['entries_inserted'] += 1
        return entry_para


    def _insert_entry_card(self, insert_idx: int, text: str, entry: dict,
                           add_blank_before: bool = False, one_line: bool = False) -> int:
        """Insert `text` as an entry card (#2019, `parsing.entry_card`): one
        entry bullet holding its cells inline in source order, the date where
        the source has it, the title in bold.

        Returns the number of paragraphs inserted, the blank spacer
        included, or 0 when `text` does not read as a card (or, with
        `one_line`, reads as one with detail items beyond its head,
        organization and date), a fanned-out record's
        text was built from its fields rather than taken from the CV, or
        there is nothing to insert before; the caller then renders the
        entry as it did before. Inserted BEFORE `insert_idx`, so a caller
        walking its entries backwards is unaffected.
        """
        text = _strip_taxonomy_code(text or '')
        fields = entry.get('extracted_fields') or {}
        code = str(entry.get('taxonomy_code') or '')
        card = None if has_built_text(entry) else entry_card(
            text, fields, date_text=lambda date: card_date(date, fields, code, text))
        if card is None or (one_line and card.has_details):
            return 0
        layout = EntryLayout(paragraphs=(EntryParagraph(0, card.text, lines=card.lines),), title=card.title)
        return self._insert_entry(insert_idx, layout, entry, add_blank_before=add_blank_before)

    def _insert_entry_lines(self, insert_idx: int, lines: list[str], entry: dict | None,
                            add_blank_before: bool = False, children: list[bool] | None = None,
                            receipt_on_last: bool = False,
                            title_fields: Mapping[str, Any] | None = None) -> int:
        """Insert a K or L entry's `lines` (or cells) as its layout (#2019,
        `parsing.entry_card.entry_layout`): one entry bullet holding them
        inline, and a sub-level only for a sub-list the source wrote
        (`children`, a source cell's sub-bullet flags, or a colon-led
        label). Each line is cleaned for print first, as a line of its own
        was. A line's own line breaks (stage 5c's sub-lines) split it into
        parts too, so none prints as a `w:br`; `children` aligns with the
        source cell's lines, which hold none. The title is read from
        `title_fields`, else the entry's fields. Returns the paragraphs
        inserted (`_insert_entry`)."""
        if not children:
            lines = [part for line in lines for part in line.split('\n')]
        cleaned = [_clean_inline_tabs(_strip_taxonomy_code(line)) for line in lines]
        fields = (title_fields if title_fields is not None
                  else (entry or {}).get('extracted_fields') or {})
        layout = entry_layout(cleaned, fields, children=children)
        return self._insert_entry(insert_idx, layout, entry, add_blank_before=add_blank_before,
                                  receipt_on_last=receipt_on_last)

    def _insert_entry(self, insert_idx: int, layout: EntryLayout, entry: dict | None,
                      add_blank_before: bool = False, receipt_on_last: bool = False) -> int:
        """Insert one K or L entry's `layout` BEFORE `insert_idx`, in page
        order: the blank spacer when asked, the entry's comments, and the gap
        to the next entry on its last paragraph (`mark_entry_end`).

        The comments, and with them the row receipt a sub-point anchors to
        (#1205), ride the first paragraph, or the last with
        `receipt_on_last` (K's writer, so a sub-point follows the entry's
        own sub-bullets); either way the overflow router weighs every
        paragraph (#476). Returns the paragraphs inserted, the spacer
        included, which every caller advances its insertion index by; 0
        when there is nothing to insert, or nothing to insert before."""
        paras = self._insert_entry_layout(insert_idx, layout)
        if not paras:
            return 0
        if add_blank_before:
            paras[0].insert_paragraph_before('')
        if entry:
            self._add_entry_comments(paras[-1] if receipt_on_last else paras[0], entry,
                                     entry_paras=paras)
        mark_entry_end(paras[-1])
        self.stats['entries_inserted'] += len(paras)
        return len(paras) + (1 if add_blank_before else 0)

    def _insert_entry_layout(self, insert_idx: int, layout: EntryLayout) -> list[Paragraph]:
        """`layout`'s paragraphs written BEFORE `insert_idx`, in page order,
        and returned so: the first an entry bullet with the title in bold,
        each sub-level a sub-bullet of the same list, and a top-level line
        after a sub-list under the bullet's text, unbulleted. [] when there
        is nothing to insert before."""
        if not layout.paragraphs or insert_idx >= len(self.doc.paragraphs):
            return []
        anchor = self.doc.paragraphs[insert_idx]
        paras = []
        for number, item in enumerate(layout.paragraphs):
            para = anchor.insert_paragraph_before('')
            write_entry_line(para, item.text, layout.title if number == 0 else None)
            self._bullet_paras.add(para._p)
            if len(item.lines) > 1:
                self._planner_lines[para._p] = (item.text, item.lines)
            if item.bulleted:
                self._apply_entry_bullet(para, level=item.level)
            else:
                self._apply_plain_list_indent(para, level=item.level)
            paras.append(para)
        return paras

    def _apply_entry_bullet(self, para: Paragraph, level: int = 0) -> None:
        """Make `para` a K or L entry's bullet (#2019): the List Paragraph
        style, and at `level` 0 one bullet whose marker sits at the
        subsection heading's edge and whose text hangs at
        `ENTRY_BULLET_HANG_TWIPS`; a sub-level's marker sits where the level
        above puts its text (`formatting.docx.apply_entry_bullet`). The
        numbering definition is added to the document the first time."""
        self._set_list_paragraph_style(para)
        apply_entry_bullet(para, ensure_entry_bullet_num_id(self.doc.part.numbering_part.element),
                           level=level)

    def _apply_list_bullet(self, para: Paragraph, level: int = 0) -> None:
        """Apply Word native list bullet formatting using the WCM template's numbering.

        Uses numId=1 (abstractNum=4) from the WCM template which defines:
          ilvl=0: filled circle (bullet), left=1080, hang=360
          ilvl=1: open circle (o),        left=1800, hang=360
          ilvl=2: filled square (bullet),  left=2520, hang=360

        This produces the closed circle -> open circle -> closed square hierarchy
        with proper margin indentation handled entirely by Word.
        """
        self._set_list_paragraph_style(para)

        # Add numPr to paragraph properties
        pPr = para._p.get_or_add_pPr()

        # Remove any existing numPr
        existing_numPr = pPr.find(qn('w:numPr'))
        if existing_numPr is not None:
            pPr.remove(existing_numPr)

        numPr = OxmlElement('w:numPr')
        ilvl = OxmlElement('w:ilvl')
        ilvl.set(qn('w:val'), str(level))
        numId = OxmlElement('w:numId')
        numId.set(qn('w:val'), '1')
        numPr.append(ilvl)
        numPr.append(numId)
        pPr.append(numPr)

    def _apply_plain_list_indent(self, para: Paragraph, level: int = 0) -> None:
        """Format `para` as an unbulleted list item (#1943): the List Paragraph
        style a bullet gets, so spacing matches, but no `w:numPr`, and a left
        indent at level 0 under an entry bullet's text (#2019), each level a
        step further in."""
        self._set_list_paragraph_style(para)
        para.paragraph_format.left_indent = Twips(plain_entry_left_twips(level))

    def _is_entry_paragraph(self, para: Paragraph) -> bool:
        """A bullet in either form `_is_bullet_paragraph` reads, or an entry
        `_insert_bulleted_entry` wrote without one (#1943), which carries
        neither a glyph nor `w:numPr` and so is invisible to that test."""
        return _is_bullet_paragraph(para) or para._p in self._bullet_paras

    def _set_list_paragraph_style(self, para: Paragraph) -> None:
        """Give `para` the template's List Paragraph style, when it has one."""
        try:
            para.style = self.doc.styles['List Paragraph']
        except KeyError:
            pass  # Style not found — numbering or the explicit indent still applies

    @staticmethod
    def _get_wcm_section_header(taxonomy_code: str) -> str:
        """Map taxonomy code to WCM subsection header text for precise routing.

        Returns the WCM subsection header where overflow content for this code
        should be inserted. Uses actual WCM template header text at the most
        specific level possible.
        """
        # Map specific taxonomy codes to WCM subsection headers
        # More specific codes first, then fall back to section-level
        subsection_map = {
            # Education / positions / licensure / honors — the exact header
            # strings the corresponding _fill_* methods search for, so a
            # recovered record lands next to the table its siblings rendered
            # into (#221).
            'B1': 'EDUCATION',
            'D1': 'Academic Appointments',
            'D2': 'Hospital Appointments',
            'D3': 'Other Professional Positions',
            'F1': 'Licensure',
            'H': 'HONORS',
            # Teaching (K codes) - map to specific teaching subsections. Each
            # string is a substring of the template's own subsection heading
            # ("Administrative teaching (leadership role ...)", "Continuing
            # education and professional education as teacher (...)", "Other
            # education/outreach activities (...)"); a string that matches no
            # heading sends the segment to the Appendix (#1225).
            'K1': 'Didactic Teaching',
            'K2': 'Clinical Teaching',
            'K3': 'Administrative teaching',
            'K4': 'Continuing education',
            'K5': 'Other education/outreach',
            # Clinical (L codes) - map to clinical subsections
            'L1': 'Clinical Practice',
            'L2': 'Clinical Innovations',
            'L3': 'Clinical Leadership',
            # Research (M codes)
            'M': 'Research Activities',
            'M2A': 'Current Research Funding',
            'M2B': 'Past (Completed) Funding',
            'M2C': 'Pending Funding',
            # Mentoring (N codes)
            'N': 'Mentees',
            'N1': 'Leadership and mentoring in programs (Describe activity; include dates)',
            'N2': 'Institutional Training Grants and Mentored Trainee Grants',
            'N3A': 'Current Mentees:',
            'N3B': 'Past Mentees:',
            # Leadership (O codes)
            'O': 'INSTITUTIONAL LEADERSHIP',
            # Administrative (P codes)
            'P': 'INSTITUTIONAL ADMINISTRATIVE',
            # Service (Q codes)
            'Q1': 'Leadership in Extramural',
            'Q2': 'Service on Boards',
            'Q3': 'Grant Reviewing',
            'Q4': 'Editorial',
            # Presentations (R codes)
            'R': 'INVITATIONS TO SPEAK',
        }

        # Try exact code first, then prefix
        if taxonomy_code in subsection_map:
            return subsection_map[taxonomy_code]

        # Fall back to prefix (first character)
        prefix = taxonomy_code[0] if taxonomy_code else ''
        section_fallback = {
            'K': 'EDUCATIONAL CONTRIBUTIONS',
            'L': 'CLINICAL PRACTICE',
            'M': 'RESEARCH',
            'N': 'MENTORING',
            'O': 'INSTITUTIONAL LEADERSHIP',
            'P': 'INSTITUTIONAL ADMINISTRATIVE',
            'Q': 'EXTRAMURAL PROFESSIONAL',
            'R': 'INVITATIONS TO SPEAK',
            'S': 'BIBLIOGRAPHY',
        }
        return section_fallback.get(prefix, '')

    def _find_paragraph_with_text(self, search_text: str) -> int | None:
        """Find paragraph index containing text."""
        search = search_text.lower()
        for i, para in enumerate(self.doc.paragraphs):
            if search in para.text.lower():
                return i
        return None

    @property
    def doc(self) -> DocumentType | None:
        return self._doc

    @doc.setter
    def doc(self, value: DocumentType | None) -> None:
        """Snapshot the paragraphs a document has when it is assigned (#548).

        generate() assigns the freshly loaded template, so those are the
        template's own; everything stage 6 writes afterwards (bullets,
        citations, blanks) is inserted. Holding the elements keeps
        their lxml proxies alive, so identity checks against the set stay valid.
        """
        self._doc = value
        self._template_paras = frozenset(p._p for p in value.paragraphs) if value is not None else frozenset()

    def _find_template_label(self, search_text: str) -> int | None:
        """First paragraph containing search_text, as _find_paragraph_with_text
        matches it, that came with the loaded template -- never one stage 6
        inserted (#548).

        For plain, mixed-case template labels ('Books:', 'Journal Reviewing')
        that `_find_header_paragraph`'s shape test cannot see. A citation or
        bullet an earlier fill wrote can contain the label's text (a journal
        title naming 'Case Reports', a citation marked 'in review') and would
        capture a plain substring scan.
        """
        search = search_text.lower()
        for i, para in enumerate(self.doc.paragraphs):
            if para._p in self._template_paras and search in para.text.lower():
                return i
        return None

    def _find_header_paragraph(self, search_text: str) -> int | None:
        """First paragraph containing search_text that is formatted like a
        section header (ALL-CAPS text or a bold run) — never plain body text.

        Content-insertion anchors must not match instruction prose: the
        MENTORING section's '**Optional: List publications...' paragraph
        contains 'bibliography' by substring and would swallow S-code
        recoveries mid-Mentoring if plain substring search were used.

        Nor may it match a bullet an earlier section inserted (#548): those are
        skipped by identity, since a bullet can be ALL-CAPS and so pass the
        shape test below (which also accepts a bold run, as a K or L entry's
        title is since #2019).
        """
        search = search_text.lower()
        for i, para in enumerate(self.doc.paragraphs):
            text = para.text.strip()
            if len(text) < 3 or search not in text.lower():
                continue
            if para._p in self._bullet_paras:
                continue
            if text.isupper() or (para.runs and para.runs[0].bold):
                return i
        return None

    def _find_section_end_paragraph_idx(self, section_para_idx: int) -> int | None:
        """Find the paragraph index where the next major WCM section starts.

        Scans forward from section_para_idx looking for the next bold+underlined
        paragraph that looks like a major section header. Matches both letter-prefixed
        headers (e.g., "K. EDUCATIONAL") and plain uppercase headers (e.g., "RESEARCH",
        "MENTORING") used in the WCM template.

        Returns that index so callers can insert before it, or None if not found.
        """
        # Known major WCM section header keywords (uppercase, bold+underlined)
        major_section_keywords = {
            'PERSONAL DATA', 'EDUCATION', 'POSTDOCTORAL', 'PROFESSIONAL POSITIONS',
            'EMPLOYMENT STATUS', 'LICENSURE', 'INSTITUTIONAL/HOSPITAL',
            'HONORS', 'PROFESSIONAL ORGANIZATIONS', 'PERCENT EFFORT',
            'EDUCATIONAL CONTRIBUTIONS', 'CLINICAL PRACTICE', 'RESEARCH',
            'MENTORING', 'INSTITUTIONAL LEADERSHIP', 'INSTITUTIONAL ADMINISTRATIVE',
            'EXTRAMURAL PROFESSIONAL', 'INVITATIONS TO SPEAK', 'BIBLIOGRAPHY',
        }
        letter_pattern = re.compile(r'^[A-T]\.\s')
        paragraphs = self.doc.paragraphs

        for i in range(section_para_idx + 1, len(paragraphs)):
            para = paragraphs[i]
            text = para.text.strip()
            if not text:
                continue
            # Check if the first run is bold AND underlined (WCM section header style)
            runs = para.runs
            if not (runs and runs[0].bold and runs[0].underline):
                continue
            # Match letter-prefixed headers (e.g., "T. APPENDIX")
            if letter_pattern.match(text):
                return i
            # Match known major section keywords
            text_upper = text.upper()
            for keyword in major_section_keywords:
                if text_upper.startswith(keyword):
                    return i

        return None

    def _find_paragraph_exact(self, search_text: str) -> int | None:
        """Find paragraph index with exact text match (stripped, case-insensitive)."""
        search = search_text.lower().strip()
        for i, para in enumerate(self.doc.paragraphs):
            para_text = para.text.strip().lower()
            if para_text == search:
                return i
        return None

    def _find_table_with_cell_text(self, search_text: str) -> Table | None:
        """Find a table containing a cell with the given text."""
        search = search_text.lower()
        for table in self.doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    if search in cell.text.lower():
                        return table
        return None

    def _find_table_after_paragraph(self, para_idx: int) -> Table | None:
        """Find the first table after a paragraph."""
        if para_idx >= len(self.doc.paragraphs):
            return None

        target_para = self.doc.paragraphs[para_idx]
        para_elem = target_para._element
        body_elements = list(self.doc.element.body)

        try:
            para_body_idx = body_elements.index(para_elem)
            for i in range(para_body_idx + 1, len(body_elements)):
                if body_elements[i].tag.endswith('tbl'):
                    return Table(body_elements[i], self.doc)
        except ValueError:
            pass

        return None

    def _remove_template_instruction_paragraphs(self, start_para_idx: int, max_paragraphs: int = 10):
        """Remove template instruction paragraphs after a section header.

        Template instructions are placeholder text that should be removed when
        actual content is inserted. Common patterns include:
        - "(funding agency – federal, foundation, industry; type of grant)*"
        - "Award Source" as a standalone label
        - Asterisk-prefixed instructions

        Args:
            start_para_idx: Paragraph index to start searching from
            max_paragraphs: Maximum number of paragraphs to check after the header
        """
        if start_para_idx >= len(self.doc.paragraphs):
            return

        # Template instruction patterns to detect and remove
        instruction_patterns = [
            r'^\s*\(.*?(?:funding|agency|federal|foundation|industry|type of grant).*?\)\*?\s*$',
            r'^\s*\*.*(?:instructions?|guidelines?|notes?|please|enter|specify).*$',
            r'^\s*Award\s+Source\s*:?\s*$',
            r'^\s*\[.*?\]\s*$',  # Bracketed placeholders like [Enter here]
            r'^\s*<.*?>\s*$',    # Angle bracket placeholders
        ]

        body = self.doc.element.body
        paragraphs_to_remove = []

        # Check paragraphs after the section header (but not the header itself)
        for i in range(start_para_idx + 1, min(start_para_idx + max_paragraphs, len(self.doc.paragraphs))):
            para = self.doc.paragraphs[i]
            para_text = para.text.strip()

            # Stop if we hit a new section header (usually bold or all caps)
            if para_text and (para_text.isupper() or para_text.endswith(':')):
                # Check if this might be a section header by looking at formatting
                if len(para_text) < 80 and not para_text.startswith('('):
                    break

            # Stop if we hit a table (we're past the instruction area)
            try:
                para_elem = para._element
                body_elements = list(body)
                para_body_idx = body_elements.index(para_elem)
                if para_body_idx + 1 < len(body_elements) and body_elements[para_body_idx + 1].tag.endswith('tbl'):
                    break
            except ValueError:
                pass

            # Check if paragraph is template boilerplate.
            # Primary check: shared, precision-biased detector (single source of
            # truth, generated from the WCM template). Fallback: the legacy
            # regexes below (for placeholder shapes the phrase list can't cover,
            # e.g. bracketed/angle placeholders).
            if para_text:
                matched = is_template_instruction(para_text)
                if not matched:
                    for pattern in instruction_patterns:
                        if re.match(pattern, para_text, re.IGNORECASE):
                            matched = True
                            break
                if matched:
                    paragraphs_to_remove.append(para._element)
                    if self.verbose:
                        logger.info(f"    Removing template instruction: '{para_text[:60]}...'")

        # Remove identified instruction paragraphs
        for para_elem in paragraphs_to_remove:
            try:
                body.remove(para_elem)
            except ValueError:
                pass  # Already removed or not in body

    def _keep_lines_under_row(self, row: BaseOxmlElement, entry: Mapping[str, Any], lines: tuple[str, ...],
                              add_row: Callable[[str], BaseOxmlElement]) -> None:
        """Source lines no row of `entry`'s section prints, under its `row`
        (#2040). With sub-points on (`supplementary_subpoints` and track
        changes) they are the entry's tracked-deleted sub-point, recorded as
        the positions writer records its duties (`_add_title_duties`), so the
        sub-point pass, the overflow routing and the #221 recovery read them
        as already offered. Otherwise they are plain rows, a line each,
        written by the section's own `add_row`."""
        if not (self.supplementary_subpoints and self.emit_track_changes):
            for line in reversed(lines):
                row.addnext(add_row(line))
            return
        revision = supplementary.Revision(self._revision_id, datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ'))
        texts = tuple(self._sanitize_run_text(line) for line in lines)
        self._subpoint_lines.append(supplementary.write_row_subpoint(row, texts, revision))
        self._subpoint_entry_ids.add(id(entry))
        self._subpoint_placements.append(supplementary.SubpointPlacement(
            entry.get('element_idx_start'), entry.get('taxonomy_code'), texts))
        self._revision_id = revision.next_id
        self.stats['track_changes_added'] += 1

    def _clear_table_data(self, table: Table, keep_header: bool = True):
        """Record, then clear all data rows from `table`.

        The row removal itself is self-free and lives in
        `stage6.formatting.docx._clear_table_data` after the #398 split. What
        needs `self` is the bookkeeping: two fillers that resolve to the SAME
        table make the second one silently destroy the first one's rows -- see
        `_fill_other_service`, where a fuzzy anchor search sent Q4A onto the
        table Q1 had just filled and wiped 39 entries across 6 corpus CVs
        (#454). This wrapper is the thin delegating method
        `test_stage6_import_surface.py` asks a split to leave behind. It clears
        a table at most once per render: a second request leaves the first
        filler's rows in place, and the caller appends after them. The one
        caller that resolves its table by fuzzy search, `_fill_other_service`,
        also consults `self._cleared_tables` itself, to log which section hit it.

        Every `stage6/sections/` filler clears through this method, never the
        module-level function: when they called the bare function the set
        stayed empty and the backstop never fired (#454, run GNONHA lost 7 Q1
        records to one Q4 entry). A gate test enforces it.
        """
        if not table:
            return
        if table._element in self._cleared_tables:
            # A second filler resolved to a table another filler already
            # filled. Clearing would destroy those rows; appending is wrong
            # but recoverable, so refuse the clear and say so.
            logger.warning("table already cleared and filled this render; "
                           "refusing to clear it again (#454)")
            return
        self._cleared_tables.add(table._element)
        # Resolves to the module-level import at the top of this file: a class
        # attribute of the same name does not shadow a global inside a method.
        _clear_table_data(table, keep_header=keep_header)





    def _add_table_row_with_track_changes(self, table: Table, data: list[tuple[str, bool]],
                                           is_header: bool = False, entry: dict | None = None,
                                           track_change_author: str = "Institution Enrichment"):
        """Add a row to a table with track changes for enriched content.

        Args:
            table: The table to add to
            data: List of tuples (value, is_enriched) - if is_enriched=True, shows as track change
            is_header: Whether this is a header row
            entry: Optional entry dict - if provided, adds comments from upstream pipeline
            track_change_author: Author name for track change attribution
        """
        if not table:
            return
        row = table.add_row()
        first_cell_para = None

        for i, (value, is_enriched) in enumerate(data):
            if i < len(row.cells):
                cell = row.cells[i]
                # Set vertical alignment to center (middle)
                _set_cell_vertical_alignment(cell, 'center')

                # Clear default paragraph
                if cell.paragraphs:
                    para = cell.paragraphs[0]
                    para.clear()

                    if i == 0:
                        first_cell_para = para

                    if is_enriched and value:
                        # Add as track change insertion
                        self._add_track_change_insertion(para, str(value), author=track_change_author)
                    else:
                        # Add as normal text
                        run = para.add_run(str(value) if value else "")
                        _set_font(run, size=11, bold=is_header)

        # Add comments to the first cell if entry provided
        if entry and first_cell_para:
            self._add_entry_comments(first_cell_para, entry)

        self.stats['entries_inserted'] += 1

    def _add_table_row_with_mixed_content(self, table: Table, cell_contents: list[list[tuple[str, bool, str]]],
                                           is_header: bool = False, entry: dict | None = None):
        """Add a row to a table with mixed normal and track-change content per cell.

        Args:
            table: The table to add to
            cell_contents: List of cell content lists. Each cell content is a list of tuples:
                          [(text, is_enriched, author), ...]
                          e.g., [("University of South Carolina", False, ""), (", Columbia, SC", True, "Institution Enrichment")]
            is_header: Whether this is a header row
            entry: Optional entry dict - if provided, adds comments from upstream pipeline
        """
        if not table:
            return
        row = table.add_row()
        first_cell_para = None

        for i, content_parts in enumerate(cell_contents):
            if i < len(row.cells):
                cell = row.cells[i]
                # Set vertical alignment to center (middle)
                _set_cell_vertical_alignment(cell, 'center')

                # Clear default paragraph
                if cell.paragraphs:
                    para = cell.paragraphs[0]
                    para.clear()

                    if i == 0:
                        first_cell_para = para

                    # Add each part of the content
                    for text, is_enriched, author in content_parts:
                        if not text:
                            continue
                        if is_enriched:
                            # Add as track change insertion
                            self._add_track_change_insertion(para, str(text), author=author or "Enrichment")
                        else:
                            # Add as normal text
                            run = para.add_run(str(text))
                            _set_font(run, size=11, bold=is_header)

        # Add comments to the first cell if entry provided
        if entry and first_cell_para:
            self._add_entry_comments(first_cell_para, entry)

        self.stats['entries_inserted'] += 1


    def _add_spacing_paragraph(self, after_element=None):
        """Add a blank paragraph for spacing between elements.

        Args:
            after_element: XML element to insert after. If None, appends to end of document.

        Returns:
            The created paragraph element, or None if failed.
        """
        # Create a new paragraph
        para = self.doc.add_paragraph()
        para.paragraph_format.space_before = Pt(6)
        para.paragraph_format.space_after = Pt(6)

        # If we need to insert after a specific element, move it
        if after_element is not None:
            body = self.doc.element.body
            body_elements = list(body)
            try:
                elem_idx = body_elements.index(after_element)
                # Remove from end and insert after the specified element
                body.remove(para._element)
                body.insert(elem_idx + 1, para._element)
            except (ValueError, IndexError):
                pass

        return para._element








    # Title strings that field extraction sometimes emits when the source CV had
    # a column header instead of a real role (mirrors the filter in
    # ``_add_position_row``). Treated as "no title" for grouping purposes.
    _PLACEHOLDER_TITLES = frozenset({'title', 'position', 'role', 'name',
                                     'description', 'activity'})





















    # "MD" (from "Bethesda, MD") and "Bloomington" are comma segments the
    # short-proper-noun org fallback happily returns (#229) — never treat a
    # bare state abbreviation as an organization.
    _US_STATE_ABBREVS = frozenset({
        'AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'FL', 'GA', 'HI',
        'ID', 'IL', 'IN', 'IA', 'KS', 'KY', 'LA', 'ME', 'MD', 'MA', 'MI',
        'MN', 'MS', 'MO', 'MT', 'NE', 'NV', 'NH', 'NJ', 'NM', 'NY', 'NC',
        'ND', 'OH', 'OK', 'OR', 'PA', 'RI', 'SC', 'SD', 'TN', 'TX', 'UT',
        'VT', 'VA', 'WA', 'WV', 'WI', 'WY', 'DC'})

    _MONTH_TAIL_RE = re.compile(
        r'[\s,]*(?:January|February|March|April|May|June|July|August|'
        r'September|October|November|December)$', re.IGNORECASE)
































    def _route_overflow_entries(self):
        """Route content-overflow entries as tracked-change bullets in their WCM sections.

        For entries where extraction coverage was very low (<50%) and the original text
        is substantial (>300 chars), inserts the full original text as a tracked-change
        bullet at the end of the entry's WCM section. Falls back to Section T (Appendix)
        if the section end can't be determined.
        """
        if not self._overflow_entries:
            return

        if self.verbose:
            logger.info(f"\nRouting {len(self._overflow_entries)} content-overflow entries...")

        for entry, para, taxonomy_code in self._overflow_entries:
            original_text = entry.get('text', '').strip()
            if not original_text or id(entry) in self._subpoint_entry_ids:
                continue  # #1205: a sub-point already carries its prose

            # Get coverage for the comment
            extraction_coverage = rendered_extraction_coverage(entry)
            coverage_pct = extraction_coverage.get('extraction_coverage_percent', 0) if isinstance(extraction_coverage, dict) else 0

            # Find this paragraph's position in the document
            para_idx = None
            for i, doc_para in enumerate(self.doc.paragraphs):
                if doc_para._p is para._p:
                    para_idx = i
                    break

            if para_idx is None:
                # Paragraph not in doc.paragraphs (likely in a table cell).
                # For K/L codes, find the section header and insert bullets there
                # instead of routing to appendix.
                if taxonomy_code.startswith('K') or taxonomy_code.startswith('L'):
                    section_header = self._get_wcm_section_header(taxonomy_code)
                    header_idx = self._find_header_paragraph(section_header)
                    if header_idx is not None:
                        section_end_idx = self._find_section_end_paragraph_idx(header_idx)
                        if section_end_idx is not None:
                            overflow_para = self._insert_overflow_bullet(
                                section_end_idx, original_text,
                                bulleted=not _renders_unbulleted(taxonomy_code))
                            if overflow_para:
                                self._add_word_comment(
                                    overflow_para,
                                    f"Content overflow: The table row captured only "
                                    f"{coverage_pct:.0f}% of the original text ({len(original_text)} chars). "
                                    f"Full content inserted as bullets for review.",
                                    author="CViche Overflow"
                                )
                                self.stats['overflow_bullets_added'] += 1
                                if self.verbose:
                                    logger.info(f"  Added overflow bullets in section {taxonomy_code} ({coverage_pct:.0f}% coverage, {len(original_text)} chars)")
                                continue
                # Fall back to appendix for non-K/L codes or if section insertion failed
                self._route_overflow_to_appendix(entry, coverage_pct)
                continue

            # Find end of this WCM section
            section_end_idx = self._find_section_end_paragraph_idx(para_idx)

            if section_end_idx is not None:
                # Insert overflow bullet just before the next section header
                overflow_para = self._insert_overflow_bullet(
                    section_end_idx, original_text, bulleted=not _renders_unbulleted(taxonomy_code))
                if overflow_para:
                    # Add explanatory comment (blue text + comment = reviewer signal)
                    self._add_word_comment(
                        overflow_para,
                        f"Content overflow (shown in blue): The table row captured only "
                        f"{coverage_pct:.0f}% of the original text ({len(original_text)} chars). "
                        f"Full content inserted below for review — edit or delete as appropriate.",
                        author="CViche Overflow"
                    )
                    # Remove the original abbreviated entry to prevent duplication
                    # (overflow bullet is in the same section, so keeping both is redundant)
                    self._remove_abbreviated_entry(para)
                    self.stats['overflow_bullets_added'] += 1
                    if self.verbose:
                        logger.info(f"  Added overflow bullet in section {taxonomy_code} ({coverage_pct:.0f}% coverage, {len(original_text)} chars)")
                else:
                    # Insertion failed — fall back to appendix, keep original in place
                    self._route_overflow_to_appendix(entry, coverage_pct)
            else:
                # Last section or lookup failed — fall back to appendix, keep original in place
                self._route_overflow_to_appendix(entry, coverage_pct)

    def _insert_overflow_bullet(self, insert_idx: int, text: str,
                                bulleted: bool = True) -> Paragraph | None:
        """Insert overflow content as tracked-change bullet(s) preserving original structure.

        Each tab-separated segment from the original CV becomes its own paragraph,
        mirroring the original Word document's paragraph structure. Levels are
        assigned via a state machine:
          - First segment: ilvl=0 (title)
          - Label segments ending with ':': ilvl=1 (section labels)
          - Content after a label: ilvl=2 (detail content)
          - Everything else: ilvl=1 (dates, institution context)

        `bulleted=False` (K and L, #1943) writes the entry as those sections'
        own writers do (#2019, `_insert_entry_layout`): one entry bullet
        holding the segments inline, a sub-level only under a colon-led
        label.

        Returns the first created paragraph, or None if insertion failed.
        """
        if insert_idx >= len(self.doc.paragraphs):
            return None

        try:
            # Split on tabs — each tab was a paragraph boundary in the original CV
            segments = text.split('\t') if '\t' in text else [text]
            clean_segments = [seg.strip() for seg in segments if seg.strip()]

            if not clean_segments:
                clean_segments = [text.replace('\t', ' ')]
            # A paragraph whose printed lines arrived as separate source
            # paragraphs is joined back at each mid-sentence tab (#1583).
            clean_segments = _refold_shattered(clean_segments)
            if not bulleted:
                # K and L (#2019): one entry bullet holding the segments
                # inline (a segment's own line breaks too, never a `w:br`),
                # a sub-level only under a colon-led label.
                parts = [line for segment in clean_segments for line in segment.split('\n')]
                paras = self._insert_entry_layout(insert_idx, entry_layout(parts, None))
                return paras[0] if paras else None

            # Assign levels using a state machine that mirrors the original CV structure:
            #   ilvl=0: title (first segment)
            #   ilvl=1: dates, institution context, section labels (e.g., "Scope:")
            #   ilvl=2: content that follows a label (scope description, initiatives)
            levels = []
            after_label = False
            for i, seg in enumerate(clean_segments):
                if i == 0:
                    levels.append(0)
                elif seg.rstrip().endswith(':') or seg.rstrip().endswith(':\u200b'):
                    # Section label (e.g., "Scope:", "Selected Initiatives:")
                    levels.append(1)
                    after_label = True
                elif after_label:
                    # Content under a label — stays at ilvl=2 until next label
                    levels.append(2)
                else:
                    # Context segments before any label (dates, institution)
                    levels.append(1)

            # Insert paragraphs in reverse order (insert_paragraph_before pushes down).
            # Uses normal runs (not w:ins tracked changes) because Word does not
            # render list bullets on paragraphs whose only content is inside w:ins.
            # Indentation starts at 0 for ilvl=0 (override the List Paragraph
            # style's default 720-twip / 0.5-inch left indent).
            INDENT_PER_LEVEL = 360          # 0.25 inch step per level
            HANGING = 360                   # 0.25 inch hanging indent

            first_para = None
            for idx, (seg_text, level) in enumerate(reversed(list(zip(clean_segments, levels)))):
                para = self.doc.paragraphs[insert_idx].insert_paragraph_before("")
                self._apply_list_bullet(para, level=level)

                # Override indentation so ilvl=0 bullet sits at the left margin.
                pPr = para._p.get_or_add_pPr()
                existing_ind = pPr.find(qn('w:ind'))
                if existing_ind is not None:
                    pPr.remove(existing_ind)
                ind = OxmlElement('w:ind')
                left = INDENT_PER_LEVEL * (level + 1)
                ind.set(qn('w:left'), str(left))
                ind.set(qn('w:hanging'), str(HANGING))
                pPr.append(ind)

                run = para.add_run(seg_text)
                _set_font(run)

                # The last iteration in reversed order is forward_idx=0 (the title)
                if idx == len(clean_segments) - 1:
                    first_para = para

            return first_para
        except Exception as e:
            if self.verbose:
                logger.warning("  Warning: Could not insert overflow bullet: %s", redacted_error_label(e))
                logger.debug("  Warning: Could not insert overflow bullet: %s", e)
            return None

    def _remove_abbreviated_entry(self, para: Paragraph):
        """Remove the original abbreviated entry that overflow is replacing.

        Handles both table-cell paragraphs (removes the entire row) and
        body-level paragraphs (removes the paragraph element).
        """
        try:
            p_element = para._p
            parent = p_element.getparent()
            if parent is None:
                return

            # Check if paragraph is inside a table cell (w:tc)
            parent_tag = parent.tag
            if parent_tag.endswith('}tc'):
                # In a table cell — remove the entire row
                row = parent.getparent()  # w:tr
                if row is not None:
                    table_elem = row.getparent()  # w:tbl
                    if table_elem is not None:
                        table_elem.remove(row)
            else:
                # Body-level paragraph — remove directly
                parent.remove(p_element)
        except Exception as e:
            if self.verbose:
                logger.warning("  Warning: Could not remove abbreviated entry: %s", redacted_error_label(e))
                logger.debug("  Warning: Could not remove abbreviated entry: %s", e)

    def _route_overflow_to_appendix(self, entry: dict, coverage_pct: float = 0):
        """Queue an overflow entry for reconsideration before adding to appendix.

        Instead of immediately adding to appendix, we collect entries here.
        The reconsideration step will analyze them for segments that could
        be reclassified to other sections (K, L, etc.). Only truly unmappable
        content ends up in the final appendix.
        """
        original_text = entry.get('text', '').strip()
        if not original_text:
            return

        # Queue for reconsideration
        self._appendix_pending.append((entry, coverage_pct))

        self.stats['overflow_to_appendix'] += 1
        if self.verbose:
            taxonomy_code = entry.get('taxonomy_code', '?')
            logger.info(f"  Queued for reconsideration: {taxonomy_code} ({coverage_pct:.0f}% coverage, {len(original_text)} chars)")

    def _reconsider_appendix_entries(self) -> list[RecoveredLine]:
        """Analyze appendix-pending entries and reclassify segments to appropriate sections.

        For each entry queued for appendix, this method:
        1. Segments the content into logical blocks (by sentence/paragraph)
        2. Uses LLM to classify each segment to a taxonomy code
        3. Routes segments to appropriate WCM sections as bullets
        4. Only truly unmappable content remains for the appendix

        Returns the `RecoveredLine` of each bullet `_add_remaining_to_appendix`
        actually wrote for the entries that stayed unmappable (#531-R2
        finding F1) -- `[]` when nothing was pending or everything was
        reclassified elsewhere.
        """
        if not self._appendix_pending:
            return []

        if self.verbose:
            logger.info(f"\nReconsidering {len(self._appendix_pending)} appendix entries...")

        # Collect all segments that could be reclassified
        segments_to_route = []  # List of (segment_text, taxonomy_code, original_entry)
        remaining_for_appendix = []  # Entries/segments that couldn't be reclassified
        # Parallel to remaining_for_appendix: whether this pass coded the
        # segment or the code is still the entry's own (#1225).
        remaining_origins: list[str] = []

        for entry, coverage_pct in self._appendix_pending:
            original_text = entry.get('text', '').strip()
            original_code = entry.get('taxonomy_code', '?')

            # Use LLM to segment and reclassify
            reclassified = self._reclassify_entry_segments(original_text, original_code)

            if reclassified:
                for segment_text, new_code in reclassified:
                    if segment_already_rendered(segment_text, entry.get('extracted_fields') or {}):
                        # Already visible in the document (e.g. the one grant
                        # that DID get extracted from an under-extracted
                        # multi-record entry) — don't duplicate it anywhere.
                        continue
                    if new_code and new_code != 'T':
                        # Route confirmed-code segments home too: a segment
                        # keeping its (correct) code is usually an unrendered
                        # sibling record, not unmappable content (#209).
                        segments_to_route.append((segment_text, new_code, entry))
                    else:
                        # Couldn't reclassify this segment
                        remaining_for_appendix.append((segment_text, new_code or original_code, coverage_pct))
                        remaining_origins.append(CODE_ORIGIN_RECONSIDER if new_code else CODE_ORIGIN_ENTRY)
            else:
                # LLM couldn't process - keep original in appendix
                remaining_for_appendix.append((original_text, original_code, coverage_pct))
                remaining_origins.append(CODE_ORIGIN_ENTRY)

        # Route reclassified segments to their new sections
        for segment_text, new_code, original_entry in segments_to_route:
            if self._insert_reconsidered_segment(segment_text, new_code):
                self.stats['appendix_segments_reconsidered'] += 1
            else:
                # No usable anchor for this code — keep the segment visible
                # in the appendix rather than dropping it silently (#221).
                remaining_for_appendix.append((segment_text, new_code, 0.0))
                remaining_origins.append(CODE_ORIGIN_RECONSIDER)

        # Add remaining unmappable content to appendix
        recovered: list[RecoveredLine] = []
        if remaining_for_appendix:
            recovered = self._add_remaining_to_appendix(remaining_for_appendix, remaining_origins)

        if self.verbose and segments_to_route:
            logger.info(f"  Reclassified {len(segments_to_route)} segments to other sections")

        return recovered

    def _reclassify_entry_segments(self, text: str, original_code: str) -> list[tuple[str, str]] | None:
        """`_ask_entry_segments`, asked once per text and code (`RenderAnswers`).
        A failure is remembered too, and counted in every render it stands in."""
        key = (text, original_code)
        if key not in self._answers.segments:
            self._answers.segments[key] = self._ask_entry_segments(text, original_code)
        elif self._answers.segments[key] is None:
            self.stats[RECLASSIFY_FAILURE_STAT] += 1
        return self._answers.segments[key]

    def _ask_entry_segments(self, text: str, original_code: str) -> list[tuple[str, str]] | None:
        """Use LLM to segment and reclassify content from an appendix entry.

        Returns list of (segment_text, taxonomy_code) tuples.
        """
        # Build a condensed taxonomy reference for relevant codes
        taxonomy_hint = """
K1: Didactic Teaching (courses, lectures)
K2: Clinical Teaching (bedside, rounds)
K3: Educational Program Leadership (course, residency or fellowship director)
K4: Continuing Medical Education (CME) & Professional Education
K5: Community Education or Patient Outreach
L1: Clinical Practice activities
L2: Clinical Innovations
L3: Clinical/Administrative Leadership
M2A: Current Research Funding (active/awarded grants)
M2B: Past/Completed Research Funding
M2C: Pending Funding (submitted, under review, or not funded)
N3A: Current Mentees (trainees currently supervised)
N3B: Past Mentees (graduated/former trainees)
O: Institutional Leadership (department head, director)
P: Institutional Committee Service
Q1: Leadership in External Organizations
Q2: Service on External Boards/Committees
"""

        prompt = f"""Analyze this CV content that was originally classified as {original_code} but contains additional narrative that may belong in other sections.

ORIGINAL TEXT:
{text}

TASK:
1. Split this into logical segments (each responsibility, role, or activity)
2. For each segment, assign the most appropriate taxonomy code from:
{taxonomy_hint}

RULES:
- Keep position title/dates with the original code ({original_code})
- Teaching activities → K codes
- Administrative/leadership roles → L3 or O
- Committee service → P or Q2
- External organization leadership → Q1
- Clinical practice details → L1
- Grants/funding → M2A (active/awarded), M2B (completed), M2C (submitted/under review/not funded)
- Mentees/advisees → N3A (current) or N3B (past/graduated)
- Only reclassify segments that CLEARLY belong elsewhere
- Use "KEEP" for segments that should stay with original code

OUTPUT FORMAT (one per line):
CODE: segment text

Example:
{original_code}: Attending Pathologist, Hospital Name, 2004-Present
K2: Participate in clinical teaching conferences for residents
L3: Assistant medical director of Surgical Pathology Laboratory
O: Acting Chairman of Pathology (October-December, 2006)

Now analyze the text above:"""

        try:
            llm_result = call_llm(
                stage="stage_6",
                messages=[
                    {"role": "system", "content": "You are an expert at analyzing academic CV content and classifying it into standard CV taxonomy categories."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.3,
                # No call-site cap: a truncated segment list silently loses the
                # trailing records (#209); the 16K DEFAULT_MAX_TOKENS floor still
                # bounds a runaway. Never add a tighter cap back. A reply cut off
                # at that floor fails segments_cover_source below, as before.
                keep_truncated=True,
            )
            self.llm_usage.add(llm_result)

            segments = parse_reclassified_segments(
                llm_result["content"], original_code)
            if segments and not segments_cover_source(
                    [segment for segment, _ in segments], text):
                # A reply that summarises instead of splitting would write its
                # summary line as a record and lose the rest (#1230): keep the
                # source entry whole, same as an LLM failure.
                self._record_incomplete_reclassification()
                return None
            return segments

        except LLMOutageError:  # provider down past the outage budget (#810): fail the run, don't degrade
            raise
        except Exception:
            self._record_reclassify_failure()
            return None

    def _record_reclassify_failure(self) -> None:
        """Log and count one reclassification failure. Never gated on
        verbose (#652): production runs are not verbose, and an LLM outage
        would otherwise leave every appendix entry unsplit with no record."""
        logger.warning("LLM reclassification failed; entry stays in "
                       "the appendix unsplit", exc_info=True)
        self.stats[RECLASSIFY_FAILURE_STAT] += 1

    def _record_incomplete_reclassification(self) -> None:
        """Log and count one reply rejected for not covering its source (#1230).
        Counted with the failures: the entry stays whole in the appendix."""
        logger.warning("LLM reclassification covered under %.0f%% of the "
                       "entry's text; entry stays in the appendix whole",
                       RECLASSIFY_MIN_TOKEN_COVERAGE * 100)
        self.stats[RECLASSIFY_FAILURE_STAT] += 1

    def _insert_reconsidered_segment(self, text: str, taxonomy_code: str,
                                     comment: str | None = None) -> bool:
        """Insert a reclassified segment into the appropriate WCM subsection.

        Returns True when the bullet was actually inserted, so callers can
        fall back to the appendix instead of silently losing the segment.
        """
        # Find the subsection header for this code
        section_header = self._get_wcm_section_header(taxonomy_code)
        if not section_header:
            return False

        # Never anchor inside the appendix: its bold group heads (the source
        # CV's own section headings) echo source section names and would swallow content meant for
        # the real section (the appendix always sits at document end, and
        # _fill_appendix runs before this).
        appendix_idx = self._find_header_paragraph("T. APPENDIX")

        # Use precise subsection search to avoid matching main section headers
        header_idx = self._find_subsection_header(section_header,
                                                  before_idx=appendix_idx)
        if header_idx is None:
            # Fall back to a header-looking match only (ALL-CAPS main section
            # headers the subsection search skips by design). A plain
            # substring fallback anchored S-code recoveries on the MENTORING
            # instruction paragraph containing 'bibliography'; failing to
            # anchor is safe — callers fall back to the appendix.
            header_idx = self._find_header_paragraph(section_header)
            if (header_idx is not None and appendix_idx is not None
                    and header_idx >= appendix_idx):
                header_idx = None
        if header_idx is None:
            return False

        # Find the right insertion point: after the subsection header and any
        # instructional text, but before the next subsection or table
        insert_idx = self._find_subsection_insert_point(header_idx)
        if insert_idx is None:
            return False

        # Insert as a real Word list paragraph (#483 R2 -- the last of the
        # four glyph emitters #474/#483 tracked; its own tests in
        # test_stage6_unrendered_recovery.py were rewritten alongside this).
        try:
            insert_para = self.doc.paragraphs[insert_idx]
            new_para = insert_para.insert_paragraph_before()

            run = new_para.add_run(_clean_inline_tabs(_strip_taxonomy_code(text)))
            _set_font(run)
            if _renders_unbulleted(taxonomy_code):
                # K and L entries' one bullet (#2019), not the template's.
                self._apply_entry_bullet(new_para)
                self._bullet_paras.add(new_para._p)
            else:
                self._apply_list_bullet(new_para, level=0)

            # Add explanatory comment
            self._add_word_comment(
                new_para,
                comment or (
                    f"Recovered from unmapped overflow content and routed to {taxonomy_code}. "
                    f"Review and edit as appropriate."
                ),
                author="CViche Reconsideration"
            )

            if self.verbose:
                logger.info(f"    Inserted [{taxonomy_code}]: {text[:60]}...")
            return True

        except Exception as e:
            if self.verbose:
                logger.warning("  Warning: Could not insert reconsidered segment: %s", redacted_error_label(e))
                logger.debug("  Warning: Could not insert reconsidered segment: %s", e)
            return False

    def _find_subsection_header(self, search_text: str,
                                before_idx: int | None = None) -> int | None:
        """Find a subsection header that exactly matches the search text.

        Unlike _find_paragraph_with_text which does substring matching,
        this looks for paragraphs where the text closely matches the search
        and it's formatted as a subsection (bold but not all-caps main section).
        When before_idx is given, only paragraphs before it are considered
        (e.g. to keep the search out of the appendix).
        """
        search_lower = search_text.lower().strip()

        for i, para in enumerate(self.doc.paragraphs):
            if before_idx is not None and i >= before_idx:
                break
            text = para.text.strip()
            text_lower = text.lower()

            # Skip empty or very short paragraphs
            if len(text) < 3:
                continue

            # Check if text matches (allowing for minor variations)
            if search_lower in text_lower:
                # Skip main section headers (ALL CAPS with letters like "L. CLINICAL")
                if text.isupper() or (len(text) > 2 and text[1] == '.' and text[0].isupper()):
                    continue

                # Check if it's bold (subsection header style)
                if para.runs and para.runs[0].bold:
                    # Make sure it's a close match (not just substring)
                    # "Clinical Practice" should match "Clinical Practice" but not
                    # "CLINICAL PRACTICE, INNOVATION, and LEADERSHIP"
                    if len(text) < len(search_text) * 2:
                        return i

        return None

    def _find_subsection_insert_point(self, header_idx: int) -> int | None:
        """Find the right paragraph index to insert content after a subsection header.

        Scans forward from header_idx, skipping instructional text (paragraphs
        starting with 'Please', 'Include', etc.), and returns the index of the
        next subsection header or major section header to insert before.

        The scan runs to the next major section header, not a fixed number of
        paragraphs: tables are not paragraphs, but each one leaves blank
        paragraphs between it and the next, so a subsection holding six grant
        tables pushed its next heading past a ten-paragraph window and the
        segment fell to the end of the whole section, under a later
        subsection (#2063 rework).
        """
        # Instructional text patterns to skip
        instruction_starts = ('please', 'include', 'list', 'describe', 'use', 'note:')

        section_end = self._find_section_end_paragraph_idx(header_idx)
        scan_end = len(self.doc.paragraphs) if section_end is None else section_end
        for i in range(header_idx + 1, scan_end):
            para = self.doc.paragraphs[i]
            text = para.text.strip().lower()

            # Skip empty paragraphs
            if not text:
                continue

            # Skip instructional paragraphs
            if any(text.startswith(instr) for instr in instruction_starts):
                continue

            # Check if this is a bold subsection header (next subsection)
            if para.runs and para.runs[0].bold:
                return i

            # Check if this looks like a table follows (often has specific patterns)
            # If we hit regular content, insert here
            return i

        # Fallback to end of section
        return section_end

    def _place_unrendered_prose(self, entries_by_code: dict[str, list[dict]]) -> None:
        """#1205: tracked-deleted sub-points first, then the content-overflow
        routing, which skips an entry a sub-point now carries, so its prose is
        not re-emitted whole as a blue bullet or into the Appendix (a clinical
        leadership role has a sub-point there only when it holds every part
        the overflow would write, `supplementary.yields_to_overflow`). The #221
        recovery after this reads a sub-point as a line, of any entry, that
        is no record of its own and that its prose is part of
        (`_subpoint_prose`), and as no other line."""
        self._add_supplementary_subpoints(entries_by_code)
        self._route_overflow_entries()

    def _add_supplementary_subpoints(self, entries_by_code: dict[str, list[dict]]) -> None:
        """#1205: write each `SUBPOINT_CODES` entry's provably-unrendered prose
        under its rendered line as a tracked deletion (stage6/supplementary.py).
        Skipped unless `supplementary_subpoints` and `emit_track_changes` are
        both on: with track changes off a deletion is already accepted.

        `_subpoint_lines` already holds the appointment-title duties the
        positions writer made sub-points (`_add_title_duties`); they join the
        haystack, so the same duties are not planned again from the entry's
        text. The row-receipt ledger says which rows each entry wrote: a
        degree's, a leadership role's, a committee's, a talk's, a training
        position's, a membership's or an editorial board membership's prose
        goes only under its own (`supplementary._own_rows`), a clinical
        leadership role's under its own line (`supplementary._own_lines`),
        and a publication's under its own citation, one not written as a
        tracked change (`supplementary._own_citation`). A
        record of its own beside the entry's that the #221 recovery after
        this re-emits (`_record_line_verdicts`, its verdict on the document
        so far) is left to that recovery, and so is any record line of a
        membership's (`supplementary._left_to_recovery`); the recovery reads
        a planned sub-point's lines as the CV wrote them (`_subpoint_prose`,
        `SubPoint.source_lines`) only as a line, of any entry, that is no
        record of its own and that they are part of. A
        clinical leadership role the content overflow takes gets its
        sub-point only when it and the role's line hold every part of the
        overflow's text (`supplementary.yields_to_overflow`); otherwise the
        overflow is written, as with sub-points off. A line that restates the
        line it goes under is written without that span
        (`supplementary.unrestated`); the recovery and the overflow read it
        whole, so neither changes, and the placement records it whole
        (`SubpointPlacement.lines`), so the doctor reads it as the CV wrote
        it too. A sub-point left with no paragraph is written nowhere but
        still stands for its entry."""
        if not (self.supplementary_subpoints and self.emit_track_changes):
            return
        out_lines = self._rendered_output_lines(joined_as_lines=True) + self._subpoint_lines
        haystack = supplementary.rendered_haystack(out_lines, self.doc, self._planner_lines)
        appendix_idx = self._find_header_paragraph("T. APPENDIX")
        appendix = self.doc.paragraphs[appendix_idx]._p if appendix_idx is not None else None
        candidates = list(supplementary.anchor_candidates(self.doc, appendix))
        planned = supplementary.plan_subpoints(entries_by_code, haystack, candidates,
                                               self._subpoint_section_spans(),
                                               self._subpoint_excluded_tables,
                                               self._row_receipts.elements_for,
                                               functools.partial(
                                                   _record_line_verdicts,
                                                   _recovery_view(out_lines, entries_by_code)))
        overflow_texts = {id(entry): entry.get('text') for entry, _para, _code in self._overflow_entries}
        planned = [subpoint for subpoint in planned
                   if not supplementary.yields_to_overflow(subpoint, overflow_texts.get(subpoint.entry_id))]
        revision = supplementary.Revision(
            self._revision_id, datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ'))
        for subpoint in planned:
            self._subpoint_prose.extend(subpoint.source_lines())
            self._subpoint_entry_ids.add(subpoint.entry_id)
            if not subpoint.paragraphs:
                continue  # its every line only restated its anchor, which prints them
            subpoint = subpoint._replace(paragraphs=tuple(
                self._sanitize_run_text(text) for text in subpoint.paragraphs))
            supplementary.write_subpoint(subpoint, revision)
            self._subpoint_placements.append(supplementary.SubpointPlacement(
                subpoint.element_idx_start, subpoint.code, subpoint.paragraphs,
                tuple(self._sanitize_run_text(line) for line in subpoint.written_from)))
        self._revision_id = revision.next_id
        self.stats['supplementary_subpoints'] = len(self._subpoint_placements)
        self.stats['track_changes_added'] += sum(len(sp.paragraphs) for sp in planned)

    def _show_dedup_drops(self) -> None:
        """#2174: write each entry dedup dropped as a near-duplicate as a
        tracked deletion after the rows of the entry it was judged a copy of
        (that entry's keeper, when it was dropped in turn), so Reject All
        restores it when dedup was wrong, and Accept All gives the render
        without it. Removed outright, as before: an exact copy
        (`_is_exact_copy`), a drop whose keeper has no row in the document,
        and one whose keeper's rows print every word of it (`_printed_by`). Each decision records which (`shown_as`, for the doctor).
        Skipped with track changes off, where a deletion is already accepted."""
        if not self.emit_track_changes:
            return
        keeper = {id(dropped): kept for _decision, dropped, kept in self._dedup_pairs}
        revision = supplementary.Revision(self._revision_id, datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ'),
                                          supplementary.DEDUP_AUTHOR)
        for decision, dropped, kept in self._dedup_pairs:
            for _ in self._dedup_pairs:  # bounded: each step follows one drop
                if id(kept) not in keeper:
                    break
                kept = keeper[id(kept)]
            elements = self._row_receipts.live_elements_for(kept)
            texts = tuple(self._sanitize_run_text(' '.join(line.split()))
                          for line in (dropped.get('text') or '').splitlines() if line.strip())
            if _is_exact_copy(decision, dropped, kept):
                decision['shown_as'] = DEDUP_SHOWN_REMOVED
            elif _label_fragment(dropped, kept):
                decision['shown_as'] = DEDUP_SHOWN_LABELS
            elif not elements or not texts:
                decision['shown_as'] = DEDUP_SHOWN_UNPLACED
            elif _printed_by(dropped, elements):
                decision['shown_as'] = DEDUP_SHOWN_PRINTED
            else:
                supplementary.write_after(elements[-1], texts, revision, self.doc)
                decision['shown_as'] = DEDUP_SHOWN_TRACKED
                self.stats['track_changes_added'] += len(texts)
        self._revision_id = revision.next_id

    def _subpoint_section_spans(self) -> dict[str, supplementary.SectionSpan]:
        """Per `SUBPOINT_CODES` code, the body span of its WCM section: from the
        heading `_SUBPOINT_SECTION_HEADERS` or else `_get_wcm_section_header`
        names to the next major heading (`_find_section_end_paragraph_idx`). A
        code whose heading is not in the document has no span, and its prose
        is not placed."""
        body = list(self.doc.element.body.iterchildren())
        position = {id(element): i for i, element in enumerate(body)}
        paragraphs = self.doc.paragraphs
        spans = {}
        for code in sorted(supplementary.SUBPOINT_CODES):
            header_idx = self._find_header_paragraph(
                _SUBPOINT_SECTION_HEADERS.get(code) or self._get_wcm_section_header(code))
            if header_idx is None:
                continue
            end_idx = self._find_section_end_paragraph_idx(header_idx)
            spans[code] = supplementary.SectionSpan(
                position[id(paragraphs[header_idx]._p)],
                position[id(paragraphs[end_idx]._p)] if end_idx is not None else None)
        return spans

    def _recover_appendix_lines(self, written: list[UnmappedEntry],
                                pre_dedup_entries_by_code: dict[str, list[dict]],
                                cv_owner: Mapping[str, object] | None,
                                given_by_section: Mapping[str, Sequence[dict]] | None = None,
                                ) -> list[RecoveredLine]:
        """The reconsider pass, the unrendered-record recovery, then the
        entries no section rendered (#2237), each bulleting leftovers into the
        Appendix; returns those bullets. The Appendix note box then states the
        total, *written* numbered lines included."""
        recovered = list(self._reconsider_appendix_entries() or [])
        recovered += self._recover_unrendered_records(pre_dedup_entries_by_code, cv_owner) or []
        recovered += self._route_unrendered_entries(given_by_section or {}, cv_owner)
        self._set_appendix_note_count(len(written) + len(recovered))
        return recovered

    def _route_unrendered_entries(self, given_by_section: Mapping[str, Sequence[dict]],
                                  cv_owner: Mapping[str, object] | None) -> list[RecoveredLine]:
        """Copy into the Appendix, verbatim and with a reviewer comment, each
        entry a section was given and the receipts call lost (#2237): no live
        row renders it and none was set aside. Runs last, so every other
        writer has had its say. Two guards:

        - The page must provably lack it (`_provably_unrendered`). Only the
          `LINTED_SECTIONS` receipts are complete; another section's writer
          can render an entry without a receipt, and its words then vouch.
        - It must not be furniture: the Appendix's own filter
          (`is_appendix_furniture`) or #2174's bare-label shape keeps it out.

        Each copy is receipted, so its section counts it `elsewhere`, and is
        returned for the Appendix-diversion warning (recovered unrendered).
        Off with `recover_unrendered_records`, like the #221 safety net. M1
        is not read: the research summary owns it (verbatim since #2232),
        and `_m1_appendix_entries` decides which M1 entries reach the
        Appendix."""
        if not self.recover_unrendered_records:
            return []
        lost = [entry for section, entries in self._row_receipts.lost_entries(given_by_section).items()
                if section != _RESEARCH_SUMMARY_SECTION for entry in entries]
        if not lost:
            return []
        printed = set(_words(' '.join(self._rendered_output_lines(
            exclude_instruction_box=True, include_tracked_insertions=True))))
        owner_tokens = _owner_signature_tokens(cv_owner)
        routed: dict[tuple[str, ...], list[dict]] = {}  # one copy per wording
        for entry in lost:
            text = entry.get('text')
            if (_provably_unrendered(text, printed) and not _bare_labels(text)
                    and not is_appendix_furniture(entry, owner_tokens)):
                routed.setdefault(tuple(_words(text)), []).append(entry)
        if not routed:
            return []
        if self._find_header_paragraph("T. APPENDIX") is None:
            self._write_appendix_header(len(routed))
        lines = []
        for first, *copies in routed.values():
            code = str(first.get('taxonomy_code') or '?')
            text = self._sanitize_run_text(_clean_inline_tabs(first['text']))
            para = self._write_appendix_bullet(text)
            self._add_word_comment(para, UNRENDERED_ENTRY_COMMENT.format(code=code),
                                   author="Classification")
            for entry in (first, *copies):
                self._row_receipts.wrote(para._p, entry)
            lines.append(RecoveredLine(code, text))
        return lines

    def _write_appendix_bullet(self, text: str) -> Paragraph:
        """One "• text" line at the end of the document, in the Appendix."""
        para = self.doc.add_paragraph()
        _set_font(para.add_run(text))
        self._apply_list_bullet(para, level=0)
        self._after_appendix_note(para)
        return para

    def _add_remaining_to_appendix(self, remaining: list[tuple[str, str, float]],
                                   origins: Sequence[str] = ()) -> list[RecoveredLine]:
        """Add remaining unmappable segments to the appendix as bullet lines.

        Returns the taxonomy code and text of each segment actually written --
        one `RecoveredLine` per "• text" bullet, in write order -- the same
        "report back what was actually consumed" contract `_fill_appendix` and
        the passthrough writers use (#531-R2 finding F1); the text decides the
        warning's severity (#1221). A segment this method drops (blank,
        template-instruction, source-boilerplate) is NOT in the returned list.

        *origins*, when given, runs parallel to *remaining*: the
        `CODE_ORIGIN_*` of each segment's code, carried onto its
        `RecoveredLine` so the warning names the pass that coded it (#1225).
        Omitted, every code is the entry's own.
        """
        if not origins:
            origins = [CODE_ORIGIN_ENTRY] * len(remaining)
        # Filter BEFORE creating the section header so an all-noise batch
        # doesn't leave an empty T. APPENDIX behind (#213).
        lines = [
            RecoveredLine(code, text, origin)
            for (text, code, _), origin in zip(remaining, origins, strict=True)
            if text and text.strip()
            and not is_template_instruction(text)
            and not is_foreign_template_instruction(text)
            and not is_source_boilerplate(text)
        ]
        if not lines:
            return []

        # Find or create the T. APPENDIX section
        appendix_idx = self._find_header_paragraph("T. APPENDIX")

        if appendix_idx is None:
            # Create the appendix section; generate() restates the note's count.
            self._write_appendix_header(len(lines))

        # Add each remaining segment. The taxonomy code is an internal
        # pipeline identifier — keep it in a reviewer comment, never in the
        # faculty-facing text (#213).
        for line in lines:
            segment_text, original_code = line.text, line.code
            entry_para = self._write_appendix_bullet(segment_text)
            if segment_text == PII_REDACTED_NOTICE:
                # The A-820 addendum: ONE sidebar comment on the notice
                # saying what the policy removed -- categories, counts and
                # sections, never a value. Not a classification comment, so
                # it is emitted whatever `emit_comments` says (#153).
                self._add_word_comment(
                    entry_para, withheld_comment_text(relocate_withheld(
                        self._pii_result.withheld,
                        self._appendix_withheld_entry_indexes)),
                    author=WITHHELD_COMMENT_AUTHOR, always=True)
                continue
            self._add_word_comment(
                entry_para,
                f"Originally classified {original_code}; could not be mapped "
                f"to a template section.",
                author="Classification",
            )

        return lines

    def _rendered_output_lines(self, *, exclude_instruction_box: bool = False,
                               include_tracked_insertions: bool = False,
                               joined_as_lines: bool = False) -> list[str]:
        """Every rendered text line of the in-memory document: body paragraphs
        plus table cells. Two render-time divergences from run_doctor's
        read_docx_blocks (which walks only top-level tables, cell by cell):
        nested tables are recursed into, and each table row is ALSO emitted
        with its cells joined as one line, so a record rendered as a
        structured row (title / dates / institution cells) keeps its tokens
        together the way one source line does. Extra lines only ever ADD
        matches — fewer false "absent" verdicts, never more; the offline
        doctor may still WARN on rows this pass correctly judged rendered
        (reconciling lint 8's semantics is PR #223 scope).

        `exclude_instruction_box`: skip any table `_is_instruction_box_table`
        identifies, rather than reading its boilerplate as rendered content.
        Callers that run before `_remove_instruction_box` (generate() strips
        the box only after every content-search-based fill, so its own text
        is still in `self.doc` at that point -- see that call site's
        comment) and then treat "already rendered" as license to DROP
        content must opt in, or the box's own prompt text (e.g. "...enter
        'Not Applicable' or 'N/A'"..."'Local' refers to..."..."04/2022") can
        vouch for a real value that merely happens to match it, the value
        gets dropped, and the box is then deleted before save -- the value
        then appears nowhere in the output (round 4, A5IZ6Q). Default off:
        a caller that only ADDS content on an "unrendered" verdict
        (`_recover_unrendered_records`) loses nothing by leaving box text in
        the haystack, and changing that caller's matching behaviour is a
        separate, unaudited concern outside this flag's purpose.

        `include_tracked_insertions`: read text inside w:ins as well
        (`_paragraph_text`). The research summary and enriched citations are
        written as tracked insertions, so a caller asking whether the reader
        already sees a record must opt in (`_m1_appendix_entries`). Default
        off, which leaves every other caller's lines unchanged.

        `joined_as_lines`: read a K or L entry paragraph joined inline from
        several lines (#2019, `EntryParagraph.lines`) as those lines, one
        each, while its text is still the joined text. The #1205 planner
        opts in, so the join decides nothing it offers: the joined line
        pools its lines' words, and a source sentence that one sub-line
        paraphrases read as printed (#2024: 11 K1 sub-points lost). So is a
        citation without #1570's additions (`_plan_citation_as`), and a
        Mentoring Period cell, in its cell and its row's joined line, without
        the class-of phrase it prints (`_plan_period_as`, #2004).
        """
        lines: list[str] = []

        def add(text: str) -> None:
            for ln in str(text or '').split('\n'):
                if ln.strip():
                    lines.append(ln)

        def walk_table(tbl: Table) -> None:
            for row in tbl.rows:
                cell_texts = []
                for cell in row.cells:
                    cell_text = '\n'.join(self._output_text(p, include_tracked_insertions, joined_as_lines)
                                          for p in cell.paragraphs)
                    if cell_text.strip():
                        cell_texts.append(cell_text)
                        add(cell_text)
                    for nested in cell.tables:
                        walk_table(nested)
                if len(cell_texts) > 1:
                    add(' | '.join(' '.join(t.split()) for t in cell_texts))

        for para in self.doc.paragraphs:
            add(self._output_text(para, include_tracked_insertions, joined_as_lines))
        for tbl in self.doc.tables:
            if exclude_instruction_box and self._is_instruction_box_table(tbl):
                continue
            walk_table(tbl)
        return lines

    def _output_text(self, para: Paragraph, include_tracked_insertions: bool,
                     joined_as_lines: bool) -> str:
        """`para`'s text as `_rendered_output_lines` reads it
        (`_paragraph_text`), or with `joined_as_lines` the lines
        `_planner_lines` holds for it, one per line, while it still prints
        the text they were recorded for."""
        text = _paragraph_text(para, include_tracked_insertions)
        planned = self._planner_lines.get(para._p) if joined_as_lines else None
        return '\n'.join(planned[1]) if planned and planned[0] == text else text

    def _recover_unrendered_records(self, entries_by_code: dict[str, list[dict]],
                                    cv_owner: Mapping[str, object] | None = None,
                                    ) -> list[RecoveredLine]:
        """Post-render safety net (#221): re-emit record lines the structured
        render dropped.

        The structured-fields-only render paths keep the stage-4-extracted
        record and silently drop the unextracted remainder record lines of a
        fused multi-record entry (and most of those paths never reach the #214
        overflow pipeline at all). This pass runs after every section — and the
        overflow/reconsider passes — has rendered, checks each record-like line
        of every entry (pre-dedup, so records fused into a deduped-away entry
        are covered) against the in-memory document (mirroring run_doctor
        lint 8), and re-inserts the provably-absent ones as verbatim bullets in
        the entry's own section, with the appendix as the guaranteed-no-loss
        fallback. Lines that cannot be VERIFIED absent are never re-inserted:
        duplicating faculty-facing content is worse than leaving a loss for the
        offline doctor to flag.

        `self.recover_unrendered_records=False` disables ONLY the record-line
        recovery above -- never the #820 withheld notice and its Word comment
        below. Those must reach the reader whenever `_pii_result.withheld` is
        non-empty regardless of this flag (#820 R3 finding 3): the pass has
        already stripped the PII either way, and gating the reader's only
        indication of that behind an unrelated recovery toggle was a second,
        silent loss on top of the first.

        Returns the `RecoveredLine` of each bullet `_add_remaining_to_appendix`
        actually wrote for the lines that landed in the appendix fallback
        (#531-R2 finding F1) -- `[]` when nothing fell through to the
        appendix. The #820 withheld notice is written by its own call and is
        never in the returned list: it is not a recovered entry. *cv_owner*
        lets the A-orphan recovery recognise the owner's own running header
        (#1221).
        """
        appendix_batch = []   # (text, code, coverage) for _add_remaining_to_appendix
        n_recovered = 0

        if self.recover_unrendered_records:
            # #1205: an appointment title's duties, written under its row.
            view = _recovery_view(self._rendered_output_lines() + self._subpoint_lines,
                                  entries_by_code)
            # Tokens (letters and number runs) of the tab parts recovered so far.
            part_token_sets: list[set] = []

            for code, entries in entries_by_code.items():
                for entry in entries:
                    records = _entry_records(code, entry)
                    if records is None:
                        continue  # not a fused multi-record entry
                    coverage = (rendered_extraction_coverage(entry) or {}).get(
                        'extraction_coverage_percent', 0)
                    deferred: list[str] = []
                    for line in records.lines:
                        if not _record_line_lost(line, code, entry, records, view):
                            continue
                        if _tab_part_recovered(line, part_token_sets):
                            # The same record, recovered earlier as a tab part
                            # (this line may be a tab part or a plain line).
                            continue
                        # #1205: a line, no record of its own, that holds or is
                        # part of any written sub-point's prose (duties, now
                        # under their row) is not re-emitted, and vouches below
                        # as its re-emitted copy does with sub-points off.
                        if _recovers_beside_subpoints(line, entry, records, self._subpoint_prose):
                            inserted = self._insert_reconsidered_segment(
                                line, code,
                                comment=(
                                    f"Recovered: this record from the source CV was not "
                                    f"rendered by the structured {code} section. "
                                    f"Review placement and formatting."
                                ))
                            if not inserted:
                                appendix_batch.append((line, code, coverage))
                            self.stats['unrendered_records_recovered'] += 1
                            n_recovered += 1
                        # Count the re-inserted line as rendered so a
                        # near-identical variant in another pre-dedup entry
                        # (trailing period, 'Sep' vs 'Sept') is verified rendered
                        # instead of inserted a second time — dedup drops entries
                        # precisely because they near-duplicate a kept one, so
                        # exact-squash matching is not enough.
                        # Tab siblings share their vocabulary and differ in the
                        # dates: one recovered part must not vouch for the next
                        # (#1243), so they vouch once the entry is done.
                        if line in records.tab_parts:
                            deferred.append(line)
                        else:
                            view = view._replace(haystack=_vouch_for_lines(
                                [line], view.haystack, view.t_line_token_sets,
                                view.line_token_sets, view.line_value_sets))
                    _vouch_for_tab_parts(deferred, view.t_line_token_sets, part_token_sets)

            # Unconsumed A-coded orphans (#316) are part of the SAME record-
            # recovery safety net the flag above governs -- gated with it,
            # unlike the notice below.
            appendix_batch.extend(self._unconsumed_personal_data_batch(
                view.haystack, _owner_signature_tokens(cv_owner)))

        recovered: list[RecoveredLine] = []
        if appendix_batch:
            recovered = self._add_remaining_to_appendix(appendix_batch)

        if self._pii_result.withheld:
            # The withheld notice is NOT part of the recovery safety net: the
            # #820 pass has already stripped the PII from `entry['text']`
            # regardless of this flag, so suppressing the reader's only
            # indication of that behind an unrelated toggle was a second,
            # silent loss on top of the first (#820 R3 finding 3). One
            # notice per document, not one per entry. Written by its own
            # call, after the recovered lines, so its 'A' never reaches the
            # appendix_diversion report as a recovered entry (#531).
            self._add_remaining_to_appendix([(PII_REDACTED_NOTICE, 'A', 0)])

        if self.verbose and n_recovered:
            logger.info(f"  Recovered {n_recovered} unrendered record line(s) "
                        f"({len(appendix_batch)} routed to appendix)")

        return recovered

    def _unconsumed_personal_data_batch(self, haystack: str,
                                        owner_tokens: OwnerTokens = OwnerTokens(),
                                        ) -> list[tuple[str, str, float]]:
        """A-coded entries that reached no Personal Data slot and no page.

        'A' is listed in `mapped_codes`, whose comment says "unused A entries
        go to appendix" -- they did not. The exclusion covered the whole code,
        on the stated assumption that "A entries are all used in Personal Data
        section". The corpus refutes it: `_fill_personal_data` reads only
        phone/address/email, so an entry carrying "Citizenship: US", "Fax: ..."
        or "Foreign Languages: ..." is consumed by nothing and then excluded
        from the appendix as well. 145 such orphans exist across 80 of the 100
        corpus CVs.

        Two filters, at deliberately different granularities:

        - Already-rendered entries are skipped. Most orphans are the faculty
          member's own name/title banner, which renders from `cv_owner` rather
          than from the A entry -- 75 of 76 are already on the page, and
          appending them would be pure duplication. A banner the page holds in
          another form ("Name: <owner>"), and a running header (the owner's
          name with a page number or a Word field code), are skipped by
          `is_page_furniture` with *owner_tokens* (#1221), and so is an entry
          stage 3b moved out of T while naming a structural kind its text has
          (`reclassified_structural_reason`, #1431: the CV's own date), and
          a labelled email address the page already shows (`labelled_email`).
        - A PII-withheld entry renders its RESIDUAL text -- `entry['text']`
          after `run_pii_pass` (#820 piece 2, `pii_pass.py`) has already cut
          only the withheld fragment(s) out of it (`_cut_spans`), not the
          whole entry (#821 R2 F3 / #834: a fused orphan carrying BOTH a
          withheld fragment and unrelated content -- e.g. "Home Phone: ..."
          fused with "Citizenship: US" -- used to lose the citizenship line
          too, because the whole entry was denied on the fragment-level
          pass's OWN `_pii_withheld` flag, a category mismatch: that flag
          means "this entry was TOUCHED", not "this entry is entirely PII").
          Rendering the residual only applies when the pass actually cut a
          RAW-TEXT fragment (`entry['_pii_fragments']` non-empty): a
          field-key-only withhold (the PII lived in `extracted_fields`,
          e.g. `marital_status_spouse`, and never appeared in `entry['text']`
          at all) leaves the raw text completely untouched -- usually the
          entry's own uninformative label ("Additional information") with
          nothing left to say once its one associated value is gone, so
          that whole entry stays denied, same as before this fix. Likewise
          a raw-text cut whose residual comes out empty (the whole text WAS
          the withheld value, e.g. a bare "Date of Birth: ...") still
          contributes nothing. Either way the single document-wide notice
          already tells the reader something was withheld.
        """
        batch: list[tuple[str, str, float]] = []
        redacted = 0
        for entry in getattr(self, '_unconsumed_personal_data', []):
            # #820 piece 2 / #821 R2 F3: read the pre-render pass's own
            # verdict (`entry['_pii_withheld']`) and its already-cut
            # `entry['text']`, not a second PII scan. By this point
            # `run_pii_pass` has already stripped every in-scope fragment
            # and PII-keyed `extracted_fields` entry it found, so
            # re-running `_pii_fragments`/`_PII_FIELD_KEY_RE` here would
            # find nothing left to redact on -- the two call sites must not
            # diverge from the pass. What remains in `entry['text']` is, by
            # construction, content the policy did NOT withhold.
            raw_text = entry.get('text', '') or ''
            text = _clean_inline_tabs(raw_text).strip()
            if entry.get('_pii_withheld'):
                # A raw-text cut (`_pii_fragments` non-empty) can leave a
                # real residual; a field-key-only withhold cannot (the raw
                # text was never touched) -- see the method docstring. A
                # bare-label cut whose value the pass could not reach
                # (`_pii_cut_left_a_bare_label`) means the VALUE never got
                # cut at all and is hiding in what looks like a safe
                # residual -- refuse it too (#821 R2 F3 safety check).
                # Either way this entry had protected data removed from it,
                # so it counts as redacted (#821 R3 F-H). Before the #834
                # residual fix every withheld entry was dropped whole, so
                # "redacted" and "dropped" were one population; leaving the
                # counter on the drop-only branch silently redefined it as
                # "entries dropped" and under-reported the redaction on
                # exactly the entries the residual fix changed.
                # `personal_data_recovered` right below is the count of what
                # RENDERED, so the two together still separate the cases.
                redacted += 1
                fragments = entry.get('_pii_fragments') or []
                if fragments and not _pii_cut_left_a_bare_label(entry):
                    text = _strip_dangling_separators(text).strip()
                    if text and _squash(text) not in haystack:
                        batch.append((text, 'A', 0))
                        index = entry.get('_pii_entry_index')
                        if index is not None:
                            self._appendix_withheld_entry_indexes.add(index)
                        continue
                continue
            if not text:
                continue
            if _squash(text) in haystack or is_page_furniture(text, owner_tokens):
                continue
            if reclassified_structural_reason(raw_text, entry.get('classification_reasoning'), owner_tokens):
                continue
            email = labelled_email(text)
            if email and _squash(email) in haystack:
                continue
            batch.append((text, 'A', 0))

        # The withheld notice itself is NOT added here: it must reach the
        # reader whenever `self._pii_result.withheld` is non-empty regardless
        # of `self.recover_unrendered_records`, and this method only runs
        # when that flag is on (#820 R3 finding 3) -- `_recover_unrendered_
        # records` appends the notice itself, unconditionally.
        self.stats['personal_data_recovered'] = len(batch)
        self.stats['personal_data_redacted'] = redacted
        return batch


    @staticmethod
    def _is_overflow_candidate(entry: dict) -> bool:
        """`is_overflow_candidate`, reachable from the section mixins."""
        return is_overflow_candidate(entry)

    def _add_entry_comments(self, para: Paragraph, entry: dict,
                            entry_paras: list[Paragraph] | None = None) -> None:
        """Add all relevant comments from an entry to the paragraph.

        Collects comments from various upstream pipeline stages:
        - Stage 2/3: Classification reasoning, taxonomy assignment notes
        - Stage 4: Extraction notes, coverage warnings
        - Stage 5: Enrichment status, validation warnings

        `entry_paras` is every paragraph the entry rendered into, for the
        callers that split one entry across several bullets and attach the
        comments to the first of them. Only the low-coverage overflow check
        below reads it; comments themselves still go on `para`. Left None by
        every caller that renders an entry as a single paragraph, and the
        check then measures `para` exactly as it always did.

        Every caller passes the entry `para` renders, so this is also where
        that row's receipt is recorded (#534).
        """
        self._row_receipts.wrote(para._p, entry)
        comments_to_add = []

        # Classification reasoning from Stage 2/3
        classification_reasoning = entry.get('classification_reasoning')
        if classification_reasoning:
            taxonomy_code = entry.get('taxonomy_code', '?')
            confidence = entry.get('taxonomy_confidence') or entry.get('confidence', '')
            conf_str = f" (confidence: {confidence})" if confidence else ""
            comments_to_add.append({
                'text': f"Classified as {taxonomy_code}{conf_str}: {classification_reasoning}",
                'author': "Classification"
            })

        # Fragment information
        if entry.get('is_fragment'):
            fragment_info = entry.get('fragment_reasoning', 'Entry identified as fragment')
            fragment_of = entry.get('fragment_of', '')
            if fragment_of:
                fragment_info += f" (part of entry {fragment_of})"
            comments_to_add.append({
                'text': f"Fragment: {fragment_info}",
                'author': "Classification"
            })

        # T-validation notes
        if entry.get('t_validation_applied'):
            comments_to_add.append({
                'text': "T-validation was applied to this entry",
                'author': "Validation"
            })

        # Reasoning conflict detection
        if entry.get('reasoning_conflict_detected'):
            comments_to_add.append({
                'text': "Classification conflict detected - review recommended",
                'author': "Validation"
            })

        # Extraction coverage warnings
        # Skip for K-codes (teaching entries) since they have free-form content like director names
        # that aren't separate extraction fields, and skip if Stage 5c has already formatted the entry
        taxonomy_code = entry.get('taxonomy_code', '')
        is_k_code = taxonomy_code.startswith('K')

        extraction_coverage = rendered_extraction_coverage(entry)
        if isinstance(extraction_coverage, dict) and not is_k_code and not _has_formatted_text(entry):
            coverage_pct = extraction_coverage.get('extraction_coverage_percent', 100)
            if coverage_pct and coverage_pct < LOW_COVERAGE_COMMENT_PCT:
                unextracted = extraction_coverage.get('unextracted_words', [])
                unextracted_str = ', '.join(unextracted[:5]) if unextracted else ''
                comments_to_add.append({
                    'text': f"Low extraction coverage ({coverage_pct:.0f}%). Unextracted: {unextracted_str}",
                    'author': "Extraction"
                })

                # Collect for content overflow routing if coverage is low on a
                # substantial entry (thresholds: `is_overflow_candidate`).
                original_text = entry.get('text', '')
                if is_overflow_candidate(entry):
                    # Skip if the paragraph already contains most of the original text
                    # (e.g., bullet entries that render full original_text directly)
                    # Measure what the ENTRY rendered, not just `para`. The
                    # bullet fallbacks split one entry over N paragraphs and
                    # attach the comments to the FIRST of them, so reading
                    # `para.text` alone scored a fully-rendered entry at 1/N
                    # covered and handed it to `_route_overflow_entries`,
                    # which re-emitted the whole entry underneath the bullets
                    # that already carried every word of it (#476 review).
                    rendered_paras = entry_paras if entry_paras is not None else ([para] if para else [])
                    para_text_len = len(' '.join(p.text.strip() for p in rendered_paras).strip())
                    para_already_has_content = para_text_len >= len(original_text) * 0.8
                    if not para_already_has_content:
                        self._overflow_entries.append((entry, para, taxonomy_code))

        # Direct comment fields
        for field_name in ['comment', 'pipeline_comment', 'extraction_comment',
                           'classification_comment', 'validation_comment', 'note']:
            if entry.get(field_name):
                comments_to_add.append({
                    'text': entry[field_name],
                    'author': "CV Pipeline"
                })

        # Comments in extracted_fields
        fields = entry.get('extracted_fields') or {}
        if fields.get('comment'):
            comments_to_add.append({
                'text': fields['comment'],
                'author': "Extraction"
            })
        if fields.get('note'):
            comments_to_add.append({
                'text': fields['note'],
                'author': "Extraction"
            })

        # Narrative field - substantive prose that doesn't fit structured fields
        # Include as comment so reviewers can see the full context
        # EXCEPT for M2A/M2B/M2C grants where narrative is shown in "Major project goals" row
        taxonomy_code = entry.get('taxonomy_code', '')
        skip_narrative_comment = taxonomy_code in ('M2A', 'M2B', 'M2C')

        narrative = fields.get('narrative', '')
        if isinstance(narrative, list):  # an older stage-4 shape; it crashed the Appendix (#2028)
            narrative = ' '.join(map(str, narrative))
        if narrative and len(narrative.strip()) > 10 and not skip_narrative_comment:
            # Truncate very long narratives for readability
            if len(narrative) > 500:
                narrative_text = narrative[:500] + '... [truncated]'
            else:
                narrative_text = narrative
            comments_to_add.append({
                'text': f"Narrative: {narrative_text}",
                'author': "Extraction"
            })

        # Enrichment data comments
        enrichment_data = entry.get('enrichment_data', {})
        if enrichment_data.get('comment'):
            comments_to_add.append({
                'text': enrichment_data['comment'],
                'author': "Enrichment"
            })

        # Validation warnings
        if entry.get('validation_warning'):
            comments_to_add.append({
                'text': f"Warning: {entry['validation_warning']}",
                'author': "Validation"
            })
        if entry.get('extraction_warning'):
            comments_to_add.append({
                'text': f"Extraction warning: {entry['extraction_warning']}",
                'author': "Extraction"
            })

        # Reclassification notes (e.g., grants moved from Current to Completed)
        if entry.get('reclassification_note'):
            comments_to_add.append({
                'text': entry['reclassification_note'],
                'author': "Reclassification"
            })

        # Add all collected comments
        for comment_info in comments_to_add:
            self._add_word_comment(para, comment_info['text'], author=comment_info['author'])

    def _add_word_comment(self, para: Paragraph, comment_text: str, author: str = "CV Pipeline",
                          always: bool = False):
        """Add a Word comment to a paragraph that appears in the sidebar.

        Creates proper Word comment structure with:
        - commentRangeStart/End markers in document
        - commentReference in the text
        - comment content stored for comments.xml

        A multi-line `comment_text` renders one comment paragraph per line
        (`_create_comments_xml`).
        """
        # Issue #153: when classification comments are disabled, emit nothing.
        # Skipping here means no commentReference is added and _comments stays
        # empty, so _finalize_comments never creates a comments.xml part.
        # `always=True` is for the one comment that is NOT a classification
        # comment -- the withheld-data summary (A-820 addendum) -- which the
        # reader must see whatever that toggle says.
        if not self.emit_comments and not always:
            return
        try:
            comment_id = str(self._comment_id)
            self._comment_id += 1

            # Get the paragraph element
            p = para._p

            # Add comment range start right after pPr (pPr must stay first per OOXML)
            comment_start = OxmlElement('w:commentRangeStart')
            comment_start.set(qn('w:id'), comment_id)
            pPr = p.find(qn('w:pPr'))
            if pPr is not None:
                pPr.addnext(comment_start)
            else:
                p.insert(0, comment_start)

            # Add comment range end and reference at the end
            comment_end = OxmlElement('w:commentRangeEnd')
            comment_end.set(qn('w:id'), comment_id)
            p.append(comment_end)

            # Create a run for the comment reference
            comment_ref_run = OxmlElement('w:r')
            comment_ref = OxmlElement('w:commentReference')
            comment_ref.set(qn('w:id'), comment_id)
            comment_ref_run.append(comment_ref)
            p.append(comment_ref_run)

            # Store comment for later addition to comments.xml
            self._comments.append({
                'id': comment_id,
                'author': author,
                'date': datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ'),
                'text': comment_text
            })

            self.stats['comments_added'] += 1
        except Exception as e:
            if self.verbose:
                logger.warning("  Warning: Could not add comment: %s", redacted_error_label(e))
                logger.debug("  Warning: Could not add comment: %s", e)

    def _add_track_change_insertion(self, para: Paragraph, text: str, author: str = "PubMed Enrichment"):
        """Mark text as an insertion (track change) that appears in Word's review mode.

        Creates proper Word track change structure with w:ins element.
        """
        # Issue #153: when track changes are disabled, render the inserted text
        # as a plain run (no w:ins). The text is the final/accepted content, so
        # the document reads as if the change were already accepted.
        if not self.emit_track_changes:
            return self._add_plain_run(para, text)
        try:
            revision_id = str(self._revision_id)
            self._revision_id += 1

            # Create the insertion element
            ins = OxmlElement('w:ins')
            ins.set(qn('w:id'), revision_id)
            ins.set(qn('w:author'), author)
            ins.set(qn('w:date'), datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ'))

            # Create a run inside the insertion
            run_elem = OxmlElement('w:r')

            # Add run properties for font
            rPr = OxmlElement('w:rPr')
            rFonts = OxmlElement('w:rFonts')
            rFonts.set(qn('w:ascii'), 'Arial')
            rFonts.set(qn('w:hAnsi'), 'Arial')
            rPr.append(rFonts)
            sz = OxmlElement('w:sz')
            sz.set(qn('w:val'), '22')  # 11pt = 22 half-points
            rPr.append(sz)
            run_elem.append(rPr)

            # Add the text. #552: lxml's raw `.text` setter raises on the
            # same control-code range python-docx's own Run.text rejects --
            # sanitize before assignment so an LLM-written field with a
            # stray control character doesn't kill the render. \t\n\r are
            # valid XML and are preserved (test_cell_separators.py:34-37
            # pins the tab contract downstream of this text).
            t = OxmlElement('w:t')
            # Bind once and test the SANITIZED string in the xml:space guard
            # below: a control character sitting in front of a leading space
            # (`\x0b Smith`) is stripped, so the raw text no longer says
            # whether the rendered run starts or ends with whitespace. Testing
            # `text` there let Word collapse that space and glue the run to
            # its neighbour.
            clean_text = self._sanitize_run_text(text)
            t.text = clean_text
            if clean_text.startswith(' ') or clean_text.endswith(' '):
                t.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
            run_elem.append(t)

            ins.append(run_elem)

            # Append to paragraph
            para._p.append(ins)

            self.stats['track_changes_added'] += 1
            return ins
        except Exception as e:
            if self.verbose:
                logger.warning("  Warning: Could not add track change: %s", redacted_error_label(e))
                logger.debug("  Warning: Could not add track change: %s", e)
            # Fall back to normal text
            run = para.add_run(text)
            _set_font(run)
            return run

    def _add_plain_run(self, para: Paragraph, text: str) -> Run:
        """Append `text` to `para` as an ordinary run in the document font --
        text that reads as the CV owner's own, with no tracked-change author."""
        run = para.add_run(self._sanitize_run_text(text))
        _set_font(run)
        return run

    def _add_track_change_deletion(self, para: Paragraph, text: str, author: str = "LLM Formatter"):
        """Mark text as a deletion (track change) that appears in Word's review mode.

        Creates proper Word track change structure with w:del element.
        The deleted text will appear struck-through in Word's track changes view.
        """
        # Issue #153: when track changes are disabled, omit the deletion entirely
        # (the deleted text is the superseded/original content). The paired
        # insertion still emits the final text as a plain run, so the accepted
        # version is what remains.
        if not self.emit_track_changes:
            return None
        try:
            revision_id = str(self._revision_id)
            self._revision_id += 1

            # Create the deletion element
            del_elem = OxmlElement('w:del')
            del_elem.set(qn('w:id'), revision_id)
            del_elem.set(qn('w:author'), author)
            del_elem.set(qn('w:date'), datetime.now().strftime('%Y-%m-%dT%H:%M:%SZ'))

            # Create a run inside the deletion
            run_elem = OxmlElement('w:r')

            # Add run properties for font and strikethrough
            rPr = OxmlElement('w:rPr')
            rFonts = OxmlElement('w:rFonts')
            rFonts.set(qn('w:ascii'), 'Arial')
            rFonts.set(qn('w:hAnsi'), 'Arial')
            rPr.append(rFonts)
            sz = OxmlElement('w:sz')
            sz.set(qn('w:val'), '22')  # 11pt = 22 half-points
            rPr.append(sz)
            run_elem.append(rPr)

            # Add the deleted text element (w:delText instead of w:t). #552:
            # same lxml `.text` control-character raise as the insertion
            # path -- sanitize before assignment, preserving \t\n\r.
            delText = OxmlElement('w:delText')
            # Same ordering as the insertion path above: the xml:space guard
            # has to read the sanitized string, not the raw one.
            clean_text = self._sanitize_run_text(text)
            delText.text = clean_text
            if clean_text.startswith(' ') or clean_text.endswith(' '):
                delText.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
            run_elem.append(delText)

            del_elem.append(run_elem)

            # Append to paragraph
            para._p.append(del_elem)

            self.stats['track_changes_added'] += 1
            return del_elem
        except Exception as e:
            if self.verbose:
                logger.warning("  Warning: Could not add track change deletion: %s", redacted_error_label(e))
                logger.debug("  Warning: Could not add track change deletion: %s", e)
            return None

    def _add_track_change_pair(self, para: Paragraph, original_text: str, new_text: str,
                                author: str = "LLM Formatter"):
        """Add a tracked change showing original text as deleted and new text as inserted.

        This creates the Word revision pattern where reviewers can accept/reject the change.
        """
        # First add the deletion (original text struck through)
        self._add_track_change_deletion(para, original_text, author=author)
        # Then add the insertion (new text)
        self._add_track_change_insertion(para, new_text, author=author)

    def _finalize_comments(self):
        """Add comments to the document's comments.xml part.

        This creates a proper comments.xml file in the document package
        so comments appear in Word's sidebar.
        """
        if not self._comments:
            return

        try:
            from docx.opc.constants import CONTENT_TYPE as CT
            from docx.opc.packuri import PackURI
            from docx.opc.part import Part

            # Create comments XML content
            comments_xml = self._create_comments_xml()

            # Check if comments part already exists
            comments_uri = PackURI('/word/comments.xml')
            comments_part = None

            for rel in self.doc.part.rels.values():
                if 'comments' in str(rel.reltype).lower():
                    comments_part = rel.target_part
                    break

            if comments_part is None:
                # Create new comments part
                # The relationship type for comments
                comments_reltype = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments'
                comments_content_type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml'

                # Create the part with XML content
                from docx.opc.package import OpcPackage
                package = self.doc.part.package

                # Add the part to the package
                comments_part = Part(
                    comments_uri,
                    comments_content_type,
                    comments_xml.encode('utf-8'),
                    package
                )

                # Add relationship from document part to comments part
                self.doc.part.relate_to(comments_part, comments_reltype)

                if self.verbose:
                    logger.info(f"  Created comments.xml with {len(self._comments)} comment(s)")
            else:
                # Append to existing comments
                # Parse existing and merge
                if self.verbose:
                    logger.info(f"  Added {len(self._comments)} comment(s) to existing comments.xml")

        except Exception as e:
            if self.verbose:
                logger.warning("  Warning: Could not create comments.xml: %s", redacted_error_label(e))
                # The traceback goes to DEBUG with the raw text, not to stderr (§4.7).
                logger.debug("  Warning: Could not create comments.xml: %s", e, exc_info=True)

    def _create_comments_xml(self) -> str:
        """Create XML content for comments.xml."""
        import html

        # Build comments XML
        lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>']
        lines.append('<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">')

        for comment in self._comments:
            # Escape special XML characters in text content
            escaped_text = html.escape(comment["text"], quote=True)
            escaped_author = html.escape(comment["author"], quote=True)

            lines.append(f'<w:comment w:id="{comment["id"]}" w:author="{escaped_author}" w:date="{comment["date"]}">')
            # One comment paragraph per text line: a newline inside a
            # single w:t collapses to a space in Word, which would run the
            # withheld-data summary's bullets together.
            for text_line in escaped_text.split("\n"):
                lines.append('<w:p>')
                lines.append('<w:r>')
                lines.append(f'<w:t xml:space="preserve">{text_line}</w:t>')
                lines.append('</w:r>')
                lines.append('</w:p>')
            lines.append('</w:comment>')

        lines.append('</w:comments>')
        return '\n'.join(lines)

    def _validate_output(self, entries_by_code: Mapping[str, object] | None = None) -> list[dict]:
        """Validate the generated document for common issues.

        Returns a list of structured warning dicts ({check, code, section,
        message, evidence}) — the message strings are what the VALIDATION
        WARNINGS banner prints, and the whole dict is persisted to the
        render-warnings sidecar for the run doctor (#228).
        This catches regressions in:
        - K sections: content should be bulleted, not combined into single entries
        - P section tables: should not have bare dates in column A
        - Other structural issues

        *entries_by_code* is the render's grouped entries: the empty-teaching
        check runs only when one of them is a teaching code, since a CV with no
        teaching entries has nothing to show there (#1221). None, for a caller
        with no entries to hand, runs it unconditionally, as before.
        """
        issues = []

        # Check 1: Bulleted sections should have separate bullets, not semicolon-combined entries
        # This applies to K (Teaching), L (Clinical), and other bulleted sections
        bulleted_sections = {
            'Didactic teaching': 'K1',
            'Clinical teaching': 'K2',
            'Administrative teaching': 'K3',
            'Continuing education': 'K4',
            'Clinical Practice': 'L1',
            'Clinical Leadership': 'L3',
        }
        for section_text, code in bulleted_sections.items():
            section_idx = self._find_paragraph_with_text(section_text)
            if section_idx is None:
                continue

            # Look at the next few paragraphs after the section header
            for i in range(section_idx + 1, min(section_idx + 5, len(self.doc.paragraphs))):
                para = self.doc.paragraphs[i]
                para_text = para.text.strip()
                if not para_text:
                    continue
                # Check if this looks like a combined entry (semicolon-separated list)
                if self._is_entry_paragraph(para) and para_text.count(';') > 3:
                    issues.append({
                        "check": "semicolon_fused_bullets",
                        "code": code,
                        "section": section_text,
                        "message": f"{code} ({section_text}): Content appears combined with semicolons instead of separate bullets",
                        "evidence": [para_text[:200]],
                    })
                break

        # Check 2: Committee/Administrative tables should not have bare dates in column A
        bare_date_pattern = re.compile(r'^[\|\s]*\d{4}(?:\s*[-–]\s*(?:\d{4}|present))?[\s]*$', re.IGNORECASE)
        for table in self.doc.tables:
            if len(table.rows) < 2:
                continue
            first_cell = table.rows[0].cells[0].text.strip() if table.rows[0].cells else ''
            if 'Committee' not in first_cell and 'Activity' not in first_cell:
                continue

            bare_dates = []
            for row in table.rows[1:]:
                col_a = row.cells[0].text.strip() if row.cells else ''
                if bare_date_pattern.match(col_a):
                    bare_dates.append(col_a)

            if bare_dates:
                issues.append({
                    "check": "bare_dates_in_table",
                    "code": None,
                    "section": first_cell[:30],
                    "message": f"Table '{first_cell[:30]}': {len(bare_dates)} rows have bare dates in column A (should be filtered)",
                    "evidence": bare_dates[:3],
                })

        # Check 3: Teaching section should have visible content (not just track changes)
        teaching_coded = entries_by_code is None or any(code in TEACHING_CODES for code in entries_by_code)
        teaching_idx = self._find_paragraph_with_text("EDUCATIONAL CONTRIBUTIONS")
        if teaching_idx is not None and teaching_coded:
            has_visible_bullets = False
            for i in range(teaching_idx + 1, min(teaching_idx + 30, len(self.doc.paragraphs))):
                para = self.doc.paragraphs[i]
                para_text = para.text.strip()
                if 'CLINICAL PRACTICE' in para_text.upper():
                    break
                if self._is_entry_paragraph(para) and len(para_text) > 5:
                    has_visible_bullets = True
                    break
            if not has_visible_bullets:
                issues.append({
                    "check": "no_visible_teaching_content",
                    "code": "K",
                    "section": "EDUCATIONAL CONTRIBUTIONS",
                    "message": "K (Teaching): No visible bulleted content found - may be using track changes only",
                    "evidence": [],
                })

        # Check 4: a record list fan-out kept whole, a record of which is not
        # in the document (#1187, stage6/fan_out.py `DeclinedList`).
        if self._declined_lists:
            issues.extend(unrendered_list_warnings(
                self._declined_lists, self._rendered_output_lines(include_tracked_insertions=True),
                self._declined_list_table_rows()))

        return issues

    def _declined_list_table_rows(self) -> list[list[str]]:
        """Each table's rows' text, nested tables included, for Check 4: a
        grant or mentee block writes one record one field per row, so no one
        line holds it (#1187: web26's M2A sub-awards)."""
        return [[' '.join(t.text or '' for t in row.iter(qn('w:t')))
                 for row in table._tbl.iterchildren(qn('w:tr'))]
                for table in self.doc.tables]


def run_stage6(input_path: str, output_path: str | None = None, verbose: bool = True,
               emit_track_changes: bool = True, emit_comments: bool = False,
               strip_template_instructions: bool = True,
               recover_unrendered_records: bool = True,
               original_doc_path: str | None = None,
               discover_original_doc: bool = True,
               llm_usage: LlmUsage | None = None,
               repair_protected_data: bool = False,
               supplementary_subpoints: bool = True,
               answers: RenderAnswers | None = None) -> str:
    r"""
    Run Stage 6 on a Stage 5 (or Stage 4) output file.

    Takes a PATH, not parsed data, and that is load-bearing for concurrency.
    Stage 6 rewrites entries in place as it renders: 12 sites, in four
    functions -- ``_correct_mismatch_if_needed`` here (4);
    ``stage6.render_check.normalize_retired_code`` (2);
    ``stage6.sections.positions._propagate_institution_to_subentries`` (3); and
    ``_copy_dates`` inside
    ``stage6.sections.positions._merge_grouped_appointments`` (3) -- touching
    six keys between them, not the two an earlier wording named:

    * ``entry['taxonomy_code']`` (3 sites), the rerouted code;
    * ``entry['taxonomy_code_original']`` (3), the code it was rerouted from,
      written beside each of those;
    * ``entry['extracted_fields']`` (2), installing a fresh ``{}`` on an entry
      that carried none, so the field writes below have somewhere to land;
    * ``fields['institution']`` (1), a parent's institution propagated into a
      sub-entry's ``extracted_fields``;
    * ``entry['institution_enrichment']`` (1), that parent's enrichment record
      copied across with it;
    * ``start_date`` and ``end_date`` inside ``extracted_fields`` (2), a
      grouped appointment's dates copied onto a member that has neither.

    Counted by::

        grep -rnE "[A-Za-z_][A-Za-z0-9_]*\['[a-z_]+'\] *=[^=]|\.setdefault\(" \
            src/unified_pipeline/stage_6_word_template.py src/unified_pipeline/stage6/

    which returns 21 lines today; the other 9 write to ``self.stats`` (2) or to
    a copy the function made itself (7: four in ``sections/research_support.py``,
    three in ``normalization/records.py``), so they reach no caller. Section M2 used to
    be among them -- it annotated ``entry['reclassification_note']`` and filled
    ``fields['percent_effort']`` -- but it now classifies on
    ``copy_entries_for_render`` clones, so those three writes stop at the
    section (``stage6/sections/research_support.py``). Re-run the grep rather
    than trusting the count: it is a snapshot, not an invariant.

    Because this function is handed a path and parses the JSON itself, every
    render owns the dicts it mutates, and the web path runs renders
    concurrently (``run_service.py`` starts each run in a thread and the
    orchestrator hands each stage to ``asyncio.to_thread``).

    Passing already-parsed stage 5 data in here to save a re-parse would be a
    natural-looking optimisation and would silently break that: two concurrent
    renders would then rewrite one another's entries mid-render. If the
    in-memory interface is ever wanted, deep-copy at the boundary or make the
    rewrites non-destructive first.

    Args:
        input_path: Path to enriched JSON file
        output_path: Optional output path
        verbose: Print progress
        emit_track_changes: Render edits as Word track changes (default True).
            When False, edits render as plain accepted text.
        emit_comments: Emit Word classification/pipeline comments (default False).
        recover_unrendered_records: Re-emit record lines of fused multi-record
            entries that the structured render provably dropped (#221;
            default True).
        original_doc_path: Optional path to the original Word document, for the
            personal-data fallback that recovers contact fields from it (#550).
            Both drivers pass the resolved source path; scripts/render_gate.py
            --source-dir supplies it the same way, through here rather than
            by constructing its own generator, so the gate measures the
            production entry point. Without it generate() falls back to the
            SAMPLE_CV_DIR guess.
        discover_original_doc: False renders with no source document when
            original_doc_path is None, skipping that guess (#732). Only
            scripts/render_gate.py passes it; default True.
        llm_usage: Optional LlmUsage the render's call_llm results are added
            to, so a driver can report stage 6's cost (#1177).
        repair_protected_data: After the render, remove the protected personal
            data the doctor's `protected_data_in_output` lint still finds in the
            document and write `<uid>_repairs.json` beside it (#1389; default
            False). Both drivers pass it from CVICHE_RUN_REPAIR.
        supplementary_subpoints: Write each entry's unrendered prose under
            it as a tracked deletion (#1205, stage6/supplementary.py; default
            True, the owner decision of 2026-10-09). Both drivers pass it from
            CVICHE_SUPPLEMENTARY_SUBPOINTS, which "0" turns off.
        answers: Optional RenderAnswers this render reads its model answers
            from and adds new ones to. The web driver keeps the first render's
            for the automatic repair, which renders the CV again.

    Returns:
        Path to generated document
    """
    generator = WCMTemplateGenerator(
        verbose=verbose,
        emit_track_changes=emit_track_changes,
        emit_comments=emit_comments,
        strip_template_instructions=strip_template_instructions,
        recover_unrendered_records=recover_unrendered_records,
        llm_usage=llm_usage,
        supplementary_subpoints=supplementary_subpoints,
        answers=answers,
    )
    output = generator.generate(input_path, output_path, original_doc_path=original_doc_path,
                                discover_original_doc=discover_original_doc)
    if repair_protected_data:
        # Lazy: repair imports the doctor, and doctor/lints/extraction.py imports this module.
        from unified_pipeline.repair.protected_data import repair_and_report
        repair_and_report(output)
    return output


def main():
    """CLI entry point."""
    import argparse

    parser = argparse.ArgumentParser(description='Stage 6: WCM Template Generation')
    parser.add_argument('input', help='Stage 5 enriched JSON file or document UID')
    parser.add_argument('--output', '-o', help='Output .docx path')
    parser.add_argument('--quiet', '-q', action='store_true', help='Suppress progress output')

    args = parser.parse_args()

    # Resolve input path - find the best source for entries
    # NOTE: Stage 4.5 only has research summary, not entries
    # So we need to find entries from Stage 5b/5/4, and research summary separately from Stage 4.5
    input_path = args.input
    if not os.path.exists(input_path):
        stage5b_dir = Path(__file__).parent / "outputs" / "stage_5b_institution_enrichment"
        stage5_dir = Path(__file__).parent / "outputs" / "stage_5_enrichment"
        stage4_dir = Path(__file__).parent / "outputs" / "stage_4_field_extraction"

        # Find entries from Stage 5b, then Stage 5, then Stage 4
        candidates = list(stage5b_dir.glob(f"*{input_path}*_institution_enriched.json"))
        if not candidates:
            candidates = list(stage5_dir.glob(f"*{input_path}*_enriched.json"))
        if not candidates:
            candidates = list(stage4_dir.glob(f"*{input_path}*_fields.json"))

        if candidates:
            input_path = str(candidates[0])
        else:
            logger.error(f"Error: Could not find input file: {args.input}")
            sys.exit(1)

    # Note: The research summary from Stage 4.5 is auto-loaded by generate() based on document_uid
    output_path = run_stage6(input_path, args.output, verbose=not args.quiet)
    logger.info(f"\nGenerated: {output_path}")


if __name__ == '__main__':
    main()
