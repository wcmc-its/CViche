"""A grant identified only by its number is admitted; a bare fragment is not (#486).

`_create_grant_table`'s sparsity guard (`research_support.py`, the
`has_title` / `has_substantive_info` / `has_grant_number_info` test) used to
require a title, or an agency plus a role/date -- an entry identified only by
its grant number had neither, so it was rejected and rendered nowhere at all,
even though grant_number itself has rendered into Award Source since #478/#479.

Corpus measurement, re-run from this worktree against the 66-CV farm
(`python3 probe_486_sparsity.py`, farm stage-5d/5b/4 inputs via the reference
arm's `_render_index.json`):

    Total M2A/M2B/M2C entries in farm: 336
    Rejected by the sparsity guard (no usable title, no agency+role/dates): 3
    Of those, carrying a grant_number (the #486 actionable subset): 1

      ODAWYA [M2C] grant_number='R21'  text='4.  Pending-NINR R21'

The other two guard rejections (farm 2100 M2A, `GLC5JG 022525` M2B)
carry no grant_number and stay rejected under this fix -- confirmed below by
construction (test_bare_grant_number_alone_still_rejected mirrors their shape:
an identifier or narrative with nothing to corroborate it).

The positive-control fixture below is ODAWYA's real M2C entry, read from
ODAWYA's `stage_5d_citation_formatted/` JSON (identical to its
`stage_5_enrichment/` JSON for this
entry -- the citation-formatting stage passed it through unchanged):
`extracted_fields` = {"grant_number": "R21", "title": None, "pi_role": None,
"co_investigators": None, "agency": "NINR", "total_funding_requested": None,
"submission_date": None}, `text` = "4.  Pending-NINR R21". Its one
corroborating field is `agency` ("NINR") -- the fix's gate admits agency
alongside dates, role and effort as the "second field," which is what this
real entry actually carries and is required for the render-gate expectation
that ODAWYA gains a table.

This file stays about the sparsity guard alone. The rest of section M2 -- the
bucket rules, the field fallbacks, the effort rules and the eight-row rendering
contract -- is pinned in `test_stage6_research_support_contract.py`, split out
because the two together run past a thousand lines.

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_grant_number_only_sparsity.py -p no:cacheprovider
"""

import logging
import sys
from pathlib import Path

import docx
import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage_6_word_template import WCMTemplateGenerator  # noqa: E402


def _generator():
    """A generator with just enough state to build one table or fill one section."""
    gen = WCMTemplateGenerator.__new__(WCMTemplateGenerator)
    gen._bullet_paras = set()
    gen.doc = docx.Document()
    gen.verbose = False
    gen.stats = {"tables_populated": 0, "entries_inserted": 0}
    gen._declined_grant_entries = []  # #839: _create_grant_table's decline path appends here
    return gen


def _cells(table):
    return {row.cells[0].text: row.cells[1].text for row in table.rows}


# --- #486: grant_number admitted, corroborated ----------------------------------

def test_grant_number_only_entry_is_admitted_with_a_real_farm_fixture():
    # ODAWYA's real M2C entry -- see module docstring for provenance.
    fields = {
        "grant_number": "R21",
        "title": None,
        "pi_role": None,
        "co_investigators": None,
        "agency": "NINR",
        "total_funding_requested": None,
        "submission_date": None,
    }
    entry = {"text": "4.  Pending-NINR R21", "taxonomy_code": "M2C",
              "extracted_fields": fields}
    table = _generator()._create_grant_table(fields, "M2C", entry)
    assert table is not None
    assert "R21" in _cells(table)["Award Source:"]


def test_grant_number_corroborated_by_dates_is_admitted():
    # Synthetic (constructed): dates as the corroborating field, per the
    # issue's own suggested fix, distinct from the real fixture's agency case.
    fields = {"grant_number": "K23 CA123456", "start_date": "07/2019"}
    table = _generator()._create_grant_table(fields, "M2A")
    assert table is not None
    assert "K23 CA123456" in _cells(table)["Award Source:"]


