"""Wire tests for the two #575 fixes, driven through the real render paths,
plus the licensure half of #658 (bare substring label matching).

1. `_fill_licensure` formats F1 dates through `format_date_for_section`. A
   month-only issue date ("March 2019") must land in the Licensure table as
   "03/2019" — not the fabricated "03/01/2019" the old fallback produced — and
   a full-precision date must keep its day.

2. `_fill_research_support` rebuckets a grant by its own status string via
   `grant_status_rebucket_target`. An M2A grant whose status reads "In review"
   must render under Pending Funding, not Current Research Funding — the same
   symptom #210 fixed for the literal "Under review". The move's note is read
   off the rendered comment rather than off the caller's entry, because M2
   classifies on its own copies of the records and leaves the input alone.

3. `_classify_licensure_entry`'s `license_type` label check, and
   `_fill_dea_npi`'s template-row label check, used bare `'npi' in label` /
   `'dea' in label` substring tests -- so a label containing "dea" or "npi"
   as a run of characters inside an unrelated word (e.g. "Idea Number")
   misclassified. Bounded the same way #573 already bounded the raw-text
   check for "Dean".

Run with:

    python3 -m pytest src/unified_pipeline/tests/test_stage6_licensure_render.py -p no:cacheprovider

Self-contained: no DB, no LLM calls. Loads the bundled WCM template like
test_stage6_funding_appendix.py does.
"""

import logging
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pytest  # noqa: E402
from docx import Document  # noqa: E402

from unified_pipeline.stage6.sections.licensure import (  # noqa: E402
    KIND_DEA,
    KIND_LICENSE,
    KIND_NPI,
    LicenseRecord,
    _classify_licensure_entry,
    _resolve_licensure,
)
from unified_pipeline.stage_6_word_template import WCMTemplateGenerator  # noqa: E402

_LICENSE_ENTRY = {
    "text": "New York State Medical License 123456, issued March 2019",
    "extracted_fields": {
        "state": "New York",
        "license_number": "123456",
        "issue_date": "March 2019",       # month-only: no day stated
        "expiration_date": "2021-06-30",  # full precision: day must survive
    },
}


def _rendered_license_row(doc):
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text for c in row.cells]
            if len(cells) >= 4 and cells[0] == "New York" and cells[1] == "123456":
                return cells
    return None


def test_licensure_month_only_issue_date_is_not_given_a_day():
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)

    gen._fill_licensure([_LICENSE_ENTRY])

    cells = _rendered_license_row(gen.doc)
    assert cells is not None, "license row was not rendered into any table"
    assert cells[2] == "03/2019", f"issue date fabricated a day: {cells[2]!r}"
    assert cells[3] == "06/30/2021", f"stated day was lost: {cells[3]!r}"


_IN_REVIEW_GRANT = {
    "text": "Metacognitive Reflection Training | Role: PI | Status: In review",
    "taxonomy_code": "M2A",
    "extracted_fields": {
        "title": "Metacognitive Reflection Training Study",
        "agency": "SDRME Foundation",
        "pi_role": "Principal Investigator",
        "status": "In review",
        "start_date": "07/2025",
        "end_date": "06/2030",  # future end date: date inference must not move it
    },
}


def _body_index(doc, element):
    return list(doc.element.body).index(element)


def test_in_review_grant_renders_under_pending_funding():
    gen = WCMTemplateGenerator(verbose=False, emit_comments=True)
    gen.doc = Document(gen.template_path)

    entry = {**_IN_REVIEW_GRANT, "extracted_fields": dict(_IN_REVIEW_GRANT["extracted_fields"])}
    submitted = {**entry, "extracted_fields": dict(entry["extracted_fields"])}
    gen._fill_research_support({"M2A": [entry]})

    notes = [c["text"] for c in gen._comments if c["author"] == "Reclassification"]
    assert notes, "status rebucket left no reclassification comment"
    assert any("Pending (M2C)" in note for note in notes), notes
    assert entry == submitted, "rendering wrote back into the caller's own record"

    grant_table = None
    for table in gen.doc.tables:
        if "Metacognitive Reflection Training Study" in table._element.xml:
            grant_table = table
            break
    assert grant_table is not None, "grant table was not rendered"

    # The template orders the headers Current -> Past -> Pending, so rendering
    # after the Pending Funding paragraph proves the grant left Current.
    pending_idx = gen._find_paragraph_with_text("Pending Funding")
    assert pending_idx is not None
    pending_pos = _body_index(gen.doc, gen.doc.paragraphs[pending_idx]._element)
    table_pos = _body_index(gen.doc, grant_table._tbl)
    assert table_pos > pending_pos, (
        "grant with status 'In review' rendered before the Pending Funding "
        "header — it stayed in Current Research Funding"
    )


# ---------------------------------------------------------------------------
# 3. #658: bounded label matching in licensure classification


def test_license_type_label_embedded_dea_substring_does_not_misclassify():
    """A `license_type` value with "dea" embedded in an unrelated word must
    not route to the DEA slot. Bare `'dea' in label` matched "dea" inside
    "Idea" the same way the pre-#573 raw-text check matched it inside
    "Dean"."""
    kind = _classify_licensure_entry(
        state="New York", license_number="123456",
        license_type="Idea for renewal", original_text="")
    assert kind == KIND_LICENSE


def test_license_type_label_embedded_npi_substring_does_not_misclassify():
    kind = _classify_licensure_entry(
        state="New York", license_number="123456",
        license_type="Alnpine board license", original_text="")
    assert kind == KIND_LICENSE


def test_license_type_label_still_classifies_a_real_npi():
    """Control: a genuine whole-word "NPI" label still routes to the NPI
    slot -- the fix bounds the match, it does not remove it."""
    kind = _classify_licensure_entry(
        state="", license_number="1234567890",
        license_type="NPI", original_text="")
    assert kind == KIND_NPI


def test_license_type_label_still_classifies_a_real_dea():
    kind = _classify_licensure_entry(
        state="", license_number="AB1234567",
        license_type="DEA registration", original_text="")
    assert kind == KIND_DEA


def _dea_npi_table(gen):
    gen.doc.add_paragraph("Identifiers")
    table = gen.doc.add_table(rows=3, cols=2)
    table.rows[0].cells[0].text = "DEA number: (optional)"
    # A row whose label contains "dea" only as a substring of an unrelated
    # word -- the finder above still locates this table via row 0's own
    # "DEA number" text, but this row must not itself be treated as the
    # DEA row.
    table.rows[1].cells[0].text = "Idea Reference Number"
    table.rows[2].cells[0].text = "NPI number: (optional)"
    return table


def test_fill_dea_npi_does_not_write_into_an_embedded_substring_row():
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    table = _dea_npi_table(gen)

    gen._fill_dea_npi("AB1234567", "1234567890")

    assert table.rows[0].cells[1].text == "AB1234567"
    assert table.rows[1].cells[1].text == "", (
        "the 'Idea Reference Number' row was written to -- 'dea' matched as "
        "a bare substring of 'Idea'"
    )
    assert table.rows[2].cells[1].text == "1234567890"


# ---------------------------------------------------------------------------
# Round 4 (#658 round 4 review): T5 (7 items, 1 and 5 are the same
# `_write_license_row` narrow-table point) and T4/T6 (label-source and
# number-shape coverage).


def _one_row_table(gen, cols):
    return gen.doc.add_table(rows=1, cols=cols)


_A_RECORD = LicenseRecord(state="NY", number="123456", issue_date="01/2020",
                          last_registration_date="01/2022")


def test_write_license_row_leaves_a_0_column_table_alone():
    """T5.1/T5.5: the column check must run BEFORE `table.add_row()`, not
    after -- otherwise a 0/1-column table gets an empty row appended even
    though the function returns False and the docstring says the table is
    'left alone'."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    table = _one_row_table(gen, cols=0)

    result = gen._write_license_row(table, _A_RECORD)

    assert result is False
    assert len(table.rows) == 1, "a row was added to a 0-column table"


def test_write_license_row_leaves_a_1_column_table_alone():
    """T5.1/T5.5, the 1-column case."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    table = _one_row_table(gen, cols=1)

    result = gen._write_license_row(table, _A_RECORD)

    assert result is False
    assert len(table.rows) == 1, "a row was added to a 1-column table"


