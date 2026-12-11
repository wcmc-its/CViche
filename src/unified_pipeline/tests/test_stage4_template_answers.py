"""#2068: `stage4.template_answers` fills a blank field with the answer beside
a template label the source wrapped over two lines.

    python3 -m pytest src/unified_pipeline/tests/test_stage4_template_answers.py -p no:cacheprovider

Pure and offline. Synthetic entries only.
"""

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from unified_pipeline.stage4.schemas import STAGE4_RECORDS_KEY  # noqa: E402
from unified_pipeline.stage4.template_answers import (  # noqa: E402
    WRAPPED_LABEL_FIELDS,
    fill_wrapped_label_answers,
)

_LABEL_TAIL = "foundation, industry; type of grant)*"
_REST = "Project title: Glade Study\tDuration of support: 2031-2034"


def _grant(funder="Larchmont Trust", code="M2A", agency=None, **fields):
    text = f"Award Source: (funding agency, federal, {funder}\t{_LABEL_TAIL}\t{_REST}"
    return {"text": text, "taxonomy_code": code,
            "extracted_fields": {"title": "Glade Study", "agency": agency, **fields}}


def _filled(entry):
    (out,) = fill_wrapped_label_answers([entry], STAGE4_RECORDS_KEY)
    return out


@pytest.mark.parametrize("code", sorted(WRAPPED_LABEL_FIELDS))
def test_a_blank_funder_is_filled_from_the_wrapped_award_source_label(code):
    # VXTRLC 135: the model read the wrapped label as an unfilled field.
    entry = _grant(code=code)
    before = copy.deepcopy(entry)
    out = _filled(entry)
    assert out["extracted_fields"]["agency"] == "Larchmont Trust"
    assert out["extracted_fields"]["title"] == "Glade Study"
    assert out["reformatted_fields"]["agency"]["original"] is None
    assert out["reformatted_fields"]["agency"]["reformatted"] == "Larchmont Trust"
    assert entry == before  # a copy; the input is not written to


def test_the_codes_are_the_three_research_support_buckets():
    assert sorted(WRAPPED_LABEL_FIELDS) == ["M2A", "M2B", "M2C"]


@pytest.mark.parametrize("entry", [
    _grant(agency="Fernbank Foundation"),            # a stored funder is never replaced
    _grant(code="N2"),                               # not a code the label is read for
    _grant(funder="N/A"),                            # the answer says there is none
    _grant(**{STAGE4_RECORDS_KEY: [{"title": "Glade Study"}, {"title": "Moss Study"}]}),
    {"text": f"Award Source: (funding agency, federal,\t{_LABEL_TAIL}\t{_REST}",   # no answer written
     "taxonomy_code": "M2A", "extracted_fields": {"agency": None}},
    # PBHFSI 206's shape: a table row whose label cell breaks, and the model
    # filed the answer as the grant number.
    {"text": "Award Source: | R01 ZZ000000\n(funding agency, type of grant)\nProject title: | Glade Study",
     "taxonomy_code": "M2B", "extracted_fields": {"agency": None, "grant_number": "R01 ZZ000000"}},
    # More than one cell beside the label: which answers it cannot be told.
    {"text": "Award Source: | Larchmont Trust | Fernbank Foundation\n(funding agency, type of grant)",
     "taxonomy_code": "M2B", "extracted_fields": {"agency": None}},
    {"text": "Larchmont Trust\tGlade Study, 2031-2034", "taxonomy_code": "M2A",     # no label at all
     "extracted_fields": {"agency": None}},
    {"text": _grant()["text"], "taxonomy_code": "M2A", "extracted_fields": None},
    {"text": _grant()["text"], "taxonomy_code": "M2A"},
])
def test_entries_the_pass_leaves_exactly_as_they_were(entry):
    assert _filled(entry) is entry


@pytest.mark.parametrize("funder, fields", [
    # The answer holds the grant number beside other words, ...
    ("Larchmont R01 ZZ000000", {"grant_number": "R01 ZZ000000"}),
    ("Larchmont NCT00000000", {"nct_number": "NCT00000000"}),
    # ... is part of the number the model stored, ...
    ("R01 ZZ000000", {"grant_number": "5 R01 ZZ000000-03"}),
    # ... or holds the whole title.
    ("Larchmont Trust: Glade Study", {}),
])
def test_an_answer_the_model_filed_under_another_field_of_the_table_fills_nothing(funder, fields):
    entry = _grant(funder=funder, **fields)
    assert _filled(entry) is entry


@pytest.mark.parametrize("funder, fields", [
    # Round 2: compared as characters over every stored value, each of these
    # refused the fill and the grant rendered with no funder at all.
    ("Larchmont Hospital Fund", {"pi_role": "PI"}),               # "pi" in "hospital"
    ("Spirit of Larchmont Fund", {"pi_role": "PI", "status": "Fund"}),
    ("Larchmont Trust 2031", {"start_date": "2031", "end_date": "2034"}),
    ("Larchmont Trust", {"pi_name": "Larchmont", "notes": "Trust"}),
    # Letters of a number are not the number, either way round.
    ("Larchmont R010 Fund", {"grant_number": "R01"}),
    ("Arch Fund", {"grant_number": "Larch Fund 7"}),
    # A funder the title also names is still the funder.
    ("Glade", {}),
])
def test_a_short_or_unrelated_stored_value_does_not_stop_the_fill(funder, fields):
    assert _filled(_grant(funder=funder, **fields))["extracted_fields"]["agency"] == funder


def test_two_wrapped_award_source_labels_in_one_entry_fill_nothing():
    # Two grants in one entry: which funder is this record's cannot be told.
    first, second = _grant(), _grant(funder="Fernbank Foundation")
    entry = {"text": f"{first['text']}\t{second['text']}", "taxonomy_code": "M2A",
             "extracted_fields": {"agency": None}}
    assert _filled(entry) is entry



def test_a_table_row_s_wrapped_label_fills_a_blank_funder_without_the_cell_separator():
    entry = {"text": "Award Source: | Larchmont Trust\n(funding agency, type of grant)\n"
                     "Project title: | Glade Study",
             "taxonomy_code": "M2B", "extracted_fields": {"agency": None, "title": "Glade Study"}}
    assert _filled(entry)["extracted_fields"]["agency"] == "Larchmont Trust"