def test_grant_number_corroborated_by_role_is_admitted():
    # Synthetic: role/PI as the corroborating field.
    fields = {"grant_number": "R01 GM134307", "pi_role": "Co-Investigator"}
    table = _generator()._create_grant_table(fields, "M2B")
    assert table is not None
    assert "R01 GM134307" in _cells(table)["Award Source:"]


# --- #486: bare fragments stay rejected ------------------------------------------

def test_role_only_fragment_still_rejected():
    # The issue's own negative control: "Role: PI" alone, no grant number.
    fields = {"pi_role": "PI"}
    entry = {"text": "Role: PI", "taxonomy_code": "M2C", "extracted_fields": fields}
    assert _generator()._create_grant_table(fields, "M2C", entry) is None


def test_bare_grant_number_alone_still_rejected():
    # A grant number with no second corroborating field at all -- proves the
    # gate genuinely requires corroboration, not just any grant_number.
    fields = {"grant_number": "R21"}
    entry = {"text": "R21", "taxonomy_code": "M2C", "extracted_fields": fields}
    assert _generator()._create_grant_table(fields, "M2C", entry) is None


def test_narrative_with_no_identifier_still_rejected():
    # Mirrors the farm's other two guard rejections (farm 2100, GLC5JG):
    # agency and funding present, but no title, no dates/role, no grant_number.
    fields = {"agency": "Microvention", "total_funding": "$492,560"}
    entry = {"text": "Sponsored by: Microvention.\tFunding: $492,560",
             "taxonomy_code": "M2A", "extracted_fields": fields}
    assert _generator()._create_grant_table(fields, "M2A", entry) is None


# --- #2068: a status of its own, and what it is the status of, is a record ------

def _declined(fields, code="M2C", text="Pending Funding:\tLarchmont Trust"):
    entry = {"text": text, "taxonomy_code": code, "extracted_fields": fields}
    gen = _generator()
    table = gen._create_grant_table(fields, code, entry)
    assert (table is None) == (gen._declined_grant_entries == [entry])
    return table is None


def test_funder_with_a_stated_status_is_tabled_under_its_own_heading():
    # Synthetic, the VXTRLC 180 shape: a pending application has no title,
    # role or dates yet. Declined, it went to the Appendix and Pending Funding
    # printed "N/A" above it.
    fields = {"title": None, "agency": "Larchmont Trust", "status": "LOI submitted",
              "total_funding_requested": None, "submission_date": None}
    entry = {"text": "Pending Funding:\tLOI submitted to Larchmont Trust",
             "taxonomy_code": "M2C", "extracted_fields": fields}
    gen = _generator()
    table = gen._create_grant_table(fields, "M2C", entry)
    assert table is not None
    cells = _cells(table)
    assert (cells["Award Source:"], cells["Status:"]) == ("Larchmont Trust", "LOI submitted")
    assert gen._declined_grant_entries == []


@pytest.mark.parametrize("fields", [
    # No funder: the status is of the application the date or the number names.
    {"status": "LOI submitted", "submission_date": "06/2031"},
    {"status": "under review", "grant_number": "R21"},
    {"status": "Submitted 06/2031", "agency": "Larchmont Trust"},
])
def test_an_own_status_with_a_date_or_a_number_is_tabled_without_a_funder(fields):
    assert not _declined(fields)


@pytest.mark.parametrize("status", [None, "", "None", "N/A", "PENDING - none"])
def test_funder_alone_or_under_an_empty_section_label_still_rejected(status):
    # "Funding: <agency>" is a header (#839), and a status that only labels
    # an empty section is no status of this grant.
    assert _declined({"agency": "Larchmont Trust", "status": status})