def test_write_license_row_control_2_column_table_gets_the_row():
    """Control: a 2-column table still gets the row, proving the narrowed
    check above did not also block the case that must keep working."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    table = _one_row_table(gen, cols=2)

    result = gen._write_license_row(table, _A_RECORD)

    assert result is True
    assert len(table.rows) == 2
    assert [c.text for c in table.rows[-1].cells] == ["NY", "123456"]


# ---------------------------------------------------------------------------
# T4/T5.2: both label sources -- `license_type` (already covered above) and
# raw `original_text` -- and genuine raw-text DEA/NPI positive controls.


def test_raw_text_dean_of_students_does_not_misclassify():
    """A raw-text "Dean" mention must not misclassify via `original_text`,
    the same way `test_license_type_label_embedded_dea_substring_does_not_misclassify`
    already proves for the `license_type` field -- #573's original fix
    target, restated for the field this round's review flagged as
    untested."""
    kind = _classify_licensure_entry(
        state="NY", license_number="12345", license_type="",
        original_text="Dean of Students license 12345")
    assert kind == KIND_LICENSE


def test_raw_text_alnpine_medical_board_does_not_misclassify():
    kind = _classify_licensure_entry(
        state="", license_number="", license_type="",
        original_text="Alnpine Medical Board")
    assert kind == KIND_LICENSE


def test_raw_text_genuine_dea_still_classifies():
    """Positive control through `_classify_licensure_entry` directly."""
    kind = _classify_licensure_entry(
        state="", license_number="AB1234567", license_type="",
        original_text="DEA AB1234567")
    assert kind == KIND_DEA


def test_raw_text_genuine_npi_still_classifies():
    kind = _classify_licensure_entry(
        state="", license_number="1234567890", license_type="",
        original_text="NPI 1234567890")
    assert kind == KIND_NPI


def test_resolve_licensure_raw_text_dea_is_withheld_npi_reaches_identifiers():
    """Same positive controls, once more through `_resolve_licensure` with
    dict entries -- the label sources feed classification the same way
    whether reached from a unit-level string or a full raw entry dict. The
    NPI (public) still reaches `identifiers.npi`; the DEA (#821: withheld)
    never reaches `identifiers.dea` -- `dea_withheld` records it instead."""
    entries = [
        {"text": "DEA AB1234567",
         "extracted_fields": {"license_number": "AB1234567", "date": "2019"}},
        {"text": "NPI 1234567890",
         "extracted_fields": {"license_number": "1234567890", "date": "2020"}},
    ]
    result = _resolve_licensure(entries)
    assert result.identifiers.dea is None
    assert result.dea_withheld is True
    assert result.identifiers.npi == "1234567890"
    assert result.licenses == ()


# ---------------------------------------------------------------------------
# #1217: the agency's full name is the DEA label too. A row whose first
# column spells out "Drug Enforcement Administration" carries no "DEA" token,
# and the shape tiebreak is off because that column lands in `state`.


def test_agency_full_name_in_the_state_field_classifies_as_dea():
    kind = _classify_licensure_entry(
        state="Drug Enforcement Administration", license_number="AB1234567",
        license_type="", original_text="")
    assert kind == KIND_DEA


def test_agency_full_name_in_raw_text_classifies_as_dea_with_a_state_present():
    """The raw-text path alone, with the state field naming a jurisdiction
    (so neither the state test nor the shape tiebreak can answer)."""
    kind = _classify_licensure_entry(
        state="NY", license_number="AB1234567", license_type="",
        original_text="Drug Enforcement Administration  AB1234567  2011 - Present")
    assert kind == KIND_DEA


def test_agency_name_variants_classify_as_dea():
    for name in ("Drug Enforcement Agency", "U.S. DRUG ENFORCEMENT ADMINISTRATION",
                 "Drug  Enforcement\nAdministration"):
        kind = _classify_licensure_entry(
            state=name, license_number="", license_type="", original_text=name)
        assert kind == KIND_DEA, name


def test_a_line_that_only_mentions_drug_enforcement_is_not_dea():
    """Negative control: the label is the agency's name, not any two of its
    words -- a licence line about drug-enforcement coursework stays a licence."""
    kind = _classify_licensure_entry(
        state="NY", license_number="12345", license_type="",
        original_text="Drug Enforcement Policy course, NY licence 12345")
    assert kind == KIND_LICENSE


# ---------------------------------------------------------------------------
# ND3: a raw-text DEA label makes a DEA record only when it heads the entry,
# the entry names no other jurisdiction, or a DEA-like number is present. A
# state licence whose text merely MENTIONS a DEA registration stays a licence.


def test_a_state_licence_that_mentions_a_dea_registration_is_a_licence():
    kind = _classify_licensure_entry(
        state="NY", license_number="", license_type="",
        original_text="NY Medical Board 2001\tActive NY medical license and DEA license")
    assert kind == KIND_LICENSE


def test_a_state_licence_mentioning_dea_renders_its_row_and_withholds_nothing():
    entries = [{"text": "NY Medical Board 2001\tActive NY license and DEA license",
                "extracted_fields": {"state_country": "NY", "issue_date": "2001"}}]
    result = _resolve_licensure(entries)
    assert [r.state for r in result.licenses] == ["NY"]
    assert result.dea_withheld is False


def test_a_dea_headed_entry_with_a_state_is_still_dea():
    for text in ("DEA registration, NY", "dea registration, NY",
                 "\u2022 2005 - DEA registration, NY",
                 "Drug Enforcement Administration registration (NY)"):
        kind = _classify_licensure_entry(
            state="NY", license_number="", license_type="", original_text=text)
        assert kind == KIND_DEA, text


def test_a_dea_mention_with_a_dea_shaped_number_cell_is_still_dea():
    for number in ("AB1234567", "12345, AB12345O7"):
        kind = _classify_licensure_entry(
            state="NY", license_number=number, license_type="",
            original_text="NY license and DEA registration")
        assert kind == KIND_DEA, number


def test_a_dea_mention_with_a_dea_number_in_the_text_is_still_dea():
    for text in ("NY license 12345; DEA AB1234567",
                 "NY license 12345; DEA # AB-1234567",
                 "NY license 12345; DEA AB 123456O"):
        kind = _classify_licensure_entry(
            state="NY", license_number="12345", license_type="",
            original_text=text)
        assert kind == KIND_DEA, text


def test_a_nine_letter_word_beside_a_dea_mention_is_not_a_dea_number():
    kind = _classify_licensure_entry(
        state="NY", license_number="12345", license_type="",
        original_text="NY license 12345, Certified, and DEA registered")
    assert kind == KIND_LICENSE


def test_a_longer_token_holding_a_dea_shape_is_not_a_dea_number():
    # Both ends of the in-text shape are bounded: a token with letters glued
    # before the two-letter prefix, or with an eighth character after the
    # seven, is a longer identifier (a state licence number), not a DEA one.
    for text in ("NY license MED1234567 and DEA registered",
                 "NY license AB12345678 and DEA registered"):
        kind = _classify_licensure_entry(
            state="NY", license_number="", license_type="",
            original_text=text)
        assert kind == KIND_LICENSE, text


def test_a_dea_mention_naming_no_state_is_still_dea():
    kind = _classify_licensure_entry(
        state="", license_number="", license_type="",
        original_text="Active medical license and DEA license")
    assert kind == KIND_DEA


# ---------------------------------------------------------------------------
# T5.3: the number-shape fallback, uncovered before this round -- only
# reached when the entry carries no label and (for the NPI/DEA branch) no
# stated jurisdiction.


def test_shape_fallback_npi_digit_count():
    kind = _classify_licensure_entry(
        state="", license_number="1234567890", license_type="",
        original_text="")
    assert kind == KIND_NPI


def test_shape_fallback_dea_two_letters_seven_alphanumeric():
    kind = _classify_licensure_entry(
        state="", license_number="AB1234567", license_type="",
        original_text="")
    assert kind == KIND_DEA


def test_shape_fallback_does_not_win_when_a_state_is_present():
    """The important tiebreak guard: an NPI-shaped 10-digit number with a
    stated jurisdiction is a state licence number, not an NPI -- shape
    alone cannot distinguish them, so a stated state disables the
    shape tiebreak entirely (#573)."""
    kind = _classify_licensure_entry(
        state="NY", license_number="1234567890", license_type="",
        original_text="")
    assert kind == KIND_LICENSE


def test_shape_fallback_no_number_is_a_license():
    kind = _classify_licensure_entry(
        state="NY", license_number="", license_type="", original_text="")
    assert kind == KIND_LICENSE


# ---------------------------------------------------------------------------
# T5.4: the fused "NPI1234567890" contract -- a non-obvious regex detail
# that must not silently regress to a stricter `\bNPI\b`.


def test_fused_npi_label_is_recognized():
    """`_NPI_LABEL_RE` intentionally permits digits immediately after the
    acronym because corpus extraction can produce a fused value
    ("NPI10000000040" on corpus CV HU4DXA, per the module docstring). A
    future simplification to `\\bNPI\\b` would silently reintroduce that
    corpus failure -- pinned here so it cannot.

    `license_number` is deliberately NOT NPI/DEA-shaped (6 digits, not
    10-11): the shape fallback only runs when the label tests find nothing,
    so an NPI-shaped number here would make this test pass under
    `\\bNPI\\b` too, via the shape tiebreak, and never actually exercise the
    label regex this test exists to pin."""
    kind = _classify_licensure_entry(
        state="", license_number="123456", license_type="",
        original_text="NPI1234567890")
    assert kind == KIND_NPI


# ---------------------------------------------------------------------------
# T5.6: the single-valued identifier/duplicate policy, through
# `_resolve_licensure` (and caplog for the warning).


def test_resolve_licensure_second_different_npi_is_ignored_with_a_warning(caplog):
    entries = [
        {"text": "NPI 1111111111",
         "extracted_fields": {"license_type": "NPI", "license_number": "1111111111",
                               "date": "2020"}},
        {"text": "NPI 2222222222",
         "extracted_fields": {"license_type": "NPI", "license_number": "2222222222",
                               "date": "2018"}},
    ]
    with caplog.at_level(logging.WARNING):
        result = _resolve_licensure(entries)

    assert result.identifiers.npi == "1111111111", (
        "the later (more recent, sorted first) candidate should win, not "
        "be silently overwritten by the second"
    )
    assert any("second NPI candidate" in r.message for r in caplog.records)


def test_resolve_licensure_second_same_npi_is_silent(caplog):
    """Control: a second candidate carrying the SAME number is not a
    conflict and must not warn."""
    entries = [
        {"text": "NPI 1234567890",
         "extracted_fields": {"license_type": "NPI", "license_number": "1234567890",
                               "date": "2020"}},
        {"text": "NPI 1234567890",
         "extracted_fields": {"license_type": "NPI", "license_number": "1234567890",
                               "date": "2018"}},
    ]
    with caplog.at_level(logging.WARNING):
        result = _resolve_licensure(entries)

    assert result.identifiers.npi == "1234567890"
    assert not any("second NPI candidate" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# T5.7: DEA/NPI entries are consumed -- they reach `identifiers`, never
# `licenses`.


def test_resolve_licensure_dea_npi_and_state_license_are_routed_correctly():
    entries = [
        {"text": "DEA AB1234567",
         "extracted_fields": {"license_type": "DEA", "license_number": "AB1234567",
                               "date": "2019"}},
        {"text": "NPI 1234567890",
         "extracted_fields": {"license_type": "NPI", "license_number": "1234567890",
                               "date": "2020"}},
        {"text": "New York State Medical License",
         "extracted_fields": {"state": "New York", "license_number": "987654",
                               "date": "2021"}},
    ]
    result = _resolve_licensure(entries)

    assert len(result.licenses) == 1
    assert result.licenses[0].state == "New York"
    assert result.licenses[0].number == "987654"
    assert result.identifiers.dea is None
    assert result.dea_withheld is True
    assert result.identifiers.npi == "1234567890"


# ---------------------------------------------------------------------------
# 4. #862: zero entries still clears the placeholder row


def _licensure_table(doc):
    for table in doc.tables:
        if table.rows and table.rows[0].cells[0].text.strip() == "State":
            return table
    return None


def test_no_entries_clears_the_placeholder_row():
    """#862: `_fill_licensure([])` now clears the WCM template's own blank
    placeholder data row instead of returning before `_clear_table_data`
    runs, so a CV with zero F1 entries no longer ships it. The DEA/NPI
    table (a separate template table `_fill_dea_npi` writes) is untouched
    on this path, same as before."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)

    before = _licensure_table(gen.doc)
    assert before is not None
    assert len(before.rows) == 2, "template no longer ships a placeholder row"

    gen._fill_licensure([])

    after = _licensure_table(gen.doc)
    assert len(after.rows) == 1
    assert gen.stats['tables_populated'] == 0


def test_no_entries_with_a_foreign_table_is_left_alone():
    """Positive shape guard (#862): on the zero-entry path, a table located
    after the Licensure heading whose header row is NOT the licensure
    table's own is left untouched -- a template variant could put an
    unrelated table right after the same heading, and there is no
    data-driven signal to catch that when there are no entries."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    gen.doc.add_paragraph("F1. LICENSURE")
    table = gen.doc.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Organization"
    table.rows[0].cells[1].text = "Date (yyyy-yyyy)"
    table.rows[1].cells[0].text = "foreign stale row"

    gen._fill_licensure([])

    rows = [[c.text for c in r.cells] for r in table.rows[1:]]
    assert rows == [["foreign stale row", ""]]
    assert gen.stats['tables_populated'] == 0


# --- EBYSBC E14: the licence type and status have no column of their own ------

def _one_license(**fields):
    base = {"state_country": "Wrenshire", "license_number": "77001",
            "expiration_date": "2015-06-30"}
    base.update(fields)
    return [{"text": "Wrenshire licence 77001", "extracted_fields": base}]


def test_status_follows_the_last_registration_date():
    """SEKQUI-07: a relinquished licence read as one that simply lapsed."""
    (record,) = _resolve_licensure(_one_license(status="voluntarily surrendered")).licenses
    assert record.last_registration_date == "06/30/2015 (voluntarily surrendered)"
    assert record.state == "Wrenshire"


def test_status_alone_when_there_is_no_date():
    (record,) = _resolve_licensure(_one_license(status="Inactive", expiration_date="")).licenses
    assert record.last_registration_date == "Inactive"


def test_license_type_follows_the_state():
    """MYNQRA 56: a row with a country and a year said nothing about what
    the licence was."""
    (record,) = _resolve_licensure(_one_license(license_type="Pilot certificate")).licenses
    assert record.state == "Wrenshire (Pilot certificate)"
    assert record.number == "77001"


def test_a_type_the_row_already_states_is_not_repeated():
    (record,) = _resolve_licensure(
        _one_license(state_country="Wrenshire Medical License", license_type="medical license")).licenses
    assert record.state == "Wrenshire Medical License"


def test_a_blank_or_non_scalar_status_or_type_adds_nothing():
    for blank in ("", "   ", None, [], {}, ["Active"], True):
        (record,) = _resolve_licensure(_one_license(status=blank, license_type=blank)).licenses
        assert (record.state, record.last_registration_date) == ("Wrenshire", "06/30/2015"), blank


def test_status_and_type_reach_the_document(tmp_path):
    import json

    entry = {"taxonomy_code": "F1", "element_idx_start": 0, "text": "Wrenshire licence 77001",
             "extracted_fields": {"state_country": "Wrenshire", "license_number": "77001",
                                  "expiration_date": "2015-06-30", "status": "Lapsed by request",
                                  "license_type": "Pilot certificate"}}
    source, target = tmp_path / "in.json", tmp_path / "out.docx"
    source.write_text(json.dumps({"document_uid": "TESTAA", "entries": [entry]}))
    WCMTemplateGenerator(verbose=False).generate(str(source), str(target), research_summary_path=None)
    rows = [[c.text for c in row.cells] for table in Document(str(target)).tables
            for row in table.rows if row.cells and "77001" in row.cells[min(1, len(row.cells) - 1)].text]
    assert rows and rows[0][0] == "Wrenshire (Pilot certificate)"
    assert rows[0][-1] == "06/30/2015 (Lapsed by request)"


# --- #1576: the raw-text fallback carries the whole text, never a slice ------

# Over 100 characters, with a tail that the old `[:100]` cut dropped mid-word.
_LONG_UNSTRUCTURED = ("Wrenshire Board certificate in tidal-turbine maintenance for low, "
                      "medium and high flow sites, later extended to the graded-zone survey protocol")


def test_unstructured_entry_tail_reaches_the_document(tmp_path):
    """HXBPCT 145-155: an F1 entry with no state and no number printed its
    raw text in the State cell cut silently at 100 characters mid-word."""
    import json

    assert len(_LONG_UNSTRUCTURED) > 100
    entry = {"taxonomy_code": "F1", "element_idx_start": 0, "text": _LONG_UNSTRUCTURED,
             "extracted_fields": {"state_country": None, "license_number": None}}
    source, target = tmp_path / "in.json", tmp_path / "out.docx"
    source.write_text(json.dumps({"document_uid": "TESTAA", "entries": [entry]}))
    WCMTemplateGenerator(verbose=False).generate(str(source), str(target), research_summary_path=None)
    (table,) = [t for t in Document(str(target)).tables
                if any("Wrenshire Board" in c.text for r in t.rows for c in r.cells)]
    # Read every w:t, including text inside tracked insertions (w:ins).
    cells = ["".join(node.text or "" for node in cell._tc.iter()
                     if node.tag.endswith("}t"))
             for row in table.rows for cell in row.cells]
    assert _LONG_UNSTRUCTURED in cells


# --- #1698: no expiry or open end printed as a bare last-registration date ---

def _one_licence_record(text="Wrenshire licence 77001", **fields):
    (entry,) = _one_license(**fields)
    entry["text"] = text
    (record,) = _resolve_licensure([entry]).licenses
    return record


@pytest.mark.parametrize("open_end", ["present", "Present", " current ", "Active", "active", "ongoing"])
def test_an_open_end_leaves_the_date_empty_and_says_active(open_end):
    """HBALTD 21/22, HVSKET 33: "2005-present" printed "Present" in a date cell."""
    record = _one_licence_record(text="2005-present Wrenshire licence 77001",
                                 expiration_date=open_end)
    assert record.last_registration_date == "Active"


def test_an_open_end_with_a_stated_status_keeps_that_status():
    record = _one_licence_record(expiration_date="present", status="Restricted")
    assert record.last_registration_date == "Restricted"


@pytest.mark.parametrize("word", ["inactive", "Expired", "lapsed", "retired", "relinquished",
                                  "surrendered", "revoked", "suspended"])
def test_an_open_end_the_source_calls_not_active_is_left_empty(word):
    """CKDDEG 56: "(inactive status 1993-present)" -- held, but not active."""
    record = _one_licence_record(text=f"1981-present Wrenshire licence 77001 ({word} status)",
                                 expiration_date="present")
    assert record.last_registration_date == ""


@pytest.mark.parametrize("board", ["Unretired Board", "Retiredale Board"])
def test_an_inactive_word_inside_another_word_does_not_block_active(board):
    record = _one_licence_record(text=f"1981-present Wrenshire licence 77001, {board}",
                                 expiration_date="present")
    assert record.last_registration_date == "Active"


@pytest.mark.parametrize("text", [
    "Wrenshire  Lic # 77001  Exp. 05-2011",
    "Wrenshire licence 77001, expires 05/2011",
    "Wrenshire licence 77001, Expiration: 05/2011",
    "Wrenshire licence 77001, Expiration Date : 05/2011",
    "Wrenshire licence 77001, expiration date 05/2011",
    "Wrenshire licence 77001, expiry 05/2011",
    "Wrenshire licence 77001, valid through 05/2011",
    "Wrenshire licence 77001, valid until 05/2011",
])
def test_a_labelled_expiry_renders_as_expires(text):
    """MFJRKW 29: "Exp. 05-2011" read as the date of last registration."""
    record = _one_licence_record(text=text, expiration_date="2011-05")
    assert record.last_registration_date == "Expires 05/2011"


@pytest.mark.parametrize("text", [
    "2013-2017 Wrenshire licence 77001",            # a held span: the end year stays
    "Wrenshire Expiration Board licence 77001, 2017",  # the label names no date
    "Wrenshire licence 77001, experience since 2017",  # "exp" inside a word
    "Wrenshire licence 77001, valid 2017",             # "valid" alone is no label
    "Wrenshire licence 77001, invalid through 2017",   # the label inside a word
])
def test_an_unlabelled_end_date_renders_as_before(text):
    record = _one_licence_record(text=text, expiration_date="2017")
    assert record.last_registration_date == "2017"


def test_a_labelled_expiry_keeps_its_status():
    record = _one_licence_record(text="Wrenshire licence 77001 Exp. 05-2011",
                                 expiration_date="2011-05", status="Lapsed")
    assert record.last_registration_date == "Expires 05/2011 (Lapsed)"


def test_an_open_end_reaches_the_document_without_present(tmp_path):
    import json

    entry = {"taxonomy_code": "F1", "element_idx_start": 0,
             "text": "2005-present Wrenshire licence 77001",
             "extracted_fields": {"state_country": "Wrenshire", "license_number": "77001",
                                  "issue_date": "2005", "expiration_date": "present"}}
    source, target = tmp_path / "in.json", tmp_path / "out.docx"
    source.write_text(json.dumps({"document_uid": "TESTAA", "entries": [entry]}))
    WCMTemplateGenerator(verbose=False).generate(str(source), str(target), research_summary_path=None)
    rows = [[c.text for c in row.cells] for table in Document(str(target)).tables
            for row in table.rows if row.cells and "77001" in row.cells[min(1, len(row.cells) - 1)].text]
    assert rows and rows[0][-1] == "Active"
    assert rows[0][2] == "2005"


def test_an_expiry_label_with_no_expiration_date_adds_nothing():
    record = _one_licence_record(text="Wrenshire licence 77001 Exp. 05-2011", expiration_date="")
    assert record.last_registration_date == ""


def test_a_range_shaped_expiration_still_renders_as_the_range():
    """#1233: stage 4 sometimes returns a {start_date, end_date} mapping."""
    record = _one_licence_record(expiration_date={"start_date": "2013", "end_date": "2017"})
    assert record.last_registration_date == "2013-2017"


# --- #1698: an expiry labelled only by the table's column header ---

def _table_entry(idx, text, **fields):
    base = {"state_country": None, "license_number": None,
            "issue_date": None, "expiration_date": None}
    base.update(fields)
    return {"taxonomy_code": "F1", "element_idx_start": idx, "element_idx_end": idx,
            "element_type": "table_row", "text": text, "extracted_fields": base}


def _header_table(header="Region   Licence #  Exp date", gap=0):
    """A column-header row, then two data rows carrying only state, number, date."""
    return [
        _table_entry(40, header),
        _table_entry(41 + gap, "Wrenshire   77001  3/31/19",
                     state_country="Wrenshire", license_number="77001",
                     expiration_date="2019-03-31"),
        _table_entry(42 + gap, "Ostmark   Q5502  8/31/18",
                     state_country="Ostmark", license_number="Q5502",
                     expiration_date="2018-08-31"),
    ]


def _dates_by_number(entries):
    return {r.number: r.last_registration_date
            for r in _resolve_licensure(entries).licenses if r.number}


@pytest.mark.parametrize("header", [
    "Region   Licence #  Exp date",
    "Region  License Number  Expiration",
    "State  No.  Expires",
    "Jurisdiction  Licence #  Valid through",
    "Region  #  Expiry",
    "Region  Number  Valid until",
    "Region  Licence  Exp date",
    "Region  License  Exp date",
])
def test_rows_under_an_expiry_column_header_render_as_expires(header):
    """WBZIDP 913-918: the "Exp date" label is its own header entry."""
    assert _dates_by_number(_header_table(header)) == {
        "77001": "Expires 03/31/2019", "Q5502": "Expires 08/31/2018"}


@pytest.mark.parametrize("header", [
    "Region   Licence #  Issued",           # no expiry column
    "Region   Exp date",                    # no number column
    "Region  Licence #  Exp date 2019",     # a digit: a data row, not a header
    "Region  Licence #  Exp date (1)",
    "Region  Licence #  Experience",        # "Exp" inside a word
    "Region  Licence #  Inexpires",         # "exp" inside a word
    "Region  Notes  Exp date",              # "No" inside a word
    "Region  Volcano  Exp date",
    "Region  Licensee  Exp date",           # "License" inside a word
    "Region  Sublicense  Exp date",
    "Region  Numbered  Exp date",           # "Number" inside a word
    "Region  Prenumber  Exp date",
])
def test_a_header_that_names_no_expiry_column_changes_nothing(header):
    assert _dates_by_number(_header_table(header)) == {
        "77001": "03/31/2019", "Q5502": "08/31/2018"}


def test_an_element_gap_after_the_header_ends_the_table():
    assert _dates_by_number(_header_table(gap=1)) == {
        "77001": "03/31/2019", "Q5502": "08/31/2018"}


def test_a_non_licence_entry_ends_the_header_table():
    """A prose entry between the header and a later licence ends the run."""
    entries = _header_table()
    entries.insert(2, _table_entry(42, "Board renewal pending"))
    entries[3] = dict(entries[3], element_idx_start=43, element_idx_end=43)
    assert _dates_by_number(entries) == {
        "77001": "Expires 03/31/2019", "Q5502": "08/31/2018"}


def test_a_non_licence_entry_on_a_row_s_element_ends_the_header_table():
    """A prose entry sharing the first row's element still comes between it
    and the next row."""
    entries = _header_table()
    entries.insert(2, _table_entry(41, "Board renewal pending"))
    assert _dates_by_number(entries) == {
        "77001": "Expires 03/31/2019", "Q5502": "08/31/2018"}


def test_an_entry_with_no_element_index_is_not_under_a_header():
    entries = _header_table()
    for entry in entries[1:]:
        del entry["element_idx_start"], entry["element_idx_end"]
    assert _dates_by_number(entries) == {
        "77001": "03/31/2019", "Q5502": "08/31/2018"}


def test_a_header_with_no_element_index_labels_nothing():
    entries = _header_table()
    del entries[0]["element_idx_start"], entries[0]["element_idx_end"]
    for idx, entry in enumerate(entries[1:], start=1):
        entry["element_idx_start"] = entry["element_idx_end"] = idx
    assert _dates_by_number(entries) == {
        "77001": "03/31/2019", "Q5502": "08/31/2018"}


@pytest.mark.parametrize("fields", [
    {"state_country": "Wrenshire"},
    {"license_number": "pending"},
    {"issue_date": "pending"},
    {"expiration_date": "pending"},
])
def test_a_licence_row_is_never_taken_for_a_column_header(fields):
    """A row with any extracted field and no digit still names an expiry
    column word and a number column word."""
    entries = _header_table()
    entries[0] = _table_entry(40, "Wrenshire licence no. expiration pending", **fields)
    dates = _dates_by_number(entries)
    assert (dates["77001"], dates["Q5502"]) == ("03/31/2019", "08/31/2018")


def test_a_header_labelled_open_end_still_says_active():
    entries = _header_table()
    entries[1]["extracted_fields"]["expiration_date"] = "present"
    assert _dates_by_number(entries)["77001"] == "Active"


def test_a_header_labelled_expiry_reaches_the_document(tmp_path):
    import json

    source, target = tmp_path / "in.json", tmp_path / "out.docx"
    source.write_text(json.dumps({"document_uid": "TESTAB", "entries": _header_table()}))
    WCMTemplateGenerator(verbose=False).generate(str(source), str(target), research_summary_path=None)
    cells = {row.cells[1].text: row.cells[-1].text
             for table in Document(str(target)).tables for row in table.rows
             if len(row.cells) == 4}
    assert cells["77001"] == "Expires 03/31/2019"
    assert cells["Q5502"] == "Expires 08/31/2018"


def test_rows_given_out_of_element_order_are_still_under_the_header():
    assert _dates_by_number(_header_table()[::-1]) == {
        "77001": "Expires 03/31/2019", "Q5502": "Expires 08/31/2018"}


def test_a_run_follows_the_end_of_a_multi_element_header_and_row():
    header, first, second = _header_table()
    header["element_idx_end"] = 41
    first["element_idx_start"], first["element_idx_end"] = 42, 43
    second["element_idx_start"] = second["element_idx_end"] = 44
    assert _dates_by_number([header, first, second]) == {
        "77001": "Expires 03/31/2019", "Q5502": "Expires 08/31/2018"}


def test_a_row_starting_inside_the_header_is_not_under_it():
    entries = _header_table()
    entries[1]["element_idx_start"] = entries[1]["element_idx_end"] = 40
    assert _dates_by_number(entries[:2]) == {"77001": "03/31/2019"}


@pytest.mark.parametrize("index", [
    {"element_idx_start": "41.0", "element_idx_end": 41},   # a split-cell index
    {"element_idx_start": 41, "element_idx_end": None},       # None: no key
    {"element_idx_start": 41, "element_idx_end": "41.1"},     # a split-cell end
])
def test_a_row_without_two_integer_indices_breaks_the_run(index):
    """The row is outside the run, and the row after it is no longer adjacent."""
    entries = _header_table()
    entries[1] = {k: v for k, v in dict(entries[1], **index).items() if v is not None}
    assert _dates_by_number(entries) == {
        "77001": "03/31/2019", "Q5502": "08/31/2018"}


@pytest.mark.parametrize("fields", [
    {"state_country": "Wrenshire"},
    {"license_number": "77001"},
])
def test_a_row_with_only_a_state_or_only_a_number_is_under_the_header(fields):
    entries = _header_table()
    entries[1]["extracted_fields"] = dict(
        {"state_country": None, "license_number": None, "issue_date": None},
        expiration_date="2019-03-31", **fields)
    dates = [r.last_registration_date
             for r in _resolve_licensure(entries[:2]).licenses
             if r.last_registration_date]   # the header renders with no date
    assert dates == ["Expires 03/31/2019"]



# --- #1577 shape 3: a credential listed as a licence or a board certification ---
# Invented values. The shapes are ZDOAZO 62 (a permit with a state), VTRKUF 28 (an
# ECFMG line with no state), ECXGAT 48 (a technologist certificate with a number)
# and PPMTJH 28 (an early exam step coded F2).

from unified_pipeline.stage6.fan_out import (  # noqa: E402
    BUILT_TEXT_KEY,
    LAST_STAGE4_RECORD,
    OWN_TEXT_KEY,
)
from unified_pipeline.stage6.sections.licensure import (  # noqa: E402
    CONTROLLED_SUBSTANCE_QUALIFIER,
    CREDENTIAL_REROUTE_CHECK,
    credential_listed_as_licence,
    credential_reroute_warnings,
    record_line,
)


def _f1(text, **fields):
    return {"taxonomy_code": "F1", "element_idx_start": 62, "text": text,
            "extracted_fields": {"state_country": None, "license_number": None,
                                 "issue_date": None, "expiration_date": None, **fields}}


def _home_of(entry, code="F1"):
    reroute = credential_listed_as_licence(entry, code)
    return (reroute.home.code, reroute.home.kind) if reroute else None


@pytest.mark.parametrize("entry,home", [
    (_f1("2031- Example State Fluoroscopy Operator and Supervisor (XX000000)", state_country="Example State",
         license_number="XX000000", issue_date="2031", expiration_date="present"), ("B2", "radiation_permit")),
    (_f1("2031 Certified by Educational Commission for Foreign Medical Graduates (ECFMG)", issue_date="2031"),
     ("B2", "ecfmg")),
    (_f1("1980   M(ASCP), Technologist in Example Science, certificate #X000000", license_number="X000000",
         issue_date="1980"), ("F2", "tech_registry")),
])
def test_a_credential_read_as_a_licence_is_regrouped_1577(entry, home):
    assert _home_of(entry) == home


@pytest.mark.parametrize("entry", [
    _f1("Example State Medical License 12345, 2031", state_country="Example State", license_number="12345"),
    # a licence word with no state stays a licence (#1346's raw-line class is out of slice)
    _f1("Licensure and Certification"),
    # an NPI and a DEA record are Licensure's own slots
    _f1("NPI 0000000000", license_number="0000000000"),
    _f1("DEA registration XX0000000", license_number="XX0000000"),
    # an NPI or DEA number by its shape alone, the line naming neither
    _f1("0000000000", license_number="0000000000"),
    _f1("XX0000000", license_number="XX0000000"),
    # a line with no licence word but a state is a licence row
    _f1("Example State 12345, 2031", state_country="Example State", license_number="12345"),
    # a line that names no credential, with no state and no number (the owner's decision of
    # 2026-11-03), or with a number: a licence whose state stage 4 missed (#1577 review B2)
    _f1("2031 - Present    Certified Example Coach by the Example Registry", issue_date="2031"),
    _f1("Example State Physician's and Surgeon's Certificate A12345, 2031", license_number="A12345",
        issue_date="2031"),
    _f1("Certificate of Registration #123456, 2031", license_number="123456", issue_date="2031"),
    _f1("MD 123456 (2031-present)", license_number="123456", issue_date="2031"),
    _f1("Nurse Practitioner, State of Example, #F12345", license_number="F12345"),
    # a training licence named a permit or a registration (#1577 review B5)
    _f1("Limited Training Permit, Example State, 2029-2031", state_country="Example State",
        license_number="LT000", issue_date="2029"),
    _f1("Physician-in-Training Permit, 2029-2031", issue_date="2029"),
    _f1("Postgraduate Training Registration, Example State, 2031", issue_date="2031"),
    # a licence fused with an exam or the ECFMG certificate (#1577 review B1)
    _f1("USMLE Steps 1-3, 2029; Example State Medical License #123456, 2031", state_country="Example State",
        license_number="123456", issue_date="2031"),
    _f1("ECFMG Certificate #0-000-000-0, 2029; Example State Medical License #123456, 2031",
        state_country="Example State", license_number="123456", issue_date="2031"),
    # a failed extraction says nothing about the record
    {**_f1("Example State 12345, 2031"), "extraction_success": False},
    _f1(""),
])
def test_a_licence_and_what_licensure_cannot_read_stay_1577(entry):
    assert _home_of(entry) is None


def test_a_failed_extraction_still_moves_a_named_credential_1577():
    entry = {**_f1("2031 Certified by Educational Commission for Foreign Medical Graduates (ECFMG)"),
             "extraction_success": False}
    assert _home_of(entry) == ("B2", "ecfmg")


@pytest.mark.parametrize("text,home", [
    ("American Board of Example Surgery Part I written exam, passed 2031", ("B2", "board_exam_early")),
    ("Example State DEA registration, 2031", ("F1", "controlled_substance")),
    ("American Board of Example Medicine, 2031", None),
])
def test_a_board_record_whose_line_names_another_credential_is_regrouped_1577(text, home):
    entry = {"taxonomy_code": "F2", "element_idx_start": 28, "text": text,
             "extracted_fields": {"certifying_board": None, "year_certified": "2031"}}
    assert _home_of(entry, "F2") == home


def test_other_codes_are_never_regrouped_1577():
    assert _home_of(_f1("2031 Certified by ECFMG"), "B2") is None
    assert _home_of(_f1("2031 Certified by ECFMG"), "I") is None


def test_a_licence_row_with_no_state_number_or_credential_name_renders_its_line_1577():
    # The owner's decision of 2026-11-03 removed the guard rule that moved such a row to B2:
    # it stays in Licensure as on dev, its whole line in the State cell.
    text = "2031 - Present    Certified Example Coach by the Example Registry"
    entry = _f1(text, issue_date="2031", expiration_date="present")
    assert _home_of(entry) is None
    assert _resolve_licensure([entry]).licenses == (LicenseRecord(state=text),)


def _last_record(text, own_text, **fields):
    return {**_f1(text, **fields), LAST_STAGE4_RECORD: {"key": "stage4_records", "index": 1, "count": 2,
                                                         OWN_TEXT_KEY: own_text}}


_FUSED = "ECFMG Certificate #0-000-000-0, 2029; Example State Medical License #123456, 2031"


@pytest.mark.parametrize("entry,line", [
    # the last of stage 4's records: its own dated clause of its (the parent's) line
    (_last_record(_FUSED, None, issue_date="2031"), "Example State Medical License #123456, 2031"),
    # no clause of its own: its own line, else the parent's whole line
    (_last_record("Example Provider: BLS, ACLS", "Example Provider | ACLS"), "Example Provider | ACLS"),
    (_last_record("Example Provider: BLS, ACLS", None), "Example Provider: BLS, ACLS"),
])
def test_the_last_record_reads_its_own_line_not_the_parents_1577(entry, line):
    assert record_line(entry) == line


@pytest.mark.parametrize("entry", [
    # not a last record: its text, whatever its fields say
    _f1("2031 | 2033", issue_date="2031", expiration_date="2033"),
    # a record whose text stage 6 built from its fields reads that text, no clause of its
    # parent's line (the owner's decision of 2026-11-03)
    {**_f1("2031 | 2033", issue_date="2031", expiration_date="2033"), BUILT_TEXT_KEY: True},
    # a last record with no clause of its fields' years, with no years, or with two such clauses
    _last_record(_FUSED, None, issue_date="2040"),
    _last_record(_FUSED, None),
    _last_record("2031-2033 Example Method certificate 2031-2033 Example Other certificate", None,
                 issue_date="2031", expiration_date="2033"),
])
def test_a_record_line_is_its_text_unless_one_clause_is_its_own_1577(entry):
    assert record_line(entry) == entry["text"]


def test_a_last_record_licence_of_a_fused_ecfmg_paragraph_stays_a_licence_1577():
    entry = _last_record(_FUSED, None, state_country="Example State", license_number="123456", issue_date="2031")
    assert _home_of(entry) is None


def test_a_last_records_field_years_ignore_non_scalar_values_1577():
    entry = _last_record(_FUSED, None, issue_date="2031", notes=["2029"], extra={"year": "2029"})
    assert record_line(entry) == "Example State Medical License #123456, 2031"


def test_the_reroute_warning_names_indexes_and_moves_only_1577():
    assert credential_reroute_warnings([]) == []
    [record] = credential_reroute_warnings([(62, "F1", "B2"), (48, "F1", "F2")])
    assert record["check"] == CREDENTIAL_REROUTE_CHECK and record["severity"] == "INFO"
    assert (record["code"], record["section"]) == ("F1", "licensure")
    assert record["evidence"] == ["element_idx_start 62 (F1->B2)", "element_idx_start 48 (F1->F2)"]
    assert "2 entries" in record["message"]
    assert "1 entry" in credential_reroute_warnings([(62, "F1", "B2")])[0]["message"]


def test_the_reroute_warning_names_the_section_each_record_left_1577():
    records = credential_reroute_warnings([(28, "F2", "B2"), (62, "F1", "B2"), (29, "F2", "F1")])
    assert [(r["code"], r["section"], r["evidence"]) for r in records] == [
        ("F1", "licensure", ["element_idx_start 62 (F1->B2)"]),
        ("F2", "board_certification", ["element_idx_start 28 (F2->B2)", "element_idx_start 29 (F2->F1)"])]


# b4: a state controlled-substance registration names itself in the State cell.

def _licence_row(text, **fields):
    [record] = _resolve_licensure([{"text": text, "extracted_fields": fields}]).licenses
    return record


def test_a_controlled_substance_registration_names_itself_after_its_state_1577():
    record = _licence_row("Example State Controlled Substance Registration #00000000B 2031- current",
                          state_country="Example State", license_number="00000000B", issue_date="2031")
    assert record.state == "Example State (Controlled Substance Registration)"
    assert CONTROLLED_SUBSTANCE_QUALIFIER in record.state


@pytest.mark.parametrize("text,state,expected", [
    # the line also names a licence to practise: the medical licence's own row
    ("Example State Medical/Controlled Substance License #00000 2031", "Example State", "Example State"),
    # the State cell already says it
    ("Example (Controlled Substance) | 00000 | 2031", "Example (Controlled Substance)",
     "Example (Controlled Substance)"),
    # an ordinary licence
    ("Example State Medical License #00000 2031", "Example State", "Example State"),
    # a licence fused with the registration is the licence's row (#1577 review M3)
    ("Example State License #00000 and Controlled Substance Registration XX00000", "Example State",
     "Example State"),
])
def test_other_rows_get_no_controlled_substance_qualifier_1577(text, state, expected):
    assert _licence_row(text, state_country=state, license_number="00000").state == expected


@pytest.mark.parametrize("text,fields,state", [
    # #1577 fix round: a numbered licence row stage 4 gave no state says what it licenses
    ("Example National Register of Health Service\tProviders in Example Psychology  #00000 2031-2033",
     {"license_number": "00000", "issue_date": "2031", "expiration_date": "2033"},
     "Example National Register of Health Service Providers in Example Psychology"),
    ("2031 - present | Example Dental Association\nDentistry, 00000",
     {"license_number": "00000", "issue_date": "2031", "expiration_date": "present"},
     "Example Dental Association Dentistry"),
    ("Example State Board of Social Work Examiners Registered Supervisor, 2031 to current, #00000",
     {"license_number": "#00000", "issue_date": "2031", "expiration_date": "current"},
     "Example State Board of Social Work Examiners Registered Supervisor"),
    ("Example State Physician's and Surgeon's Certificate A00000, 2031",
     {"license_number": "A00000", "issue_date": "2031"}, "Example State Physician's and Surgeon's"),
    # a line holding only a label and the number names nothing
    ("Certificate #00000", {"license_number": "00000"}, ""),
    # nothing but the number, a short label and dates: the row stays as it was
    ("MD 00000 (2031-present)", {"license_number": "00000", "issue_date": "2031"}, ""),
    ("#00000, 2031", {"license_number": "00000", "issue_date": "2031"}, ""),
    # the number is not on the line: the name cannot be told from it
    ("Example Register of Example Providers", {"license_number": "99999", "issue_date": "2031"}, ""),
    # a state stage 4 extracted is the cell, as before
    ("Example Register #00000, 2031", {"state_country": "Example State", "license_number": "00000"},
     "Example State"),
])
def test_a_numbered_licence_with_no_state_is_named_by_its_line_1577(text, fields, state):
    assert _licence_row(text, **fields).state == state


def test_a_stage4_licence_type_outranks_the_controlled_substance_qualifier_1577():
    record = _licence_row("Example State Controlled Substance Registration 2031", state_country="Example State",
                          license_number="00000", license_type="Pharmacy")
    assert record.state == "Example State (Pharmacy)"


# --- #1577 D5: a row the credential pin moved into Licensure, with no state and no number ---
# Invented values. The shape is XUTTKJ 133, a prescribing waiver pinned F2 -> F1: its
# whole line printed in the State cell and its year in no date cell.

from unified_pipeline.core.credential_lines import CREDENTIAL_PIN_WHY  # noqa: E402


def _pinned_f1(text, pre_pin_code="F2", **fields):
    return {**_f1(text, **fields), "pre_pin_code": pre_pin_code,
            "classification_reasoning": f"{CREDENTIAL_PIN_WHY['F1']} (category F1)"}


def test_a_pinned_licence_row_with_no_state_or_number_is_named_by_its_line_1577():
    [record] = _resolve_licensure([_pinned_f1("Example Prescribing Certification (active)\t2031",
                                              issue_date="2031")]).licenses
    assert record == LicenseRecord(state="Example Prescribing Certification (active)", issue_date="2031")


def test_a_pinned_split_record_is_named_by_its_own_line_not_the_parents_1577():
    entry = {**_pinned_f1("Example Prescribing Certification 2031; Example Other Permit 2033",
                          issue_date="2031"),
             LAST_STAGE4_RECORD: {"key": "stage4_records", "index": 1, "count": 2,
                                  OWN_TEXT_KEY: "Example Prescribing Certification 2031"}}
    [record] = _resolve_licensure([entry]).licenses
    assert (record.state, record.issue_date) == ("Example Prescribing Certification", "2031")


@pytest.mark.parametrize("entry", [
    # not moved by the pin: the raw line, as on dev (rule b2 stays removed)
    _f1("Example Prescribing Certification (active)\t2031", issue_date="2031"),
    # another step's recode that kept a pin code: not the pin's own reasoning
    {**_f1("Example Prescribing Certification (active)\t2031", issue_date="2031"), "pre_pin_code": "F2",
     "classification_reasoning": "Recoded by another step"},
    # a pinned line with no word of a name left once its dates are gone
    _pinned_f1("2031", issue_date="2031"),
])
def test_other_rows_with_no_state_or_number_keep_their_raw_line_1577(entry):
    assert _resolve_licensure([entry]).licenses == (LicenseRecord(state=entry["text"]),)


def test_a_pinned_row_keeps_a_state_or_number_stage4_extracted_1577():
    [record] = _resolve_licensure([_pinned_f1("Example State Prescribing Registration #00000 2031",
                                              state_country="Example State", license_number="00000",
                                              issue_date="2031")]).licenses
    assert (record.state, record.number, record.issue_date) == ("Example State", "00000", "2031")


def test_534_each_licence_row_is_its_entrys_row_receipt():
    """#534: Licensure wrote its rows without telling the row-receipt ledger,
    so every licence read 'written 0' and lost although its row rendered
    (MIX11: LPPQAJ, MJQYFH, MOCDRL, LQNORX). Each row now records its
    entry; a DEA record (withheld with notice) and the NPI (shown in the
    identifier table) write no licence row on purpose and are set aside."""
    licences = [
        {"taxonomy_code": "F1", "element_idx_start": 10,
         "text": "2031-2033 Quillfeather Department of Example Licensing",
         "extracted_fields": {"state_country": "Quillfeather", "issue_date": "2031",
                              "expiration_date": "2033"}},
        {"taxonomy_code": "F1", "element_idx_start": 11,
         "text": "Marbleton Board of Example Examiners #00000",
         "extracted_fields": {"state_country": "Marbleton", "license_number": "00000"}},
    ]
    npi = {"taxonomy_code": "F1", "element_idx_start": 12, "text": "NPI 0000000000",
           "extracted_fields": {"license_type": "NPI", "license_number": "0000000000"}}
    dea = {"taxonomy_code": "F1", "element_idx_start": 13, "text": "DEA XX0000000",
           "extracted_fields": {"license_type": "DEA", "license_number": "XX0000000"}}
    no_number = {"taxonomy_code": "F1", "element_idx_start": 14, "text": "NPI number: N/A",
                 "extracted_fields": {}}
    entries = [*licences, npi, dea, no_number]
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._row_receipts.begin_section("licensure")
    gen._fill_licensure(entries)
    gen._row_receipts.end_section()
    receipt, = gen._row_receipts.receipts({"licensure": entries})
    assert (receipt.given, receipt.written, receipt.elsewhere, receipt.lost) == (5, 2, 3, ())


def test_534_an_npi_the_identifier_table_never_shows_is_lost_on_the_receipt():
    """A number the NPI slot never got (stage 4 left it in the text only),
    or a second, different NPI, is shown nowhere: the receipt reports it."""
    unclaimed = {"taxonomy_code": "F1", "element_idx_start": 20, "text": "NPI number: 1000000000",
                 "extracted_fields": {}}
    first = {"taxonomy_code": "F1", "element_idx_start": 21, "text": "NPI 2000000000",
             "extracted_fields": {"license_type": "NPI", "license_number": "2000000000"}}
    second = {"taxonomy_code": "F1", "element_idx_start": 22, "text": "NPI 3000000000",
              "extracted_fields": {"license_type": "NPI", "license_number": "3000000000"}}
    result = _resolve_licensure([unclaimed, first, second])
    assert result.identifiers.npi == "2000000000"
    assert [raw["element_idx_start"] for raw in result.no_row] == [21]


def test_534_a_licence_whose_row_is_removed_is_lost_on_the_receipt():
    """The receipt is the row itself: a licence row wiped after it was
    written vouches for nothing, so the entry reads lost."""
    entry = {"taxonomy_code": "F1", "element_idx_start": 10, "text": "Quillfeather licence 2031",
             "extracted_fields": {"state_country": "Quillfeather", "issue_date": "2031"}}
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._row_receipts.begin_section("licensure")
    gen._fill_licensure([entry])
    gen._row_receipts.end_section()
    row = next(r for t in gen.doc.tables for r in t.rows if r.cells[0].text == "Quillfeather")
    row._tr.getparent().remove(row._tr)
    receipt, = gen._row_receipts.receipts({"licensure": [entry]})
    assert [lost.element_idx_start for lost in receipt.lost] == [10]


def test_1254_an_all_null_licence_table_header_row_writes_no_row_and_is_set_aside():
    """#1254: a source licence table's header row that stage 4 extracted
    nothing from wrote its text as a licence row. It now writes none and is
    set aside, not lost; an all-null record whose text is content is still
    a row, from its text."""
    blank = {"state_country": None, "license_number": None, "issue_date": None,
             "expiration_date": None}
    header = {"taxonomy_code": "F1", "element_idx_start": "40.0",
              "text": "State | License Number | Date of Issue\n(mm/dd/yyyy) | Date of Last Registration",
              "extracted_fields": dict(blank)}
    content = {"taxonomy_code": "F1", "element_idx_start": 41,
               "text": "Fictional Registry Diplomate", "extracted_fields": dict(blank)}
    result = _resolve_licensure([header, content])
    assert [record.state for record in result.licenses] == ["Fictional Registry Diplomate"]
    assert [raw["element_idx_start"] for raw in result.no_row] == ["40.0"]
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._row_receipts.begin_section("licensure")
    gen._fill_licensure([header, content])
    gen._row_receipts.end_section()
    receipt, = gen._row_receipts.receipts({"licensure": [header, content]})
    assert (receipt.given, receipt.written, receipt.elsewhere, receipt.lost) == (2, 1, 1, ())


# ---------------------------------------------------------------------------
# JWVTMA-04: an NPI-labelled row whose number stage 4 left in the text only.
# JWVTMA-09b: a form question whose answer cell is still "Yes/No/NA".

_ALL_NULL = {"state_country": None, "license_number": None, "issue_date": None,
             "expiration_date": None}


def _text_only_npi(idx, text="d. NPI number (optional): | 1000000004"):
    return {"taxonomy_code": "F1", "element_idx_start": idx, "text": text,
            "extracted_fields": dict(_ALL_NULL)}


def _npi_row_value(doc):
    return next(row.cells[1].text for table in doc.tables for row in table.rows
                if len(row.cells) >= 2 and row.cells[0].text.lower().startswith("npi number"))


def test_jwvtma04_an_npi_held_only_in_the_text_fills_the_slot_and_writes_no_row():
    entry = _text_only_npi(30)
    result = _resolve_licensure([entry])
    assert result.identifiers.npi == "1000000004"
    assert result.licenses == ()
    assert [raw["element_idx_start"] for raw in result.no_row] == [30]


def test_jwvtma04_a_text_only_npi_reaches_the_identifier_table_and_is_set_aside():
    entry = _text_only_npi(30)
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._row_receipts.begin_section("licensure")
    gen._fill_licensure([entry])
    gen._row_receipts.end_section()
    assert _npi_row_value(gen.doc) == "1000000004"
    receipt, = gen._row_receipts.receipts({"licensure": [entry]})
    assert (receipt.given, receipt.written, receipt.elsewhere, receipt.lost) == (1, 0, 1, ())


def test_jwvtma04_a_number_cell_npi_wins_over_a_text_only_one_whatever_the_order():
    field_npi = {"taxonomy_code": "F1", "element_idx_start": 31, "text": "NPI 2000000002",
                 "extracted_fields": {"license_type": "NPI", "license_number": "2000000002"}}
    for entries in ([_text_only_npi(30), field_npi], [field_npi, _text_only_npi(30)]):
        result = _resolve_licensure(entries)
        assert result.identifiers.npi == "2000000002"
        assert [raw["element_idx_start"] for raw in result.no_row] == [31]


def test_jwvtma04_a_text_only_npi_equal_to_the_claimed_one_writes_no_row_either():
    field_npi = {"taxonomy_code": "F1", "element_idx_start": 31, "text": "NPI 1000000004",
                 "extracted_fields": {"license_type": "NPI", "license_number": "1000000004"}}
    result = _resolve_licensure([_text_only_npi(30), field_npi])
    assert result.identifiers.npi == "1000000004"
    assert sorted(raw["element_idx_start"] for raw in result.no_row) == [30, 31]


def test_jwvtma04_two_npi_shaped_runs_in_the_text_claim_neither():
    entry = _text_only_npi(30, "NPI number: 1000000004 or 3000000000")
    result = _resolve_licensure([entry])
    assert not result.identifiers.npi
    assert result.no_row == ()


@pytest.mark.parametrize("text", [
    "Wrenshire Medical License 1234567890; NPI pending",  # fails the check digit
    "NPI number: 1999999996",                             # fails the check digit
    "NPI number: 12345678939",                            # 11 digits
    "NPI number: \u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669\u0663",  # not ASCII
])
def test_jwvtma04_a_text_run_that_is_not_a_valid_npi_is_not_claimed(text):
    result = _resolve_licensure([_text_only_npi(30, text)])
    assert not result.identifiers.npi
    assert result.no_row == ()


def test_jwvtma04_a_text_only_npi_after_a_claimed_one_logs_no_spurious_warning(caplog):
    field_npi = {"taxonomy_code": "F1", "element_idx_start": 31, "text": "NPI 1000000004",
                 "extracted_fields": {"license_type": "NPI", "license_number": "1000000004"}}
    with caplog.at_level(logging.WARNING):
        _resolve_licensure([field_npi, _text_only_npi(30)])
    assert "second NPI candidate" not in caplog.text


_FORM_QUESTION = ("b. If no license: | Yes/No/NA\n"
                  "1. Do you have a temporary certificate? | Yes/No/NA")


def _form_question(text=_FORM_QUESTION, **fields):
    return {"taxonomy_code": "F1", "element_idx_start": "37.0", "text": text,
            "extracted_fields": {**_ALL_NULL, **fields}}


@pytest.mark.parametrize("text", [_FORM_QUESTION, "b. If no license: | Yes/No",
                                  "b. If no license:\nYES/NO/NA"])
def test_jwvtma09b_an_unanswered_form_question_writes_no_row(text):
    result = _resolve_licensure([_form_question(text)])
    assert result.licenses == ()
    assert [raw["element_idx_start"] for raw in result.no_row] == ["37.0"]


@pytest.mark.parametrize("entry", [
    _form_question("b. If no license: | Yes"),                     # answered
    _form_question("b. If no license: | Yes/No/NA | Wrenshire"),   # a piece of its own
    _form_question("b. If no license:"),                           # no placeholder
    _form_question("b. If no license: | Yes / No"),                # not the template's own
    _form_question(state_country="Wrenshire"),                     # stage 4 read a value
])
def test_jwvtma09b_an_answered_or_filled_record_is_still_a_row(entry):
    result = _resolve_licensure([entry])
    assert len(result.licenses) == 1
    assert result.no_row == ()


def test_jwvtma09b_the_appendix_drops_the_form_question_too():
    """Set aside, the entry never reaches #2237's copy; and if a later pass
    offers its text to the Appendix, the Appendix's own filter drops it."""
    from unified_pipeline.stage6.sections.appendix import is_appendix_furniture
    assert is_appendix_furniture(_form_question())


# ---------------------------------------------------------------------------
# VXTRLC: one F1 entry that is a licence row fused with the form's DEA and
# NPI lines. The NPI label anywhere in the text made the licence NUMBER the
# NPI: no licence row, the real NPI dropped, the entry set aside as placed.

from unified_pipeline.stage6.normalization import CAT_DEA  # noqa: E402

_FUSED_FIELDS = {"state_country": "Wrenshire", "license_number": "654321",
                 "issue_date": "2031-07-31", "expiration_date": "2033-07-31"}
_FUSED_PARAGRAPHS = ("Wrenshire 654321 N/A 07/31/2031-07/31/2033\t"
                     "DEA number: (optional) AB1234567\tNPI number: (optional) 1000000004")
_FUSED_TABLE_ROWS = ("Wrenshire | 654321 | 07/31/2031 | 07/31/2033\n"
                     "c. DEA number (optional): | AB1234567\nd. NPI number (optional): | 1000000004")


def _fused(text=_FUSED_PARAGRAPHS, **fields):
    return {"taxonomy_code": "F1", "element_idx_start": 37, "element_idx_end": 39, "text": text,
            "extracted_fields": {**_FUSED_FIELDS, **fields}}


@pytest.mark.parametrize("text", [_FUSED_PARAGRAPHS, _FUSED_TABLE_ROWS])
def test_vxtrlc_a_licence_fused_with_dea_and_npi_lines_is_three_records(text):
    entry = _fused(text)
    result = _resolve_licensure([entry])
    assert [(row.state, row.number, row.issue_date, row.last_registration_date)
            for row in result.licenses] == [("Wrenshire", "654321", "07/31/2031", "07/31/2033")]
    assert result.identifiers.npi == "1000000004"
    assert result.dea_withheld is True
    assert result.no_row == ()
    assert "AB1234567" not in entry["text"] and "DEA" not in entry["text"]
    assert "654321" in entry["text"] and "1000000004" in entry["text"]


def test_vxtrlc_the_fused_entry_writes_its_row_and_its_receipt_is_the_row():
    entry = _fused()
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._row_receipts.begin_section("licensure")
    gen._fill_licensure([entry])
    gen._row_receipts.end_section()
    assert _npi_row_value(gen.doc) == "1000000004"
    rows = [[cell.text for cell in row.cells] for row in _licensure_table(gen.doc).rows[1:]]
    assert rows == [["Wrenshire", "654321", "07/31/2031", "07/31/2033"]]
    assert [item.category for item in gen._pii_result.withheld] == [CAT_DEA]
    receipt, = gen._row_receipts.receipts({"licensure": [entry]})
    assert (receipt.given, receipt.written, receipt.elsewhere, receipt.lost) == (1, 1, 0, ())


def test_vxtrlc_a_state_abbreviation_before_the_licence_number_is_no_dea_number():
    """"WR 7654321" reads DEA-like, but it is the number cell the row prints."""
    entry = _fused("WR 7654321 2031\tDEA number: AB1234567\tNPI number: 1000000004",
                   state_country="WR", license_number="7654321")
    result = _resolve_licensure([entry])
    assert [(row.state, row.number) for row in result.licenses] == [("WR", "7654321")]
    assert (result.identifiers.npi, result.dea_withheld) == ("1000000004", True)


def test_vxtrlc_a_dea_line_with_no_value_is_cut_and_withholds_nothing():
    entry = _fused("Wrenshire 654321 2031\tDEA number: (optional) N/A")
    result = _resolve_licensure([entry])
    assert [row.number for row in result.licenses] == ["654321"]
    assert result.dea_withheld is False
    assert entry["text"] == "Wrenshire 654321 2031"


@pytest.mark.parametrize("text, fields", [
    # headed by the DEA label: a DEA record, and the next line is its own
    ("DEA registration, active\tCertificate 654321", {}),
    # no licence number read: the fields may be the registration's
    ("Wrenshire 2031-Present\tDEA number: AB1234567", {"license_number": None}),
    # the label's value is on a line of its own, and stays behind
    ("Wrenshire\t654321\tDEA number:\tAB1234567", {}),
    # the number cell is DEA-like
    ("Wrenshire XY7654321\tDEA number: AB1234567", {"license_number": "XY7654321"}),
    # a line that stays names a DEA registration too
    ("Wrenshire 654321 (DEA on file)\tDEA number: AB1234567", {}),
    # the expiry stage 4 read is the DEA line's
    ("Wrenshire 654321 issued 07/31/2031\tDEA number: AB1234567 exp 07/31/2033", {}),
    # the issue date stage 4 read is the DEA line's
    ("Wrenshire 654321 exp 07/31/2033\tDEA number: AB1234567 issued 01/15/2029",
     {"issue_date": "2029-01-15"}),
])
def test_vxtrlc_a_doubtful_dea_line_is_not_cut_and_the_entry_is_withheld_whole(text, fields):
    entry = _fused(text, **fields)
    result = _resolve_licensure([entry])
    assert result.licenses == ()
    assert result.dea_withheld is True
    assert [raw["element_idx_start"] for raw in result.no_row] == [37]
    assert "AB1234567" not in entry["text"]


def test_vxtrlc_a_dea_line_is_cut_when_its_year_is_the_licence_lines_too():
    entry = _fused("Wrenshire 654321 exp 07/31/2033\tDEA number: AB1234567 exp 07/31/2033")
    result = _resolve_licensure([entry])
    assert [row.number for row in result.licenses] == ["654321"]
    assert result.dea_withheld is True
    assert entry["text"] == "Wrenshire 654321 exp 07/31/2033"


def test_vxtrlc_a_dea_line_holding_the_number_stage_4_read_is_not_cut():
    """The fields may be the registration's: the entry is left whole, to
    `_is_dea_record`, as before."""
    text = "Wrenshire 2031-Present\tDEA number: 654321"
    entry = _fused(text)
    result = _resolve_licensure([entry])
    assert entry["text"] == text
    assert result.dea_withheld is False


@pytest.mark.parametrize("text, npi", [
    ("Wrenshire medical license 654321\tNPI 1000000004", "1000000004"),  # carried, claimed
    ("NPI 1000000004\tWrenshire medical license 654321", "1000000004"),  # the NPI line first
    ("NPI 1000000004\nWrenshire medical license 654321", "1000000004"),  # and a line break
    ("Wrenshire medical license 654321\nNPI 1999999996", None),          # fails the check digit
    ("Wrenshire medical license 654321\tNPI on file", None),             # no NPI stated
    ("NPI number: (optional)\tWrenshire 654321 07/31/2031", None),       # a blank NPI line first
])
def test_vxtrlc_a_licence_number_on_another_line_than_the_npi_label_is_no_npi(text, npi):
    result = _resolve_licensure([_fused(text)])
    assert [(row.state, row.number) for row in result.licenses] == [("Wrenshire", "654321")]
    assert result.identifiers.npi == npi
    assert result.no_row == ()


@pytest.mark.parametrize("number", [
    "4301000001",  # NPI-shaped, fails the NPI check digit
    "4300000005",  # passes it by chance: the label names the other number
])
def test_vxtrlc_a_ten_digit_licence_number_is_no_npi_beside_a_labelled_one(number):
    entry = _fused(f"Wrenshire {number} N/A 07/31/2031-07/31/2033\t"
                   "DEA number: AB1234567\tNPI number: 1000000004", license_number=number)
    result = _resolve_licensure([entry])
    assert [(row.state, row.number) for row in result.licenses] == [("Wrenshire", number)]
    assert (result.identifiers.npi, result.dea_withheld) == ("1000000004", True)
    assert result.no_row == () and result.npi_not_claimed == ()


def test_vxtrlc_a_ten_digit_licence_number_beside_a_blank_npi_line_is_a_licence_row():
    """It passes the NPI check digit by chance; no check digit decides the slot."""
    entry = _fused("Wrenshire 4300000005 07/31/2031\tNPI number: (optional)",
                   license_number="4300000005")
    result = _resolve_licensure([entry])
    assert [(row.state, row.number) for row in result.licenses] == [("Wrenshire", "4300000005")]
    assert result.identifiers.npi is None
    assert result.no_row == () and result.npi_not_claimed == ()


def test_vxtrlc_a_line_that_names_a_licence_and_no_state_is_a_licence_row():
    entry = _fused("License 654321 07/31/2031\tNPI number: (optional)", state_country=None)
    result = _resolve_licensure([entry])
    assert [row.number for row in result.licenses] == ["654321"]
    assert result.identifiers.npi is None
    assert result.no_row == ()


# A true NPI row keeps the NPI slot whatever its number's length or check
# digit: a mistyped NPI printed as a licence row, the NPI cell empty and no
# warning, is a worse answer than the mistyped number in its own cell.
_NPI_ROWS = [
    # one line, the label in any form, a number that fails the check digit
    ("National Provider Identifier: 1999999996", "1999999996", None),
    ("National Provider Identifier (NPI): 1999999996", "1999999996", None),
    ("Individual NPI: 1999999996", "1999999996", None),
    ("1999999996 (NPI)", "1999999996", None),
    ("NPI (federal): 1999999996", "1999999996", "Wrenshire"),
    ("National Provider Identifier: 19999999961", "19999999961", None),  # a digit too many
    ("Provider NPI: 123456789", "123456789", None),                      # a digit short
    ("Provider number 1234567890", "1234567890", None),   # unlabelled: the shape tiebreak
    ("Wrenshire medical license (NPI 1999999996)", "1999999996", "Wrenshire"),
    # several lines, and the number is on the line that carries the label
    ("Wrenshire license 654321 issued 2031\tIndividual NPI: 1999999996", "1999999996",
     "Wrenshire"),
    ("National Provider Identifier: 1999999996\tNPI on file", "1999999996", "Wrenshire"),
    # the label cell is above its value cell
    ("Wrenshire license\tNPI number:\t1999999996", "1999999996", "Wrenshire"),
    # stage 4 respaced the cell: its line cannot be told
    ("NPI: 1999 999 996\tWrenshire license on file", "1999999996", "Wrenshire"),
    # no line carries a label: the shape tiebreak, as for one line
    ("License 1234567890\tissued 07/31/2031", "1234567890", None),
    # the label is on another line, but nothing names a jurisdiction or a licence
    ("Provider number 1999999996\tNPI", "1999999996", None),
]


@pytest.mark.parametrize("text, number, state", _NPI_ROWS)
def test_vxtrlc_an_npi_row_keeps_the_npi_slot_whatever_its_check_digit(text, number, state):
    entry = _fused(text, license_number=number, state_country=state)
    result = _resolve_licensure([entry])
    assert result.identifiers.npi == number
    assert result.licenses == ()
    assert [raw["element_idx_start"] for raw in result.no_row] == [37]
    assert result.npi_not_claimed == ()


def test_vxtrlc_a_mistyped_npi_reaches_the_npi_cell_and_writes_no_licence_row():
    entry = _fused("National Provider Identifier: 1999999996", license_number="1999999996",
                   state_country=None)
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._row_receipts.begin_section("licensure")
    gen._fill_licensure([entry])
    gen._row_receipts.end_section()
    assert _npi_row_value(gen.doc) == "1999999996"
    rows = [[cell.text for cell in row.cells] for row in _licensure_table(gen.doc).rows[1:]]
    assert [row for row in rows if any(row)] == []
    assert gen._section_failures == []


@pytest.mark.parametrize("text, state", [
    ("DEA license: AB1234567\tNPI: 1000000004", None),
    ("Wrenshire DEA license: AB1234567\tNPI: 1000000004", "Wrenshire"),
    ("DEA license: AB1234567, NPI: 1000000004", None),  # one line: never left the NPI path
])
def test_vxtrlc_a_dea_number_in_the_cell_of_an_npi_labelled_entry_is_withheld(text, state):
    """The entry is not an NPI row, and it is no licence row either (#821)."""
    entry = _fused(text, license_number="AB1234567", state_country=state)
    result = _resolve_licensure([entry])
    assert result.licenses == ()
    assert result.dea_withheld is True
    assert result.identifiers.npi == "1000000004"
    assert "AB1234567" not in entry["text"]


@pytest.mark.parametrize("number", ["100000000", "1000000040"])  # cut short; digits swapped
def test_vxtrlc_an_npi_row_whose_number_cell_disagrees_with_its_text_writes_no_licence_row(number):
    entry = _fused("NPI: 1000000004", license_number=number, state_country=None)
    result = _resolve_licensure([entry])
    assert result.licenses == ()
    assert result.identifiers.npi == number
    assert [raw["element_idx_start"] for raw in result.no_row] == [37]


@pytest.mark.parametrize("text", [
    "Wrenshire 654321 2031\tNPI number: 1999999996",              # fails the check digit
    "Wrenshire 654321 2031\tNPI number: 1000000004\tFax 2125550100",  # two NPI-shaped numbers
    "Wrenshire 654321 2031\tNPI number: (optional) 100000004",    # a digit short
    "Wrenshire 654321 2031\tNPI number:\t100000004",              # the value on its own line
    "Wrenshire medical license 654321\nNPI 1999999996",            # a line break, not a tab
])
def test_vxtrlc_an_npi_line_that_is_not_claimed_is_reported(text):
    entry = _fused(text)
    result = _resolve_licensure([entry])
    assert [row.number for row in result.licenses] == ["654321"]
    assert result.identifiers.npi is None
    assert [raw["element_idx_start"] for raw in result.npi_not_claimed] == [37]


@pytest.mark.parametrize("text", [
    _FUSED_PARAGRAPHS,                                   # its NPI is claimed
    "Wrenshire 654321 2031 (NPI on file)",               # states none
    "Wrenshire 654321\tNPI number: (optional) | 2031",   # a year is no NPI
    "Wrenshire 654321\tFax 2125550100",                  # NPI-shaped, no NPI label
])
def test_vxtrlc_an_entry_with_no_unclaimed_npi_is_not_reported(text):
    assert _resolve_licensure([_fused(text)]).npi_not_claimed == ()


def test_vxtrlc_an_npi_shaped_licence_number_is_not_an_unclaimed_npi():
    entry = _fused("Wrenshire 4301000001\tNPI on file", license_number="4301000001")
    result = _resolve_licensure([entry])
    assert [row.number for row in result.licenses] == ["4301000001"]
    assert result.identifiers.npi is None and result.npi_not_claimed == ()


def test_vxtrlc_a_second_npi_the_slot_does_not_show_is_reported_and_not_set_aside():
    first = {"taxonomy_code": "F1", "element_idx_start": 31, "text": "NPI: 1000000004",
             "extracted_fields": {"license_number": "1000000004"}}
    second = {"taxonomy_code": "F1", "element_idx_start": 32, "text": "NPI: 123456789",
              "extracted_fields": {"license_number": "123456789"}}
    result = _resolve_licensure([first, second])
    assert result.identifiers.npi == "1000000004"
    assert [raw["element_idx_start"] for raw in result.no_row] == [31]
    assert [raw["element_idx_start"] for raw in result.npi_not_claimed] == [32]


def test_vxtrlc_the_unclaimed_npi_reaches_the_render_warnings_without_cv_text():
    entry = _fused("Wrenshire 654321 2031\tNPI number: 1999999996")
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._row_receipts.begin_section("licensure")
    gen._fill_licensure([entry])
    gen._row_receipts.end_section()
    assert _npi_row_value(gen.doc) == ""
    warning, = gen._section_failures
    assert (warning["check"], warning["severity"], warning["section"]) == (
        "licensure_npi_not_claimed", "WARN", "licensure")
    assert warning["evidence"] == ["element_idx_start=37"]
    assert "1999999996" not in str(warning) and "Wrenshire" not in str(warning)


def test_vxtrlc_a_claimed_npi_writes_no_render_warning():
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._row_receipts.begin_section("licensure")
    gen._fill_licensure([_fused()])
    gen._row_receipts.end_section()
    assert gen._section_failures == []


def test_vxtrlc_a_licence_number_with_no_state_beside_an_npi_is_no_npi():
    entry = _fused("Medical license 654321\tNPI 1000000004", state_country=None)
    result = _resolve_licensure([entry])
    assert [row.number for row in result.licenses] == ["654321"]
    assert result.identifiers.npi == "1000000004"


def test_vxtrlc_a_number_cell_npi_wins_over_a_carried_one():
    field_npi = {"taxonomy_code": "F1", "element_idx_start": 31, "text": "NPI 2000000002",
                 "extracted_fields": {"license_number": "2000000002"}}
    for entries in ([_fused(), field_npi], [field_npi, _fused()]):
        result = _resolve_licensure(entries)
        assert result.identifiers.npi == "2000000002"
        assert [row.number for row in result.licenses] == ["654321"]
        assert [raw["element_idx_start"] for raw in result.no_row] == [31]
        # the carried NPI lost the slot: the cell does not show it
        assert [raw["element_idx_start"] for raw in result.npi_not_claimed] == [37]


@pytest.mark.parametrize("text, number, state", [
    ("NPI number: 123456789 (Wrenshire)", "123456789", "Wrenshire"),  # mistyped; its line's label
    ("d. NPI number (optional): | 123456789", "123456789", None),     # a form row's label cell
    ("Wrenshire NPI 1000 000 004", "1000 000 004", "Wrenshire"),  # spaced groups, check digit
    ("NPI1000000004", "NPI1000000004", None),                     # label fused into the cell
    ("Wrenshire provider 1000000004 (NPI)", "1000000004", "Wrenshire"),  # unnamed, check digit
])
def test_vxtrlc_a_number_cell_that_is_the_npi_still_fills_the_slot(text, number, state):
    entry = _fused(text, license_number=number, state_country=state)
    result = _resolve_licensure([entry])
    assert result.identifiers.npi == number
    assert result.licenses == ()
    assert [raw["element_idx_start"] for raw in result.no_row] == [37]


def test_vxtrlc_a_license_type_of_npi_is_the_label_whatever_the_number():
    entry = _fused("Wrenshire license 654321\tNPI", license_type="NPI")
    result = _resolve_licensure([entry])
    assert result.identifiers.npi == "654321"
    assert result.licenses == ()