@pytest.mark.parametrize("code, status", [
    ("M2C", "Pending"), ("M2C", "PENDING:"), ("M2C", "Submitted/Pending"), ("M2C", "Pending Funding"),
    ("M2A", "Active"), ("M2A", "Current"), ("M2A", "Current and Active Research Support"),
    ("M2A", "Ongoing"), ("M2B", "Completed"), ("M2B", "Past (Completed) Funding:"),
])
def test_a_status_that_only_names_a_bucket_does_not_make_a_header_a_record(code, status):
    # "Pending: <agency>" is the heading and a funder: stage 4 read the
    # heading as the status, and it says nothing of an award. The same words
    # do not make a record of a date or a number either.
    assert _declined({"agency": "Larchmont Trust", "status": status}, code, f"{status} Larchmont Trust")
    assert _declined({"submission_date": "06/2031", "status": status}, code)


def test_a_bucket_name_is_still_the_status_row_of_a_grant_tabled_on_other_grounds():
    fields = {"agency": "Larchmont Trust", "pi_role": "Principal Investigator", "status": "Active"}
    table = _generator()._create_grant_table(fields, "M2A", {"text": "", "extracted_fields": fields})
    assert _cells(table)["Status:"] == "Active"


def test_status_alone_with_no_funder_still_rejected():
    assert _declined({"status": "under review"}, text="under review")


# --- #659: an explicit-None extracted_fields no longer raises -------------------

def test_none_extracted_fields_does_not_raise_through_the_section_filler():
    # Reproduces on dev today as AttributeError: 'NoneType' object has no
    # attribute 'get', via the bare entry.get('extracted_fields', {}) that
    # apply_effort_to_grants, rebucket_grants_by_status,
    # reclassify_past_m2a_grants and _fill_research_support each open with --
    # {} is the *default*, only used when the key is absent; an explicit None
    # value passes straight through.
    gen = _generator()
    for _, header in (
        ("M2A", "Current Research Funding"),
        ("M2B", "Past (Completed) Funding"),
        ("M2C", "Pending Funding"),
    ):
        gen.doc.add_paragraph().add_run(header).bold = True

    entries_by_code = {
        "M2A": [{"text": "Grant with no extracted fields at all",
                  "taxonomy_code": "M2A", "extracted_fields": None}],
        "M2B": [],
        "M2C": [],
    }

    # Must not raise. The entry has no grant_number/title/agency once its
    # extracted_fields resolves to {}, so it is correctly rejected by
    # _create_grant_table and no table is added -- the point of this test is
    # the absence of an exception, not the table count.
    gen._fill_research_support(entries_by_code)


def test_verbose_reclassification_message_exercises_the_title_read(caplog):
    # reclassify_past_m2a_grants' message line --
    # (entry.get('extracted_fields') or {}).get('title') -- is emitted only when the
    # generator is verbose, so the test above (gen.verbose = False) never executes it
    # at all. It is also structurally unreachable with extracted_fields = None: an M2A
    # entry only reaches this reclassification loop once it has a real end_date, and
    # the same function's own `entry.get('extracted_fields') or {}` means end_date can
    # only be non-empty when extracted_fields was already a real dict, not None -- so
    # no input can make the title read see a None value in practice. This test closes the
    # "never executed at all" gap: verbose=True plus a real M2A entry with a past
    # end_date drives the line's ordinary, non-None path.
    gen = _generator()
    gen.verbose = True
    # The reclassification also attaches a comment noting the move (see
    # _add_entry_comments); the minimal _generator() fixture has no
    # `emit_comments` attribute, which _add_word_comment reads unconditionally.
    gen.emit_comments = False
    for header in ("Current Research Funding", "Past (Completed) Funding", "Pending Funding"):
        gen.doc.add_paragraph().add_run(header).bold = True

    entries_by_code = {
        "M2A": [{"text": "Old grant, already ended", "taxonomy_code": "M2A",
                  "extracted_fields": {"title": "Old Project", "end_date": "06/2020"}}],
        "M2B": [],
        "M2C": [],
    }

    with caplog.at_level(logging.DEBUG):
        gen._fill_research_support(entries_by_code)  # must not raise
    assert "Reclassified to M2B: 'Old Project" in caplog.text
