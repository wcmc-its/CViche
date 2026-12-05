"""Guard for #812: every `.text =` site in `service.py` must survive a
non-str stage-4 field value.

web204 (2026-09-11 corpus batch, the largest CV in it at 2,938 entries) lost
its entire WCM output because one Q4C entry ("Editorial Board Member for:
<journal>, <year> - <year>; <journal>, <year> - Present; ..." -- several editorial
boards fused into one entry) came back from stage 4 with `journal_name` as a
list of `{"name": ..., "start_date": ..., "end_date": ...}` dicts instead of a
string. `_fill_other_service` assigned that straight to `row.cells[1].text`;
python-docx's `text` setter iterates the value and a dict element reaches
`add_char`, which raises `TypeError`. The CLI driver caught the exception,
printed `Warning: Stage 6 failed`, and produced no docx; the web orchestrator
raises and fails the run outright.

`stage6/normalization/fields.py` already had a recursing list/dict -> text
coercer (`_committee_cell_text`, re-exported here as `_cell_text` since
"committee" misleads at these call sites -- `role`, `organization`, `dates`,
`journal` are not committees) for exactly this failure mode, but the service
renderer's four writers (`_fill_service_boards`, `_add_extramural_row`,
`_fill_journal_reviewing`, `_fill_other_service`) never routed their field
values through it. This is the CLASS fix, not a one-field patch: every value
reaching a `.text =` assignment across all four writers now goes through
`_cell_text`, and `journal_name` specifically -- the one field observed
carrying per-record dates alongside its per-record name -- goes through the
new `_journal_name_cell_text` instead, which renders "<name> (<start>-<end>)"
per record when every record supplies both, and falls through to `_cell_text`
(dropping the dates, never the content) for any other shape.

`_journal_name_cell_text` and `_cell_text` are module-level functions, not
mixin methods, per `test_stage6_mixin_name_collisions.py`'s standing rule: a
name added to a section mixin can silently shadow -- or be shadowed by --
another mixin's method of the same name through Python's MRO, which is
exactly how the `_add_table_row` collision took down 52/66 corpus CVs with
the full suite green (see that test's docstring). Neither name is defined by
any of the other 22 section mixins (confirmed by grep below).

Round 2 (verify-D-812, findings 1-3) closed three gaps this file's first
pass left open:

- Finding 1 (BLOCKER): the `dates` cell was never coerced -- each of
  `_fill_service_boards`, `_fill_extramural_leadership`, `_fill_journal_
  reviewing` and `_fill_other_service` calls `format_date_range()` directly
  on raw `fields.get('start_date'/'end_date')`. `format_date_for_section`
  only `str()`s its input rather than raising, so a structured date rendered
  its Python repr into the cell instead of crashing -- invisible to every
  test in Part 3, which only varied non-date fields.
- Finding 2 (BLOCKER, test coverage): three of the coercions this ticket's
  first pass ALREADY added had no test that would fail if their `_cell_text`
  wrapper were deleted -- `role` in `_fill_other_service`, `panel_name`, and
  `role` in `_add_extramural_row` (mutants M1/M9/M12 in verify-D-812, all
  survived with the rest of the suite green).
- Finding 3 (MAJOR): `_route_q2_entries` (service.py, the Q2 -> Q4D reroute
  every Q2 entry passes through in `_fill_service` BEFORE
  `_fill_service_boards` ever runs) called `.lower()` directly on raw
  `committee_name`/`role`/`organization`, so a structured value in any of
  those three fields on a Q2 entry crashed stage 6 before it ever reached
  the (already-fixed) `.text =` sites -- a real gap in "fix the class", not
  a `.text =` site technicality. Now coerced there too.

Part 4 below covers all three. `test_q2_structured_committee_name_is_
coerced_when_called_directly` still calls `_fill_service_boards` directly,
bypassing the router, to isolate that function's own coercion from the
router's (now also fixed, and separately tested by
`test_q2_list_committee_name_survives_router_end_to_end`).

    python3 -m pytest src/unified_pipeline/tests/test_stage6_service_field_coercion.py -p no:cacheprovider

Self-contained: no DB, no network, no LLM, no PII. Every fixture value is
fictional.
"""

import json
import sys
import tempfile
from pathlib import Path

import pytest
from docx import Document

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage6.normalization.fields import (  # noqa: E402
    _cell_text,
    _committee_cell_text,
)
from unified_pipeline.stage6.normalization.residue import (  # noqa: E402
    _DATE_SPAN,
    _line_without_shown_role_and_dates,
    _organization_left_in_text,
    line_states_role,
    line_without_edge_dates,
    name_without_unstated_body,
    names_non_seat_activity,
    own_activity_role,
)
from unified_pipeline.stage6.sections.service import (  # noqa: E402
    _join_names,
    _journal_name_cell_text,
    _journal_names_contain,
    _other_service_organization_text,
    _reviewing_org_and_committee_text,
)
from unified_pipeline.stage_6_word_template import WCMTemplateGenerator  # noqa: E402

# ---------------------------------------------------------------------------
# Part 1: `_journal_name_cell_text` unit tests (§6.9 case list).
#
#   str                              -> test_str_passes_through_unchanged
#   None                             -> test_none_becomes_empty_string
#   list of str                      -> test_list_of_str_generic_joins
#   list of dict, name + dates       -> test_list_of_dict_with_dates_joins_ranges
#   list of dict, no dates           -> test_list_of_dict_without_dates_falls_back
#   dict (single, not list)          -> test_single_dict_extracts_name_like_key
#   nested list                      -> test_nested_list_recurses
#   int                              -> test_int_is_stringified
#
# Two more beyond the required eight, both real shapes web204-class CVs can
# produce and both worth pinning explicitly:
#   one record has only a start_date -> test_start_date_only_still_ranges
#   one of several records lacks a date -> test_one_record_missing_date_falls_back_whole
# ---------------------------------------------------------------------------

Q4C = 'Q4C'


def test_str_passes_through_unchanged():
    assert _journal_name_cell_text("Fictional Journal of Widget Science", Q4C) == \
        "Fictional Journal of Widget Science"


def test_none_becomes_empty_string():
    assert _journal_name_cell_text(None, Q4C) == ""


def test_list_of_str_generic_joins():
    assert _journal_name_cell_text(
        ["Fictional Journal A", "Fictional Journal B"], Q4C
    ) == "Fictional Journal A; Fictional Journal B"


def test_list_of_dict_with_dates_joins_ranges():
    """The exact #812 shape: web204's Q4C multi-journal entry."""
    value = [
        {"name": "Fictional Journal of Widget Science", "start_date": "1901", "end_date": "1902"},
        {"name": "Fictional Advances in Gadget Technology", "start_date": "1950", "end_date": "present"},
    ]
    assert _journal_name_cell_text(value, Q4C) == (
        "Fictional Journal of Widget Science (1901-1902); "
        "Fictional Advances in Gadget Technology (1950-Present)"
    )


def test_list_of_dict_without_dates_falls_back():
    """No record supplies a date: fall through to the generic coercer, which
    joins names only -- it never invents a date, and it never drops the
    record for lacking one."""
    value = [{"name": "Fictional Journal A"}, {"name": "Fictional Journal B"}]
    assert _journal_name_cell_text(value, Q4C) == "Fictional Journal A; Fictional Journal B"


def test_single_dict_extracts_name_like_key():
    assert _journal_name_cell_text({"journal": "Fictional Journal Q"}, Q4C) == "Fictional Journal Q"
    assert _journal_name_cell_text({"name": "Fictional Journal R"}, Q4C) == "Fictional Journal R"


def test_nested_list_recurses():
    value = [["Fictional Journal A", "Fictional Journal B"], "Fictional Journal C"]
    assert _journal_name_cell_text(value, Q4C) == \
        "Fictional Journal A; Fictional Journal B; Fictional Journal C"


def test_int_is_stringified():
    assert _journal_name_cell_text(3, Q4C) == "3"


def test_start_date_only_still_ranges():
    """One record supplies only start_date -- `format_date_range` reads that
    as ongoing, matching every other date cell in this file."""
    value = [{"name": "Fictional Journal A", "start_date": "2010", "end_date": ""}]
    assert _journal_name_cell_text(value, Q4C) == "Fictional Journal A (2010-Present)"


def test_one_record_missing_date_falls_back_whole():
    """Ticket spec: "when the dicts carry name + start_date/end_date;
    otherwise the coercer's generic join" -- one record. One record without
    either date fails the all-records check, so ALL records fall back to the
    plain name join, including the one that did have a date: the ticket
    describes one fallback for the whole value, not a per-record mix."""
    value = [
        {"name": "Fictional Journal A", "start_date": "1901", "end_date": "1902"},
        {"name": "Fictional Journal B"},
    ]
    assert _journal_name_cell_text(value, Q4C) == "Fictional Journal A; Fictional Journal B"


def test_record_with_no_name_like_key_falls_back_whole():
    """An empty dict has no recognised key and no dict-values to join, so
    `_cell_text` returns "" for it -- that fails the "must have a name"
    check and the whole value falls back to the generic coercer, which drops
    the contentless record and keeps the real one."""
    value = [
        {"name": "Fictional Journal A", "start_date": "1901", "end_date": "1902"},
        {},
    ]
    assert _journal_name_cell_text(value, Q4C) == "Fictional Journal A"


def test_empty_list_and_empty_string_are_falsy_not_crashes():
    assert _journal_name_cell_text([], Q4C) == ""
    assert _journal_name_cell_text("", Q4C) == ""


# ---------------------------------------------------------------------------
# Part 2: no other section mixin defines either new module-level name as a
# method (the #625 `_add_table_row` collision class this ticket must not
# repeat -- see module docstring and test_stage6_mixin_name_collisions.py).
# ---------------------------------------------------------------------------

def test_new_helper_names_are_not_defined_by_any_mixin():
    for base in WCMTemplateGenerator.__bases__:
        assert '_journal_name_cell_text' not in vars(base), (
            f"{base.__name__} defines _journal_name_cell_text -- it must stay "
            f"a module-level function in service.py, not a mixin method"
        )
        assert '_cell_text' not in vars(base), (
            f"{base.__name__} defines _cell_text -- it must stay the "
            f"module-level re-export in normalization/fields.py"
        )


def test_cell_text_is_the_committee_coercer_alias() -> None:
    """`_cell_text` is `_committee_cell_text` itself, not a second implementation
    (#812 review, r4025163438): the str-on-every-branch guarantee that lets
    `_route_q2_entries` call `.lower()` on it is proven by
    test_stage6_committee_structured_fields.py::test_always_returns_str, and
    this identity is what makes that proof apply here."""
    assert _cell_text is _committee_cell_text


# ---------------------------------------------------------------------------
# Part 3: end-to-end regression guards through the REAL composed
# `WCMTemplateGenerator`, per the ticket's requirement #1 -- exact cell text,
# not merely "did not raise".
# ---------------------------------------------------------------------------

def _entry(code, **fields):
    return {"text": " ".join(str(v) for v in fields.values()),
            "taxonomy_code": code, "element_idx_start": 0,
            "extracted_fields": fields}


def _render(tmp_path, entries, uid="TEST12"):
    gen = WCMTemplateGenerator(verbose=False)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    ip.write_text(json.dumps({"document_uid": uid, "entries": entries}))
    gen.generate(str(ip), str(op), research_summary_path=None)
    return Document(str(op))


def _rows_containing(doc, needle):
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text for c in row.cells]
            if any(needle in c for c in cells):
                yield cells


def test_q4c_list_of_dict_journal_name_renders_joined_text_end_to_end(tmp_path):
    """The bug as filed: before the fix this raised `TypeError: 'in <string>'
    requires string as left operand, not dict` (a slightly different crash
    site than #812's traceback -- `role.lower() ... in organization.lower()`
    at this template's 2-column Editorial Board table -- but the same
    uncoerced-list-of-dict root cause) and produced no docx at all."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q4C", role="Editorial Board Member", journal_name=[
            {"name": "Fictional Journal of Widget Science", "start_date": "1901", "end_date": "1902"},
            {"name": "Fictional Advances in Gadget Technology", "start_date": "1950", "end_date": "present"},
        ]),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Journal of Widget Science"))
    assert len(rows) == 1, f"expected exactly one matching row, found {rows}"
    assert rows[0][0] == (
        "Editorial Board Member, Fictional Journal of Widget Science (1901-1902); "
        "Fictional Advances in Gadget Technology (1950-Present)"
    )


def test_q4c_plain_string_journal_name_is_byte_identical(tmp_path):
    """The identity guarantee: a CV that never had this shape must render
    exactly as it did before the coercion was added."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q4C", role="Editorial Board Member",
               journal_name="Fictional Journal of Widget Science",
               start_date="2005", end_date="2009"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Journal of Widget Science"))
    assert len(rows) == 1
    assert rows[0][0] == "Editorial Board Member, Fictional Journal of Widget Science"
    assert rows[0][1] == "2005-2009"


def test_q4d_list_of_dict_journal_name_with_dates_end_to_end(tmp_path):
    """`_fill_journal_reviewing` (Q4D) reads the same `journal_name` field as
    `_fill_other_service` (Q4C) -- the date-aware coercion applies there too,
    not only at the field #812's traceback happened to hit."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q4D", journal_name=[
            {"name": "Fictional Journal C", "start_date": "2010", "end_date": "2011"},
            {"name": "Fictional Journal D", "start_date": "2015", "end_date": "present"},
        ]),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Journal C"))
    assert len(rows) == 1
    assert rows[0][0] == "Fictional Journal C (2010-2011); Fictional Journal D (2015-Present)"


def test_q4d_list_of_dict_journal_name_without_dates_end_to_end(tmp_path):
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q4D", journal_name=[{"name": "Fictional Journal C"}, {"name": "Fictional Journal D"}]),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Journal C"))
    assert len(rows) == 1
    assert rows[0][0] == "Fictional Journal C; Fictional Journal D"


def test_q1_list_organization_end_to_end(tmp_path):
    """`_fill_extramural_leadership` -> `_add_extramural_row`: organization as
    a list of str, the shape #812's issue text names as already observed on
    the corpus for other Q-coded fields (`roles`, `committee_memberships`)."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q1", organization=["Fictional Org One", "Fictional Org Two"],
               role="Treasurer", start_date="1992", end_date="1997"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Org One"))
    assert len(rows) == 1
    assert rows[0][0] == "Fictional Org One; Fictional Org Two"
    assert rows[0][1] == "Treasurer"
    assert rows[0][2] == "1992-1997"


def test_q3_dict_agency_and_panel_name_end_to_end(tmp_path):
    """`_fill_other_service`'s Q3 branch: `agency` as a dict, `panel_name` a
    plain string appended onto it."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q3", agency={"name": "Fictional Agency"}, panel_name="Fictional Panel"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Agency"))
    assert len(rows) == 1
    assert rows[0][1] == "Fictional Agency - Fictional Panel"


def test_q2_structured_committee_name_is_coerced_when_called_directly(tmp_path):
    """`_fill_service_boards` itself coerces correctly; called directly to
    isolate that from the round-1 `_route_q2_entries` defect this ticket's
    round 2 fixes below (`test_q2_list_committee_name_survives_router_end_to_end`).
    Every Q2 entry goes through that router first in the real pipeline."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    entries = [_entry(
        "Q2",
        committee_name=["Fictional Board Alpha", "Fictional Board Beta"],
        role="Member", start_date="2010", end_date="2012",
    )]
    gen._fill_service_boards(entries)
    rows = list(_rows_containing(gen.doc, "Fictional Board Alpha"))
    assert len(rows) == 1
    assert rows[0][0] == "Fictional Board Alpha; Fictional Board Beta"
    assert rows[0][1] == "Member"
    assert rows[0][3] == "2010-2012"


# ---------------------------------------------------------------------------
# Part 4 (round 2, verify-D-812 findings 1-3): the dates parts, the three
# uncovered role/panel_name coercion sites (M1/M9/M12), and the Q2 router
# (`_route_q2_entries`) coercion.
# ---------------------------------------------------------------------------

def test_q2_list_start_date_is_coerced_when_called_directly():
    """Finding 1 (BLOCKER): `_fill_service_boards` computed
    `format_date_range(fields.get('start_date') or '', ...)` with no
    coercion -- `format_date_for_section` only `str()`s its input, so a
    list/dict start_date rendered its Python repr into the dates cell
    instead of raising or joining. Both parts are structured (list) so this
    kills a mutant dropping the `_cell_text` wrapper at EITHER read."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    entries = [_entry(
        "Q2",
        committee_name="Fictional Board Gamma",
        role="Member", start_date=["1930"], end_date=["1931"],
    )]
    gen._fill_service_boards(entries)
    rows = list(_rows_containing(gen.doc, "Fictional Board Gamma"))
    assert len(rows) == 1
    assert rows[0][3] == "1930-1931"


def test_q1_list_start_date_is_coerced_end_to_end(tmp_path):
    """Finding 1 (BLOCKER): `_fill_extramural_leadership` calls
    `format_date_range()` directly on raw `fields.get('start_date'/'end_date')`
    BEFORE `_add_extramural_row` ever runs -- that function's own coercion
    (killing M3/M12) never sees the damage already done upstream. Both
    parts are structured (list) so this kills a mutant dropping the
    `_cell_text` wrapper at EITHER read."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q1", organization="Fictional Org Three", role="Fictional Trustee",
               start_date=["1940"], end_date=["1941"]),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Org Three"))
    assert len(rows) == 1
    assert rows[0][2] == "1940-1941"


def test_q4d_dict_start_date_is_coerced_end_to_end(tmp_path):
    """Finding 1 (BLOCKER), the ticket's own dict-date example:
    `start_date={"year": "1992"}` has no key `_COMMITTEE_NAME_KEYS`
    recognises, so `_cell_text` falls back to joining the dict's own values
    -- yielding the bare year, not a repr. `end_date` is a list, so together
    this kills a mutant dropping the `_cell_text` wrapper at EITHER read.
    Exercises `_fill_journal_reviewing`'s date coercion (a plain
    `organization`, not `journal_name`, so the journal cell itself is
    unaffected by this ticket's other fix)."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q4D", organization="Fictional Journal E",
               start_date={"year": "1992"}, end_date=["1997"]),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Journal E"))
    assert len(rows) == 1
    assert rows[0][1] == "1992-1997"


def test_q3_list_start_date_is_coerced_end_to_end(tmp_path):
    """Finding 1 (BLOCKER): `_fill_other_service`'s own
    `format_date_range()` call reads raw `fields.get('start_date'/'end_date')`.
    Both parts are structured (list) so this kills a mutant dropping the
    `_cell_text` wrapper at EITHER read."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q3", agency="Fictional Agency Two",
               start_date=["1961"], end_date=["1962"]),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Agency Two"))
    assert len(rows) == 1
    assert rows[0][2] == "1961-1962"


def test_q4c_list_of_dict_journal_name_per_item_list_date_is_coerced():
    """Finding 1's own class one level deeper: a per-item `start_date`/
    `end_date` inside a `journal_name` list-of-dicts record can itself be
    structured (not just the top-level `fields.get('start_date')` reads
    above). Both parts are structured (list) so this kills a mutant dropping
    the `_cell_text` wrapper at EITHER read. Added defensively alongside the
    other dates sites -- not named by the ticket's three call sites, but the
    same defect class in code this ticket already touches."""
    value = [{"name": "Fictional Journal F", "start_date": ["1970"], "end_date": ["1971"]}]
    assert _journal_name_cell_text(value, Q4C) == "Fictional Journal F (1970-1971)"


def test_q3_list_role_is_coerced_end_to_end(tmp_path):
    """Finding 2 (BLOCKER, M1): `_fill_other_service`'s `role = fields.get('role', '')`
    read had no test that would fail if its `_cell_text` wrapper were dropped
    -- mutant M1 survived verify-D-812 with 49 tests passing. Exercises the
    3-column branch's `row.cells[0].text = role`."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q3", agency="Fictional Agency Three",
               role=["Fictional Role Chair", "Fictional Role Member"]),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Agency Three"))
    assert len(rows) == 1
    assert rows[0][0] == "Fictional Role Chair; Fictional Role Member"


def test_q3_list_panel_name_is_coerced_end_to_end(tmp_path):
    """Finding 2 (BLOCKER, M9): `panel_name` had no test that would fail if
    its `_cell_text` wrapper were dropped -- mutant M9 survived verify-D-812.
    `organization`/`committee_name`/`agency`/`journal_name` are all left
    empty so `panel_name` alone becomes the organization cell
    (`_fill_other_service`'s `if not organization: organization = panel_name`
    branch), isolating this coercion from the OR-chain's own."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q3", panel_name=["Fictional Panel A", "Fictional Panel B"]),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Panel A"))
    assert len(rows) == 1
    assert rows[0][1] == "Fictional Panel A; Fictional Panel B"


def test_q1_list_role_is_coerced_end_to_end(tmp_path):
    """Finding 2 (BLOCKER, M12): `_add_extramural_row`'s `role` coercion had
    no test that would fail if its `_cell_text` wrapper were dropped --
    mutant M12 survived verify-D-812 (the existing Q1 test only varied
    `organization`)."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q1", organization="Fictional Org Four",
               role=["Fictional Role A", "Fictional Role B"],
               start_date="1950", end_date="1951"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Org Four"))
    assert len(rows) == 1
    assert rows[0][1] == "Fictional Role A; Fictional Role B"


def test_q2_list_committee_name_survives_router_end_to_end(tmp_path):
    """Finding 3 (MAJOR): `_route_q2_entries` ran `.lower()` directly on raw
    `committee_name`/`role`/`organization` -- a structured `committee_name`
    raised `AttributeError: 'list' object has no attribute 'lower'` there,
    before `_fill_service_boards` (or its own, already-fixed, coercion) ever
    ran. Drives the REAL `_fill_service` entrypoint end to end through
    `generate()` -- unlike `test_q2_structured_committee_name_is_coerced_when_
    called_directly` above, which calls `_fill_service_boards` directly and
    so cannot exercise the router at all."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q2", committee_name=["Fictional Board Delta", "Fictional Board Epsilon"],
               role="Member", start_date="1980", end_date="1981"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Board Delta"))
    assert len(rows) == 1
    assert rows[0][0] == "Fictional Board Delta; Fictional Board Epsilon"


def test_q2_list_role_and_organization_survive_router_and_render_end_to_end(tmp_path):
    """verify-D-812-R2 finding 1 (re-rated BLOCKER): four coercions the PR
    adds had no test that would fail if dropped -- `role` (M14) and
    `organization` (M15) in `_fill_service_boards` (service.py:622-623,
    round-1 code), and `role` (R2) and `organization` (R3) in
    `_route_q2_entries` (service.py:342,344, round-2 code). One entry with
    BOTH fields as lists, driven through the REAL `_fill_service` entrypoint
    via `generate()`, kills all four: if a router coercion is dropped,
    `.lower()` on the raw list raises `AttributeError` before
    `_fill_service_boards` ever runs (the #812 crash class); if a
    `_fill_service_boards` coercion is dropped, the raw list reaches
    `row.cells[n].text =` unjoined (the #660 silent-concatenation class)."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q2", committee_name="Fictional Board Zeta",
               role=["Fictional Role A", "Fictional Role B"],
               organization=["Fictional Org P", "Fictional Org Q"],
               start_date="1960", end_date="1962"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Board Zeta"))
    assert len(rows) == 1
    assert rows[0][0] == "Fictional Board Zeta"
    assert rows[0][1] == "Fictional Role A; Fictional Role B"
    assert rows[0][2] == "Fictional Org P; Fictional Org Q"
    assert rows[0][3] == "1960-1962"


def _rerouted_q2(**fields):
    """A Q2 entry the router sends to `_fill_journal_reviewing`: no
    `journal_name`, and a text that matches `REVIEWER_PATTERNS`."""
    return {"text": "Manuscript reviewer, " + " ".join(str(v) for v in fields.values()),
            "taxonomy_code": "Q2", "element_idx_start": 0,
            "extracted_fields": fields}


def test_rerouted_q2_committee_name_is_not_shadowed_by_organization(tmp_path):
    """#471: a rerouted Q2 entry has no `journal_name`, and the old
    `organization or committee_name` chain rendered only the generic
    organization -- the panel name never reached the docx."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _rerouted_q2(committee_name="Fictional Program Review Panel",
                     organization="Fictional Heart Society",
                     start_date="2011", end_date="2012"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Program Review Panel"))
    assert len(rows) == 1
    assert rows[0][0] == "Fictional Program Review Panel, Fictional Heart Society"


@pytest.mark.parametrize("fields, expected", [
    # one contains the other as whole words -> the longer one alone
    ({"organization": "NIH", "committee_name": "NIH Study Section"}, "NIH Study Section"),
    ({"organization": "NIH Study Section", "committee_name": "nih"}, "NIH Study Section"),
    ({"organization": "Fictional Society", "committee_name": "fictional society"}, "Fictional Society"),
    # substring collisions are NOT containment -> both rendered
    ({"organization": "NIH", "committee_name": "Nihilism Panel"}, "Nihilism Panel, NIH"),
    ({"organization": "NCI", "committee_name": "Clinical Review"}, "Clinical Review, NCI"),
    ({"organization": "AHA", "committee_name": "Ahab Award Panel"}, "Ahab Award Panel, AHA"),
    ({"organization": "APA", "committee_name": "Papal Studies"}, "Papal Studies, APA"),
    ({"organization": "NIH", "committee_name": "NIH-funded Panel"}, "NIH-funded Panel"),
    ({"organization": "NSF.", "committee_name": "CAREER awards"}, "CAREER awards, NSF."),
    ({"organization": "U.S. Army", "committee_name": "Army Research Board"}, "Army Research Board, U.S. Army"),
    ({"organization": "R+D", "committee_name": "R+D Panel"}, "R+D Panel"),
    ({"organization": "NIH\u2013NCI", "committee_name": "Site Visit"}, "Site Visit, NIH\u2013NCI"),
    # one side absent -> unchanged from the old `organization or committee_name`
    ({"organization": "Fictional Society"}, "Fictional Society"),
    ({"committee_name": "Fictional Panel"}, "Fictional Panel"),
    ({"organization": "", "committee_name": "Fictional Panel"}, "Fictional Panel"),
    ({}, ""),
])
def test_reviewing_org_and_committee_text(fields, expected):
    assert _reviewing_org_and_committee_text(fields) == expected


@pytest.mark.parametrize("code", ["Q4B", "Q4C"])
def test_editorial_journal_name_is_not_shadowed_by_organization(tmp_path, code):
    """#471 (web083 shape): on a Q4B/Q4C row a populated `organization` hid
    `journal_name`, the field naming the journal."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry(code, role="Associate Editor",
               organization="Fictional Endosurgery Group",
               journal_name="Fictional Guidelines for Fictional Disease",
               start_date="2015", end_date="2016"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Guidelines for Fictional Disease"))
    assert len(rows) == 1
    assert rows[0][0] == ("Associate Editor, Fictional Guidelines for Fictional Disease, "
                          "Fictional Endosurgery Group")
    assert rows[0][1] == "2015-2016"


@pytest.mark.parametrize("code, fields, expected", [
    # equal after case/punctuation/whitespace folding -> the organization, once
    ("Q4B", {"organization": "Fictional Press", "journal_name": "fictional  press."},
     "Fictional Press"),
    # containment must NOT collapse a journal into its society/publisher (#471 N1)
    ("Q4B", {"organization": "Fictional Press", "journal_name": "Fictional Press Journal"},
     "Fictional Press Journal"),
    ("Q4B", {"journal_name": "Neurology", "organization": "American Academy of Neurology"},
     "Neurology, American Academy of Neurology"),
    ("Q4C", {"journal_name": "Cell", "organization": "Cell Press"}, "Cell, Cell Press"),
    ("Q4C", {"journal_name": "Pediatrics", "organization": "American Academy of Pediatrics"},
     "Pediatrics, American Academy of Pediatrics"),
    ("Q4B", {"journal_name": "Science",
             "organization": "American Association for the Advancement of Science"},
     "Science, American Association for the Advancement of Science"),
    # journal contains the org -> journal alone, never the reverse (re-verify)
    ("Q4B", {"organization": "Nature",
             "journal_name": [{"name": "Nature", "start_date": "2003", "end_date": "2004"}]},
     "Nature (2003-2004)"),
    ("Q4B", {"organization": "Nature",
             "journal_name": [{"name": "Science", "start_date": "2001", "end_date": "2002"},
                              {"name": "Nature", "start_date": "2003", "end_date": "2004"}]},
     "Science (2001-2002); Nature (2003-2004)"),
    ("Q4C", {"journal_name": "Journal of the American Heart Association",
             "organization": "American Heart Association"},
     "Journal of the American Heart Association"),
    ("Q4C", {"journal_name": "JAMA Network Open", "organization": "JAMA"}, "JAMA Network Open"),
    ("Q4C", {"journal_name": "The Lancet", "organization": "Lancet"}, "The Lancet"),
    ("Q4C", {"journal_name": "Lancet", "organization": "The Lancet"}, "Lancet"),
    ("Q4C", {"journal_name": "Nature", "organization": "NATURE"}, "NATURE"),
    # a date suffix on a list-of-records journal is not part of its name
    ("Q4B", {"organization": "2004",
             "journal_name": [{"name": "Nature", "start_date": "2003", "end_date": "2004"}]},
     "Nature (2003-2004), 2004"),
    # near-misses: org merely a prefix/substring of a journal word, or "The" alone
    ("Q4B", {"journal_name": "JAMA", "organization": "JAM"}, "JAMA, JAM"),
    ("Q4B", {"journal_name": "Natural History", "organization": "Nature"}, "Natural History, Nature"),
    ("Q4B", {"journal_name": "Annals of Thermodynamics", "organization": "The"},
     "Annals of Thermodynamics, The"),
    ("Q4B", {"journal_name": [{"name": "Nature", "start_date": "2003", "end_date": "2004"}],
             "organization": "Nat"},
     "Nature (2003-2004), Nat"),
    # whitespace-only / falsy sides count as absent (N2, N3)
    ("Q4B", {"organization": "   ", "journal_name": "Fictional Annals"}, "Fictional Annals"),
    ("Q4B", {"organization": "Fictional Society", "journal_name": 0}, "Fictional Society"),
    ("Q4B", {"organization": "Fictional Society", "journal_name": []}, "Fictional Society"),
    ("Q4C", {"organization": "NIH", "journal_name": "Nihilism Review"}, "Nihilism Review, NIH"),
    ("Q4C", {"organization": "AAP", "journal_name": "Pediatric Papers"}, "Pediatric Papers, AAP"),
    ("Q4B", {"organization": "BMJ.", "journal_name": "BMJ Open"}, "BMJ Open, BMJ."),
    ("Q4B", {"organization": "Wiley\u2013Blackwell", "journal_name": "Fictional Annals"},
     "Fictional Annals, Wiley\u2013Blackwell"),
    ("Q4B", {"organization": "Fictional Society"}, "Fictional Society"),
    ("Q4B", {"journal_name": "Fictional Annals"}, "Fictional Annals"),
    ("Q4B", {"committee_name": "Fictional Panel", "journal_name": "Fictional Annals"},
     "Fictional Annals, Fictional Panel"),
    # non-editorial codes keep the old organization-wins chain
    ("Q4", {"organization": "Fictional Society", "journal_name": "Fictional Annals"},
     "Fictional Society"),
    ("Q3", {"agency": "Fictional Agency", "journal_name": "Fictional Annals"},
     "Fictional Agency"),
    ("Q4A", {"organization": "Fictional Society", "journal_name": "Fictional Annals"},
     "Fictional Society"),
])
def test_other_service_organization_text_editorial_join(code, fields, expected):
    assert _other_service_organization_text(fields, code) == expected


def test_journal_names_contain_empty_org_never_matches():
    assert _journal_names_contain("Fictional Annals", "") is False
    # an empty needle matches between two non-word chars -- must be guarded
    assert _journal_names_contain("Fictional - Annals", "") is False
    assert _journal_names_contain("Fictional - Annals", "   ") is False
    assert _journal_names_contain("Fictional Annals", "  ") is False
    assert _journal_names_contain("Fictional Annals", "The ") is False


def test_join_names_is_word_bounded_and_strips():
    assert _join_names("Ahab Panel", "AHA", collapse_contained=True) == "Ahab Panel, AHA"
    assert _join_names("Fictional Panel", "", collapse_contained=True) == "Fictional Panel"
    assert _join_names("", "", collapse_contained=True) == ""
    assert _join_names("Council", "   ", collapse_contained=True) == "Council"
    assert _join_names("  ", "Council", collapse_contained=False) == "Council"


@pytest.mark.parametrize("fields, expected", [
    # N2: whitespace-only side is absent, no trailing ", "
    ({"committee_name": "Council", "organization": "   "}, "Council"),
    ({"committee_name": "\t", "organization": "Fictional Society"}, "Fictional Society"),
    # N3: falsy non-string counts as absent, matching the old `or` chain
    ({"organization": True, "committee_name": 0}, "True"),
    ({"organization": 0, "committee_name": "Fictional Panel"}, "Fictional Panel"),
    ({"organization": [], "committee_name": "Fictional Panel"}, "Fictional Panel"),
    ({"organization": "Fictional Society", "committee_name": {}}, "Fictional Society"),
])
def test_reviewing_org_and_committee_text_blank_and_falsy(fields, expected):
    assert _reviewing_org_and_committee_text(fields) == expected


def test_rerouted_q2_with_only_blank_org_and_committee_falls_back_to_raw_text(tmp_path):
    """Whitespace-only organization AND committee_name are absent, exactly
    like missing fields: the row is rebuilt from the entry's raw text. On dev
    the blank organization won the `or` chain and the row was silently
    skipped, so this is a deliberate improvement (a row with real text is
    rendered, not dropped), pinned here."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        {"text": "Ad hoc reviewer, Fictional Raw Text Journal",
         "taxonomy_code": "Q2", "element_idx_start": 0,
         "extracted_fields": {"organization": "   ", "committee_name": " "}},
    ]
    doc = _render(tmp_path, entries)
    assert len(list(_rows_containing(doc, "Fictional Raw Text Journal"))) == 1


def test_two_column_dedupe_never_drops_the_journal_or_role(tmp_path):
    """The two-column other-service layout skips `organization` when
    `role[:20]` occurs in it. The joined `<journal>, <org>` text now feeds
    that check, so a role phrase sitting inside the journal title must not
    swallow the org, and the journal must stay visible. Renders end to end;
    `role` is always kept, so the assertion is that journal and org survive."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q4B", role="Associate Editor",
               organization="Fictional Society",
               journal_name="Fictional Journal of Associate Editor Studies",
               start_date="2015", end_date="2016"),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Journal of Associate Editor Studies"))
    assert len(rows) == 1
    assert "Fictional Society" in rows[0][0]
    assert rows[0][0].startswith("Associate Editor")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


# ---------------------------------------------------------------------------
# #946: a start-only Q2/Q3 row is one year unless the source leaves it open.
# The entry's own text reaches `format_date_range` from both fillers; Q1 and
# Q4D are not point-in-time codes and keep reading a start-only row as
# ongoing.
# ---------------------------------------------------------------------------

def _with_text(entry, text):
    entry["text"] = text
    return entry


@pytest.mark.parametrize("text, expected", [
    ("2019\tMember, Fictional Board Delta", "2019"),
    ("2019-\tMember, Fictional Board Delta", "2019-Present"),
])
def test_q2_start_only_row_reads_its_own_source_text(text, expected):
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._fill_service_boards([_with_text(_entry(
        "Q2", committee_name="Fictional Board Delta", role="Member",
        start_date="2019", end_date=""), text)])
    rows = list(_rows_containing(gen.doc, "Fictional Board Delta"))
    assert len(rows) == 1
    assert rows[0][3] == expected


@pytest.mark.parametrize("text, expected", [
    ("2019 Fictional Agency Three study section", "2019"),
    ("Fictional Agency Three study section (2019-", "2019-Present"),
])
def test_q3_start_only_row_reads_its_own_source_text_end_to_end(tmp_path, text, expected):
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _with_text(_entry("Q3", agency="Fictional Agency Three",
                          start_date="2019", end_date=""), text),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Agency Three"))
    assert len(rows) == 1
    assert rows[0][2] == expected


@pytest.mark.parametrize("text, expected", [
    ("2019 President, Fictional Society Four", "2019"),
    ("2019- President, Fictional Society Four", "2019-Present"),
])
def test_q1_start_only_row_reads_its_own_source_text_end_to_end(tmp_path, text, expected):
    """Class 13 (2026-10-02): a one-year chair read "2019-Present"."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _with_text(_entry("Q1", organization="Fictional Society Four", role="President",
                          start_date="2019", end_date=""), text),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Society Four"))
    assert len(rows) == 1
    assert rows[0][-1] == expected


@pytest.mark.parametrize("text, expected", [
    ("Reviewer, Fictional Journal Five, 2018", "2018"),
    ("Reviewer, Fictional Journal Five, 2018-", "2018-Present"),
])
def test_q4d_start_only_row_reads_its_own_source_text_end_to_end(tmp_path, text, expected):
    """Class 13: a one-time journal review read "2018-Present"."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _with_text(_entry("Q4D", organization="Fictional Journal Five",
                          start_date="2018", end_date=""), text),
    ]
    doc = _render(tmp_path, entries)
    rows = list(_rows_containing(doc, "Fictional Journal Five"))
    assert len(rows) == 1
    assert rows[0][1] == expected


# ---------------------------------------------------------------------------
# Part 5 (#983): the raw-text fallback cells are not cut at 100/150 characters.
# One row per fallback site of `service.py`: `_fill_service_boards` (Q2),
# `_fill_extramural_leadership` (Q1, with and without a role),
# `_fill_journal_reviewing` (Q4D) and `_fill_other_service` (Q3, Q4A, Q4C).
# ---------------------------------------------------------------------------

_LONG_RAW = ("Zorblax Trustee Council on Ferrous Metallurgy and Applied Kite Science "
             "and its Standing Subcommittee on Ceremonial Bunting Standards and Review "
             "of Historical Pennant Practice")


@pytest.mark.parametrize("code, fields, cell", [
    ("Q1", {}, 0),
    ("Q1", {"role": "Treasurer"}, 0),
    ("Q2", {}, 0),
    ("Q3", {}, 1),
    ("Q4A", {}, 0),
    ("Q4C", {}, 0),
    ("Q4D", {}, 0),
])
def test_raw_text_fallback_cell_is_the_whole_text(tmp_path, code, fields, cell):
    assert len(_LONG_RAW) > 150
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        {"text": _LONG_RAW, "taxonomy_code": code, "element_idx_start": 1,
         "extracted_fields": fields},
    ]
    rows = list(_rows_containing(_render(tmp_path, entries), "Zorblax"))
    assert len(rows) == 1
    assert rows[0][cell].strip() == _LONG_RAW


# ---------------------------------------------------------------------------
# Part 6 (#946): a Q1 row whose stage-4 fields name no organization no longer
# prints the whole raw entry line in the Organization cell.
# ---------------------------------------------------------------------------

def _q1_entry(text, **fields):
    return {"text": text, "taxonomy_code": "Q1", "element_idx_start": 1,
            "extracted_fields": fields}


def _q1_row(tmp_path, entry, needle):
    entries = [_entry("A", name="Jane Q. Public, MD"), entry]
    rows = list(_rows_containing(_render(tmp_path, entries), needle))
    assert len(rows) == 1
    return rows[0]


def test_q1_missing_organization_is_the_text_left_after_role_and_dates(tmp_path):
    row = _q1_row(
        tmp_path,
        _q1_entry("2022-present Fictional Gazette WoW\tSection Editor, Widgets",
                  role="Section Editor, Widgets", start_date="2022", end_date="present"),
        "Fictional Gazette")
    assert row == ["Fictional Gazette WoW", "Section Editor, Widgets", "2022-Present"]


def test_q1_sub_bullet_glyph_is_not_rendered_as_the_organization(tmp_path):
    """#1584 (SXPHOG-02 shape): the stage-2 line carries a Courier "o" part
    and stage 4 left the organization null; the cell stays blank."""
    row = _q1_row(
        tmp_path,
        _q1_entry("Fictional Board Secretary\tJuly 2020 \u2013 August 2021\to",
                  role="Fictional Board Secretary", start_date="2020-07",
                  end_date="2021-08"),
        "Fictional Board Secretary")
    assert row[0] == ""


def test_q1_role_that_is_the_whole_line_leaves_organization_blank(tmp_path):
    row = _q1_row(
        tmp_path,
        _q1_entry("2005-present Fictional Symposium Committee Chair",
                  role="Fictional Symposium Committee Chair",
                  start_date="2005", end_date="present"),
        "Fictional Symposium")
    assert row == ["", "Fictional Symposium Committee Chair", "2005-Present"]


def test_q1_year_the_dates_cell_does_not_show_stays_in_organization(tmp_path):
    row = _q1_row(
        tmp_path,
        _q1_entry("Board of Directors, Fictional Society\t\t2011-2013\tSecretary",
                  role="Secretary"),
        "Fictional Society")
    assert row[0] == "Board of Directors, Fictional Society, 2011-2013"
    assert row[1] == "Secretary"


@pytest.mark.parametrize("alias", ["journal_name", "program_name"])
def test_q1_rerouted_entry_names_its_organization_by_the_original_schema(tmp_path, alias):
    """A Q4B/K3 entry moved to Q1 keeps `journal_name`/`program_name`."""
    # The field's value differs from what the entry text would give, so the
    # test tells a row that read the field from one that read the text.
    row = _q1_row(
        tmp_path,
        _q1_entry("2022-present Gazette\tSection Editor",
                  role="Section Editor", start_date="2022", end_date="present",
                  **{alias: "Fictional Gazette WoW"}),
        "Fictional Gazette")
    assert row == ["Fictional Gazette WoW", "Section Editor", "2022-Present"]


@pytest.mark.parametrize("empty", ["", None])
def test_q1_empty_organization_falls_through_to_a_filled_alias(tmp_path, empty):
    """An empty `organization` does not shadow a filled alias field."""
    row = _q1_row(
        tmp_path,
        _q1_entry("2022-present Gazette\tSection Editor", organization=empty,
                  journal_name="Fictional Gazette WoW", role="Section Editor",
                  start_date="2022", end_date="present"),
        "Fictional Gazette")
    assert row[0] == "Fictional Gazette WoW"


def test_q1_organization_field_wins_over_the_aliases(tmp_path):
    row = _q1_row(
        tmp_path,
        _q1_entry("x", organization="Fictional Org Five", journal_name="Fictional Gazette",
                  role="Treasurer"),
        "Fictional Org Five")
    assert row[0] == "Fictional Org Five"


@pytest.mark.parametrize("text, role, start, end, expected", [
    # A role word inside a longer word is not removed.
    ("Chairman Fictional Society", "Chair", None, None, "Chairman Fictional Society"),
    # Two roles separated by ';' are each removed, in any order.
    ("Awards Committee Chair\tFictional Society\tResearch Chair",
     "Research Chair; Awards Committee Chair", None, None, "Fictional Society"),
    # Punctuation and spacing between the role's words may differ from the field.
    ("1993-1996 Co-founder.  Charter Member", "Co-founder, Charter Member", "1993", "1996", ""),
    # Only a range whose every year the fields carry is dropped.
    ("Fictional Society 2001-2004 Treasurer", "Treasurer", "2001", None,
     "Fictional Society 2001-2004"),
    ("2001- Fictional Society Treasurer", "Treasurer", "2001", None, "Fictional Society"),
    # A range with no end ("2001-") goes whole, even inside the line.
    ("Fictional 2001- Society Treasurer", "Treasurer", "2001", None, "Fictional Society"),
    # A lone year removed mid-line leaves no double space behind.
    ("Fictional 2001 Society Treasurer", "Treasurer", "2001", None, "Fictional Society"),
    # Punctuation the removal leaves at the edges of a segment is trimmed.
    ("Fictional Society, Treasurer.", "Treasurer", None, None, "Fictional Society"),
    # The role is removed whatever its case in the entry text.
    ("Fictional Society PRESIDENT", "President", None, None, "Fictional Society"),
    # No role, no dates, no separators: the text is returned as is.
    ("Fictional Society", "", None, None, "Fictional Society"),
    (None, "Treasurer", None, None, ""),
    # A structured role is no text to subtract: the entry text stands as it is.
    ("2001- Fictional Society\tSecretary", [{"role": "Secretary"}], "2001", None,
     "2001- Fictional Society\tSecretary"),
    # #1437 (KHXOUF 1264 shape): the years go to the Dates cell and the months
    # around them are no organization -- not "September September".
    ("Chair, Fictional Committee\tSeptember 1999 \u2013 September 2001",
     "Chair, Fictional Committee", "1999-09", "2001-09", ""),
    ("Fictional Society, Treasurer, Jan 2001 - Present", "Treasurer", "2001", None,
     "Fictional Society"),
    # A month inside a name is part of the name.
    ("March of Fictional Dimes\tTreasurer", "Treasurer", None, None,
     "March of Fictional Dimes"),
    # #1437: the connective the role was attached by goes with it.
    ("President of the Fictional Society", "President", None, None, "Fictional Society"),
    ("Fictional Society Board of\tDirector", "Director", None, None,
     "Fictional Society Board"),
    # A leading "The" with no connective before it is the name's own.
    ("The Fictional Society\tTreasurer", "Treasurer", None, None, "The Fictional Society"),
    # A year the Dates cell does not show is not a month: it stays.
    ("Fictional Society\t1995\tTreasurer", "Treasurer", "2001", None,
     "Fictional Society, 1995"),
    # A century-less end year goes with its range (#665): taking "1992" alone
    # left "93" behind as the whole Organization cell.
    ("1992-93 Vice-President", "Vice-President", "1992", "1993", ""),
    # #1584 (SXPHOG-02 shape): a sub-bullet glyph glued to the line as its own
    # part is no organization, as Word's Courier "o" or as the converter's "◦".
    ("Secretary\tJuly 2020 \u2013 August 2021\to", "Secretary", "2020-07", "2021-08", ""),
    ("o\tSecretary\t2020", "Secretary", "2020", None, ""),
    ("Fictional Society\t\u25e6\tTreasurer", "Treasurer", None, None, "Fictional Society"),
    ("Fictional Society, \u2022 Treasurer", "Treasurer", None, None, "Fictional Society"),
    ("Fictional Society\tx\tTreasurer", "Treasurer", None, None, "Fictional Society"),
    ("Fictional Society\t\u25e6\u25e6\tTreasurer", "Treasurer", None, None, "Fictional Society"),
    ("Fictional Society\tUn\tTreasurer", "Treasurer", None, None, "Fictional Society"),
    # A two-capital acronym, or a short name with a digit, can name one.
    ("UN\tTreasurer", "Treasurer", None, None, "UN"),
    ("3M\tTreasurer", "Treasurer", None, None, "3M"),
    ("Fictional Society, NY\tTreasurer", "Treasurer", None, None, "Fictional Society, NY"),
    # A short year the Dates cell does not show stays (it is text the row
    # would otherwise lose); so do three characters.
    ("Fictional Society, 2019, 21, 23\tTreasurer", "Treasurer", "2019", None,
     "Fictional Society, 21, 23"),
    ("Fictional Society\tAbc\tTreasurer", "Treasurer", None, None, "Fictional Society, Abc"),
])
def test_organization_left_in_text(text, role, start, end, expected):
    assert _organization_left_in_text(text, role, start, end) == expected


@pytest.mark.parametrize("text, spans", [
    ("1992-93 Vice-President", ["1992-93"]),
    ("2001-2004 Treasurer", ["2001-2004"]),
    # A "12" followed by a slash is a month, not a century-less end year:
    # "2013-12" would split the month/year range down the middle (#665).
    ("President-Elect 4/2013-12/2014", ["2013", "2014"]),
])
def test_date_span_reads_century_less_end_years_but_not_months(text, spans):
    assert [m.group() for m in _DATE_SPAN.finditer(text)] == spans


def _q2_role_cell(**entry_keys):
    """Render one role-less Q2 entry through `_fill_service_boards` and return
    its Role cell."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    entry = _entry("Q2", organization="Fictional Clinic Network", start_date="2014")
    entry.update(entry_keys)
    gen._fill_service_boards([entry])
    rows = list(_rows_containing(gen.doc, "Fictional Clinic Network"))
    assert len(rows) == 1
    return rows[0][1]


def test_q2_without_a_role_is_not_made_a_member_under_a_non_committee_heading():
    """EBYSBC CXRYCF-05 / #1254 point 3: consulting engagements listed under a
    program heading rendered as committee memberships."""
    assert _q2_role_cell(hierarchy=["Fictional Program Consultation"]) == ""


def test_q2_without_a_role_or_a_heading_leaves_the_role_blank():
    assert _q2_role_cell() == ""


@pytest.mark.parametrize("heading", [
    "National Committees", "Advisory Boards", "Fictional Council", "COMMITTEE SERVICE"])
def test_q2_without_a_role_under_a_committee_heading_defaults_to_member(heading):
    assert _q2_role_cell(hierarchy=["Professional Service", heading]) == "Member"


def test_q2_extracted_role_is_kept_under_any_heading():
    assert _q2_role_cell(hierarchy=["Fictional Program Consultation"],
                         extracted_fields={"organization": "Fictional Clinic Network",
                                           "role": "Consultant"}) == "Consultant"


def test_q2_without_a_role_whose_own_line_names_a_committee_defaults_to_member():
    """A committee listed under a generic heading is still a membership."""
    assert _q2_role_cell(hierarchy=["Professional Service"],
                         text="Fictional Clinic Network Research Committee 2014") == "Member"


def test_q2_further_span_follows_the_first(tmp_path):
    """EBYSBC E22 (#1245): a second board term under `additional_dates`."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._fill_service_boards([_entry(
        "Q2", committee_name="Fictional Board Delta", role="Member",
        start_date="2001", end_date="2004", additional_dates="2009")])
    rows = list(_rows_containing(gen.doc, "Fictional Board Delta"))
    assert len(rows) == 1
    assert rows[0][3] == "2001-2004, 2009"


def test_q1_further_span_follows_the_first(tmp_path):
    """EBYSBC E22 (#1245): a second officer term under `additional_periods`."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q1", organization="Fictional Org Five", role="Fictional Treasurer",
               start_date="2001", end_date="2003",
               additional_periods=[{"start_date": "2007", "end_date": "2009"}]),
    ]
    rows = list(_rows_containing(_render(tmp_path, entries), "Fictional Org Five"))
    assert len(rows) == 1
    assert rows[0][2] == "2001-2003, 2007-2009"


@pytest.mark.parametrize("code, fields, cell", [
    ("Q3", {"agency": "Fictional Agency Nine"}, 2),
    ("Q4B", {"journal_name": "Fictional Agency Nine Review", "role": "Associate Editor"}, 1),
    ("Q4C", {"journal_name": "Fictional Agency Nine Journal", "role": "Editorial Board Member"}, 1),
    ("Q4D", {"organization": "Fictional Agency Nine Letters"}, 1),
])
@pytest.mark.parametrize("dates, listed, shown", [
    # The range is only the min-max of the listed years: they replace it.
    (("2003", "2013"), ["2003", "2007", "2013"], "2003, 2007, 2013"),
    # The range is one listed span: the others follow it.
    (("1990", "1995"), ["2001", "2004-2006"], "1990-1995, 2001, 2004-2006"),
])
def test_a_q3_to_q4d_row_shows_its_further_spans(tmp_path, code, fields, cell, dates, listed, shown):
    """#1245 (MQJAVH 294): stage 4's spans under `additional_dates` reach the
    Q3, Q4B, Q4C and Q4D date cells, as they reach Q1's and Q2's; those
    cells read none before."""
    entries = [_entry("A", name="Jane Q. Public, MD"),
               _entry(code, start_date=dates[0], end_date=dates[1], additional_dates=listed,
                      **fields)]
    rows = list(_rows_containing(_render(tmp_path, entries), "Fictional Agency Nine"))
    assert len(rows) == 1
    assert rows[0][cell] == shown
# --- EBYSBC E14 (ZGBCIT-07): Q4B `section` had no slot ------------------------

def test_q4b_section_follows_the_journal():
    fields = {"role": "Guest Editor", "journal_name": "Fictional Widget Letters",
              "section": "Special Issue on Gadget Repair"}
    assert _other_service_organization_text(fields, "Q4B") == (
        "Fictional Widget Letters - Special Issue on Gadget Repair")


def test_q4b_section_the_cell_already_holds_is_not_repeated():
    fields = {"journal_name": "Fictional Widget Letters: Gadget Section",
              "section": "gadget section"}
    assert _other_service_organization_text(fields, "Q4B") == (
        "Fictional Widget Letters: Gadget Section")


def test_q4b_section_alone_fills_an_empty_cell():
    assert _other_service_organization_text({"section": "Gadget Section"}, "Q4B") == "Gadget Section"


@pytest.mark.parametrize("code", ["Q4C", "Q4", "Q2", "Q3"])
def test_section_is_read_only_on_q4b(code):
    fields = {"journal_name": "Fictional Widget Letters", "organization": "",
              "section": "Gadget Section"}
    assert "Gadget Section" not in _other_service_organization_text(fields, code)


def test_q4b_section_reaches_the_editorial_board_row(tmp_path):
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q4B", role="Guest Co-Editor", journal_name="Fictional Widget Letters",
               section="Special Issue on Gadget Repair", start_date="2021"),
    ]
    rows = list(_rows_containing(_render(tmp_path, entries), "Fictional Widget Letters"))
    assert len(rows) == 1
    assert rows[0][0] == ("Guest Co-Editor, Fictional Widget Letters - "
                          "Special Issue on Gadget Repair")


@pytest.mark.parametrize("code, role, text, cell", [
    # Stage 4's role first; Q4C's schema has none, so it is off-schema there.
    ("Q4C", "Section Editor", "Associate Editor, Fictional Widget Letters", "Section Editor"),
    # Else a role its line writes between pipes.
    ("Q4B", None, "2019 | Deputy Editor | Fictional Widget Letters", "Deputy Editor"),
    ("Q4C", None, "2019 | Editorial Board Member | Fictional Widget Letters", "Editorial Board Member"),
    # Else the writer's line roles, as written.
    ("Q4C", None, "Guest Editor for a Fictional Widget Letters issue", "Guest Editor"),
    # Any other wording names none, lower-case board phrasings included.
    ("Q4C", None, "Editorial board member, Fictional Widget Letters", ""),
    ("Q4C", None, "Member, Editorial Advisory Board, Fictional Widget Letters", ""),
    # Only an editorial board row reads a role from its line.
    ("Q4A", None, "2019 | Associate Editor | Fictional Widget Letters", ""),
], ids=["stage4", "cell", "cell_board_member", "line_role", "lower_case_board", "advisory", "editor_row"])
def test_an_editorial_board_rows_role_cell_is_the_shared_reader(tmp_path, code, role, text, cell):
    """The Other Service writer reads an editorial board row's role through
    `supplementary.editorial_board_role`, which the #1205 sub-point pass
    counts as printed. The cell is what the writer's inline reading gave."""
    fields = {"journal_name": "Fictional Widget Letters", "start_date": "2019",
              **({"role": role} if role else {})}
    entries = [_entry("A", name="Jane Q. Public, MD"), dict(_entry(code, **fields), text=text)]
    rows = list(_rows_containing(_render(tmp_path, entries), "Fictional Widget Letters"))
    assert len(rows) == 1
    assert rows[0][0] == (f"{cell}, Fictional Widget Letters" if cell else "Fictional Widget Letters")


def test_an_editorial_board_rows_dedupe_check_reads_the_organization_chain(tmp_path):
    """#471: a role phrase inside the journal's title must not drop the
    journal from the cell. The two-column check reads the organization chain
    alone, `committee_name` included (`OTHER_SERVICE_ORGANIZATION_FIELDS`)."""
    entries = [
        _entry("A", name="Jane Q. Public, MD"),
        _entry("Q4B", role="Associate Editor", journal_name="Associate Editor Studies Quarterly",
               committee_name="Fictional Panel", start_date="2019"),
    ]
    rows = list(_rows_containing(_render(tmp_path, entries), "Fictional Panel"))
    assert len(rows) == 1
    assert rows[0][0] == "Associate Editor, Associate Editor Studies Quarterly, Fictional Panel"


# #1445 (EOAHMI recheck): the records of a stage-4 records list fan out into
# one row each, and the last carries the parent's whole line. A cell its
# fields leave empty fell back to that line, so it printed the other records.

def _split_entry(code, records, text):
    from unified_pipeline.stage4.schemas import STAGE4_RECORDS_KEY
    return {"text": text, "taxonomy_code": code, "element_idx_start": 3,
            "extracted_fields": {**records[-1], STAGE4_RECORDS_KEY: records}}


def test_q1_split_record_organization_is_its_own_line_not_every_record(tmp_path):
    """DUTAVD 82: the last term's Organization cell read the earlier terms."""
    records = [{"role": "Zqhistorian", "organization": None, "start_date": s, "end_date": e}
               for s, e in (("1992", "1993"), ("1994", "1996"), ("1997", "1998"))]
    doc = _render(tmp_path, [_entry("A", name="Jane Q. Public, MD"), _split_entry(
        "Q1", records, "Zqhistorian, 1992-1993, 1994-1996, 1997-1998")])
    assert sorted(_rows_containing(doc, "Zqhistorian")) == [
        ["", "Zqhistorian", "1992-1993"], ["", "Zqhistorian", "1994-1996"],
        ["", "Zqhistorian", "1997-1998"]]


def test_q2_split_record_committee_is_what_its_line_holds_beyond_role_and_dates(tmp_path):
    """DUTAVD 79: the Committee cell printed the whole line, or a record's
    built line with its role and years in it."""
    records = [{"committee_name": None, "role": "Zqcouncil Member", "organization": None,
                "start_date": s, "end_date": e} for s, e in (("1981", "1981"), ("1990", "1994"))]
    doc = _render(tmp_path, [_entry("A", name="Jane Q. Public, MD"), _split_entry(
        "Q2", records, "Zqcouncil Member, 1981, 1990-1994")])
    assert sorted(_rows_containing(doc, "Zqcouncil")) == [
        ["", "Zqcouncil Member", "", "1981"], ["", "Zqcouncil Member", "", "1990-1994"]]


def test_q2_unsplit_entry_falls_back_to_its_text_less_the_role_and_dates_at_its_ends(tmp_path):
    """#1346: the Committee cell printed the whole line beside the Role and
    Dates cells that already showed its role and years."""
    entry = _entry("Q2", role="Zqcouncil Member", start_date="1990", end_date="1994")
    entry["text"] = "Zqcouncil Member, Ashby Society 1990-1994"
    doc = _render(tmp_path, [_entry("A", name="Jane Q. Public, MD"), entry])
    assert list(_rows_containing(doc, "Zqcouncil")) == [
        ["Ashby Society", "Zqcouncil Member", "", "1990-1994"]]


def _q2_row(text, **fields):
    """Render one Q2 entry with `text` through `_fill_service_boards` and
    return the row holding its Role cell."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    entry = _entry("Q2", **fields)
    entry["text"] = text
    gen._fill_service_boards([entry])
    rows = list(_rows_containing(gen.doc, fields["role"]))
    assert len(rows) == 1
    return rows[0]


def test_q2_line_of_only_role_and_dates_leaves_the_committee_cell_blank():
    """YYVITM 353 (#1346): 'Elected Board Member December 2019 - April 2021'
    printed whole in Name of Committee beside the role and 2019-2021."""
    row = _q2_row("Zqboard Member December 2019 - April 2021", committee_name=None,
                  role="Zqboard Member", organization=None,
                  start_date="2019-12", end_date="2021-04")
    assert row == ["", "Zqboard Member", "", "2019-2021"]


def test_q2_line_holding_more_than_one_records_dates_still_renders_whole():
    """A year left once the edges are gone means the line carries another
    record's dates; taking only the shown one would leave that one undated."""
    text = "Zqcouncil Member, 1981, 1990-1994"
    row = _q2_row(text, committee_name=None, role="Zqcouncil Member",
                  organization=None, start_date="1990", end_date="1994")
    assert row[0] == text


def test_q2_role_inside_a_phrase_is_not_taken_out():
    """Only a role standing as its own segment at the start goes: in
    'Member of the ...' the role word is part of the name."""
    row = _q2_row("Zqmember of the Ashby Steering Group", committee_name=None,
                  role="Zqmember", organization=None)
    assert row[0] == "Zqmember of the Ashby Steering Group"


def test_q2_topic_renders_as_the_committee_when_committee_name_is_null():
    """VYICGW 131 (#1346): stage 4 filed the quoted session title under an
    off-schema `topic`; the row showed the organization as its Committee and
    the title nowhere."""
    row = _q2_row("2015: Ashby Legislature: 'Advancing Zqwidget Care'.",
                  committee_name=None, role="Zqspeaker", organization="Ashby Legislature",
                  topic="Advancing Zqwidget Care", start_date="2015", end_date="2015")
    assert row == ["Advancing Zqwidget Care", "Zqspeaker", "Ashby Legislature", "2015"]


def test_q2_committee_name_wins_over_topic():
    """Blast radius (#1346): a row with a `committee_name` renders exactly as
    before, whatever else stage 4 filed."""
    row = _q2_row("Zqchair, Ashby Panel 2015", committee_name="Ashby Panel",
                  role="Zqchair", organization=None, topic="Zqwidget repair",
                  start_date="2015")
    assert row == ["Ashby Panel", "Zqchair", "", "2015"]


@pytest.mark.parametrize("text, role, start, end, expected", [
    # Nothing at the edges to take: the line is returned exactly as given,
    # its closing stop included.
    ("Zqsociety Steering Group.", "Advisor", "2018", None, "Zqsociety Steering Group."),
    # A parenthesis holding only the shown dates goes with them.
    ("Zqsociety Advisor (2018-2020)", "Advisor", "2018", "2020", "Zqsociety"),
    # "2/09-2012" is a range the grammar cannot read; its "2012" is not a date
    # standing apart, so the line keeps its year and stays whole.
    ("Zqsociety, IL 2/09-2012", None, "2012", None, "Zqsociety, IL 2/09-2012"),
    # Each of a ';'-joined role's parts is a role the Role cell shows.
    ("Zqsociety Treasurer \u2014 2019", "Advisor; Treasurer", "2019", None, "Zqsociety"),
    # Taking the role exposes a date at the new edge, which goes too.
    ("Zqsociety, 2018, Advisor", "Advisor", "2018", None, "Zqsociety"),
    # Numeric months, an open "now" end and "to" between two years.
    ("Zqsociety Advisor 09/2009 - 06/2012", "Advisor", "2009-09", "2012-06", "Zqsociety"),
    ("Zqsociety Advisor 2019- now", "Advisor", "2019", "present", "Zqsociety"),
    ("Zqsociety Advisor 2001 to 2014", "Advisor", "2001", "2014", "Zqsociety"),
    # The role's words, whatever punctuation the line puts between them.
    ("Zqsociety Co-Chair 2015", "Co Chair", "2015", None, "Zqsociety"),
    # A date a word leads into ends a sentence: the sentence stays whole
    # (AQCLHS 88 shape), as does a "since" line.
    ("Zqdirector, I helped Zqcollege earn reaccreditation by the Zqcouncil (ZQEP) in 2021.",
     "Zqdirector", "2021", None,
     "Zqdirector, I helped Zqcollege earn reaccreditation by the Zqcouncil (ZQEP) in 2021."),
    ("Zqsociety Member since 2015", "Member", "2015", None, "Zqsociety Member since 2015"),
    # Only a whole word leads in: "Toronto" ends in "to" but is a place.
    ("Zqsociety, Toronto 2015", None, "2015", None, "Zqsociety, Toronto"),
    # A leading role before a parenthesis stays: taking it left the
    # parenthesis alone as the cell (REOYVH 218 shape).
    ("1997-2000 Zqtutor (Organic Zqchem, Physical Zqchem)", "Zqtutor", "1997", "2000",
     "Zqtutor (Organic Zqchem, Physical Zqchem)"),
    # A role is cut only as a whole word: "Chair" ends "Wheelchair".
    ("Fictional Wheelchair", "Chair", "2019", "2020", "Fictional Wheelchair"),
])
def test_line_without_shown_role_and_dates(text, role, start, end, expected):
    """#1346: what a P or Q2 row's fallback line holds beyond the role and
    dates at its ends."""
    assert _line_without_shown_role_and_dates(text, role, start, end) == expected


@pytest.mark.parametrize("text, start, end, expected", [
    # #1577: a credential's number is no other record's date, so the line keeps it.
    ("2031- Example State Fluoroscopy Operator (XX000000)", "2031", "present",
     "Example State Fluoroscopy Operator (XX000000)"),
    ("1980   M(ASCP), Example Technologist, certificate #X000000", "1980", None,
     "M(ASCP), Example Technologist, certificate #X000000"),
    ("Example Coach certificate, 2031-2033", "2031", "2033", "Example Coach certificate"),
    # A date the Dates cell does not show stays.
    ("2030 Example Coach certificate", "2031", None, "2030 Example Coach certificate"),
    # A line that is only its dates is kept whole.
    ("2031 | 2033", "2031", "2033", "2031 | 2033"),
    ("Example Coach certificate", None, None, "Example Coach certificate"),
    # A missing text is an empty cell, as `_cell_text` reads it.
    (None, "2031", None, ""),
])
def test_line_without_edge_dates(text, start, end, expected):
    assert line_without_edge_dates(text, start, end) == expected


@pytest.mark.parametrize("text, headings", [
    ("Zqclinic\tFront Desk Volunteer 2031", ["Community Service"]),
    ("2031 Zqsociety advocacy visits, Zqagency", ["Outreach"]),
    ("2031  Zquniversity, Ph.D. Candidate: A. Zqname", ["External Ph.D. Examiner"]),
    ("Invited and hosted Dr. A. Zqname at Zqinstitute, 2031", ["Personal Data"]),
    ("Testimony before the Zqstate legislature, 2031", ["Service"]),
    ("Zqtrust, 2031", ["Scientific Advisory Boards and Consultantships"]),
    ("Zqsociety, 2031", ["Service to the Community"]),
    # one case for each activity, read off a neutral heading or the line alone
    ("Zqsociety, 2031", ["Community Service"]),
    ("Zqsociety, 2031", ["Community and Civic Activities"]),
    ("Zqsociety, 2031", ["Outreach"]),
    ("Zqsociety, 2031", ["Science Advocacy"]),
    ("Zqclinic volunteer, 2031", ["Other Activities"]),
    ("2031 Expert Opinion, Zqfirm", ["Other Activities"]),
    ("Expert Witness, Zqagency hearings, 2031", ["Other Activities"]),
    ("2031 Zqsociety annual meeting", ["Meetings Attended"]),
    ("A. Zqname, PhD, 2031", ["Final Oral Exams"]),
    ("2031 Zqreport title, Zqacademies", ["Report Review"]),
    ("Consulting for Zqfirms, 2031", ["Other Activities"]),
    # what follows the owner hosting someone is the guest's: an office there is no seat (ECXGAT 2138)
    ("Invited and hosted Dr. A. Zqname, Director, Zqlab, 2031", ["Personal Data"]),
    ("Hosted A. Zqname, Managing Director, Zqfirm, at Zqinstitute, 2031", ["Personal Data"]),
    ("Host for sponsor site visit\tHosted A. Zqname, President, Zqfirm, 2031", ["Visits"]),
    ("Host for the visit of Dr. A. Zqname, Director, Zqlab, 2031", ["Visits"]),
    # board-certified is no board
    ("Volunteer, board-certified physician at Zqclinic, 2031", ["Other Activities"]),
    ("Zqsabine clinic volunteer, Sab Zqvalley, 2031", ["Other Activities"]),  # SAB in capitals only
])
def test_a_row_naming_an_activity_and_no_seat_is_no_seat(text, headings):
    """#1580: the activity on the line or a heading, and no body or office on the line."""
    assert names_non_seat_activity(text, headings)


@pytest.mark.parametrize("text, headings", [
    ("Consultant, Zqsociety Ethics Committee", ["Consulting"]),          # a named committee
    ("Volunteer board member, Zqfoundation", ["Community Service"]),    # a board
    ("Testimony before the Zqstate Senate Standing Committee", []),      # a committee on the line
    ("Chair, Zqsociety annual community day", ["Community Service"]),  # an office
    ("Organizer, Zqsociety outreach day", ["Outreach"]),                # an office
    ("Volunteer, Zqsociety Working Group", ["Volunteer"]),             # a group one sits on
    ("Member, Zqcommunity network", ["Community Service"]),            # a member
    ("Zqsociety Coalition to End Zqdisease, 2031", ["Community Service"]),  # a coalition is a body
    ("Zqsociety, 2031", ["Professional Service"]),                      # no activity anywhere
    ("10/2031-  Community Health Network of Zqstate", ["Program Consultation"]),  # a name, not a service
    ("Chair and host, Zqsociety annual meeting, 2031", ["Community Service"]),  # the owner's office
    ("Host Committee member, Zqsociety annual meeting", ["Community Service"]),  # a committee one sits on
    ("Member, Hosting Committee, Zqsociety meeting", ["Community Service"]),
    ("Hosting Committee member, Zqsociety meeting", ["Community Service"]),  # a committee one hosts with
    ("Trustee, Zqfoundation, 2031", ["Community Service"]),             # a trustee sits on a board
    ("Zqpharma     SAB   2031 - present", ["Consultancies/Scientific Advisory Board"]),  # a scientific advisory board
])
def test_a_seat_or_a_row_naming_no_activity_is_not(text, headings):
    assert not names_non_seat_activity(text, headings)


@pytest.mark.parametrize("role, text, expected", [
    # a membership the line does not name goes; the line's own role word, if any, comes in
    ("Committee Member", "2031  Zquniversity, Ph.D. Candidate: A. Zqname", ""),
    ("Dissertation Committee Member", "A. Zqname, PhD, 2031, External Examiner", "External Examiner"),
    ("Member", "Zqtrust, 2031", ""),
    # no stage-4 role: the line's own word, as written
    (None, "2031 Zqsociety advocacy visits, Zqagency", "advocacy"),
    ("", "2031  Zquniversity, External Ph.D. Examiner, A. Zqname", "External Ph.D. Examiner"),
    # a plural or a possessive names others or a body, not the owner's role (FINSIS 86)
    ("", "Organized training for 40 Zqclinic volunteers, 2031", ""),
    ("Committee Member", "Organized training for 40 Zqclinic volunteers, 2031", ""),
    ("", "Monthly Zqcenter Consultants' Conference, 2031", ""),
    ("", "Talk, Zqregion Consultants Collaborative, 2031", ""),
    ("", "Monthly Zqcenter Consultant\u2019s Conference, 2031", ""),
    # a role in stage 4's own words for what the line writes claims no seat and stays
    ("Consultant", "Consulting for several Zqfirms, 2031", "Consultant"),
    ("Host", "Invited and hosted Dr. A. Zqname, 2031", "Host"),
    ("Organizer", "Organized the Zqcity centennial symposium, 2031", "Organizer"),
    ("Recruiter", "2031: Recruiting for Zqprogram at the Zqsociety meeting", "Recruiter"),
    ("Co-lead", "2031  Co-led the Zqproject launch", "Co-lead"),
    ("Consultant/Testifier", "Consulted on and testified for Zqstate House Bill 31, 2031", "Consultant/Testifier"),
    ("Teacher's assistant", "2031 Teacher\u2019s assistant at Zqdaycare", "Teacher's assistant"),
    ("Committee Member", "Attendee, Zqsociety appreciation day 2031", "Attendee"),
    # a role the line does not write is stage 4 reading something else: the line's own word, else nothing
    ("External Examiner", "2031 A. Zqname, PhD thesis defense, Zquniversity", ""),
    ("Workshop leader", "How to be an Example Advocate, Workshop at Zqsociety Annual Meeting, 2031", ""),
    ("External Examiner", "Examiner, Zquniversity thesis defense, 2031", "Examiner"),  # the line's own word for it
    ("Medical Mission Volunteer", "Medical Mission to Zqcountry, 2031", ""),
    ("Attendee", "Zqsociety Annual Meeting: 2029, 2031", ""),
    ("Volunteer, built cisterns", "Clinic volunteer with Zqministry (2031)", "volunteer"),
])
def test_own_activity_role(role, text, expected):
    """#1580: the Role cell of a row that is no seat."""
    assert own_activity_role(role or "", text) == expected


@pytest.mark.parametrize("role, text, heading, expected", [
    # the nearest heading states stage 4's role (ZCTARO 533, MEHOQM 143)
    ("External Examiner", "2031 A. Zqname, PhD thesis defense", "PhD Theses External Examiner", "External Examiner"),
    ("Attendee", "Zqsociety Annual Meeting: 2029, 2031", "Convention & Symposium Attendance", "Attendee"),
    ("Medical Mission Volunteer", "Medical Mission to Zqcountry, 2031", "Selected Volunteer Activities",
     "Medical Mission Volunteer"),                                    # words from the line and the heading
    # no role, or a membership, takes the heading's own word when the line has none (TYGUXX 227)
    ("Committee Member", "2031 Zquniversity, Ph.D. Candidate: A. Zqname", "External Ph.D. Examiner",
     "External Ph.D. Examiner"),
    ("", "2031 Zqsociety Hill Day", "COMMUNITY OUTREACH/SCIENCE ADVOCACY", "Advocacy"),
    ("", "Clinic volunteer with Zqministry (2031)", "Advocacy", "volunteer"),  # the line's own word first
    # a heading naming no role leaves nothing
    ("Dissertation Committee Member", "A. Zqname | PhD, Zqstudies | 2031", "Oral Exam Participation", ""),
    ("Workshop leader", "How to be an Example Advocate, Workshop, 2031", "Conferences", ""),
    (None, "2031 A. Zqname, Ph.D., student in Zqstudies", "Examining Committees (External Appraiser)",
     "External Appraiser"),
    # of roles stage 4 joined, the stated ones stay
    ("Consultant/Witness", "Consulted on and testified for Zqstate House Bill 31, 2031", "Community", "Consultant"),
    ("Volunteer / Mentor / Host", "Volunteer host, Zqprogram, 2031", "Community", "Volunteer/Host"),
    ("Consultant / Testifier", "Consulted on and testified for Zqstate House Bill 31, 2031", "Community",
     "Consultant / Testifier"),                                          # all stated: as stage 4 wrote it
])
def test_own_activity_role_reads_the_nearest_heading(role, text, heading, expected):
    """#1580: the heading the CV files a row under states its role as much as its line does."""
    assert own_activity_role(role, text, heading) == expected


@pytest.mark.parametrize("role, text, expected", [
    ("Expert Opinion", "2031 Expert opinion, Zqfirm", True),            # case aside
    ("Testimony on behalf of Zqsociety", "Testimony on behalf of the Zqsociety, 2031", True),
    ("Developer", "Developed the Zqsociety screening kit", True),       # a form of a line word
    ("Interviewer", "Interview panel, Zqprogram", True),
    ("Examiner", "2031 A. Zqname, PhD thesis defense", False),
    ("Lead", "2031 Zqproject", False),
    ("of", "2031 Zqproject", False),                                     # no word of the role is checked
    ("Co-PI", "Co-PI, Zqproject, 2031", True),                          # as it stands
    ("Volunteer with Zqclinic", "Zqclinic volunteer, 2031", True),      # a filler need not be on the line
    ("Assistant", "Assisted with the Zqprogram launch", True),          # six first letters
    ("Partner", "Particular care for Zqclinic", False),
    ("Interviewer", "International Zqsociety, 2031", False),             # five are not enough
    ("VP", "Zqprogram leadership, 2031", False),                        # a short word is checked too
])
def test_line_states_role(role, text, expected):
    """#1580: whether a line writes a role stage 4 gave, as it stands or word by word."""
    assert line_states_role(role, text) is expected


@pytest.mark.parametrize("name, text, expected", [
    # stage 4's body, which the line never names, goes, with the lead it heads (TYGUXX 227)
    ("Thesis Committee: Example Methods (A. Zqname)", "2031 Zquniversity, Ph.D. Candidate: A. Zqname", "Example Methods (A. Zqname)"),
    ("PhD Thesis Defense Committee", "2031 A. Zqname, PhD thesis defense, Zquniversity", "PhD Thesis Defense"),
    ("Zqsociety Report Review Committee", "Report review for Zqsociety, 2031", "Zqsociety Report Review"),
    # a body the line names, or a name with no body, stays
    ("Council of Zqscientists seminar", "Invited and hosted Dr. A. Zqname for the Council of Zqscientists seminar", "Council of Zqscientists seminar"),
    ("Zqclinic", "Zqclinic volunteer, 2031", "Zqclinic"),
    ("", "Zqclinic volunteer, 2031", ""),
])
def test_name_without_unstated_body(name, text, expected):
    """#1580: a non-seat row's Name of Committee less a body its line never names."""
    assert name_without_unstated_body(name, text) == expected


# ---------------------------------------------------------------------------
# #534: the service section's row receipt, end to end through generate().
# ---------------------------------------------------------------------------

def _service_receipt(tmp_path, entries, gen=None):
    gen = gen or WCMTemplateGenerator(verbose=False)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    ip.write_text(json.dumps({"document_uid": "TEST12", "entries": entries}))
    gen.generate(str(ip), str(op), research_summary_path=None)
    sidecar = json.loads((tmp_path / "TEST12_render_warnings.json").read_text())
    receipt, = [r for r in sidecar["row_receipts"] if r["section"] == "service"]
    return receipt, sidecar


def _gnonha_shaped_entries():
    """Three Q1 records and one Q4 entry: the GNONHA combination whose Q4
    table resolved onto the Q1 table and cleared it (#454)."""
    q1 = [{"text": f"20{10 + i}-20{12 + i} Imaginary Society {i}, Treasurer",
           "taxonomy_code": "Q1", "element_idx_start": 10 + i,
           "extracted_fields": {"organization": f"Imaginary Society {i}", "role": "Treasurer",
                                "start_date": f"20{10 + i}", "end_date": f"20{12 + i}"}}
          for i in range(3)]
    q4 = {"text": "2019", "taxonomy_code": "Q4", "element_idx_start": 30,
          "extracted_fields": {"start_date": "2019"}}
    return [_entry("A", name="Jane Q. Public, MD"), *q1, q4]


def test_534_service_receipt_counts_every_row_written(tmp_path):
    """Every service table records its row: Q1 (extramural leadership), Q4
    (other service), Q2 (boards) and Q4D (journal reviewing). A bare
    "Reviewer" header and a journal too short to name are set aside, not
    lost."""
    entries = [*_gnonha_shaped_entries(),
               {"text": "2015-2017 Imaginary Board of Widgets, Member", "taxonomy_code": "Q2",
                "element_idx_start": 40,
                "extracted_fields": {"committee_name": "Imaginary Board of Widgets",
                                     "role": "Member", "start_date": "2015",
                                     "end_date": "2017"}},
               {"text": "Journal of Pretend Widgets", "taxonomy_code": "Q4D",
                "element_idx_start": 41,
                "extracted_fields": {"journal_name": "Journal of Pretend Widgets"}},
               {"text": "Reviewer", "taxonomy_code": "Q4D", "element_idx_start": 42,
                "extracted_fields": {}},
               {"text": "AB", "taxonomy_code": "Q4D", "element_idx_start": 43,
                "extracted_fields": {}}]
    receipt, _ = _service_receipt(tmp_path, entries)
    assert (receipt["linted"], receipt["given"], receipt["written"], receipt["lost"]) == (
        True, 8, 6, [])


def test_534_a_table_cleared_after_it_was_filled_is_reported_lost(tmp_path):
    """With the #454 backstop bypassed -- every clear goes straight to the
    row-removing function, as before #454's fix -- the Q4 fill wipes the Q1
    rows. The receipt names them and the doctor lint fires. The #2237 copy
    into the Appendix is stubbed out: it would make them elsewhere (the
    next test)."""
    from unified_pipeline.run_doctor import lint_renderer_row_receipts
    from unified_pipeline.stage6.formatting.docx import _clear_table_data

    gen = WCMTemplateGenerator(verbose=False)
    gen._clear_table_data = lambda table, keep_header=True: _clear_table_data(
        table, keep_header=keep_header)
    gen._route_unrendered_entries = lambda *_a: []
    receipt, sidecar = _service_receipt(tmp_path, _gnonha_shaped_entries(), gen)
    assert {lost["element_idx_start"] for lost in receipt["lost"]} >= {10, 11, 12}
    finding, = [f for f in lint_renderer_row_receipts(sidecar)
                if f["message"].startswith("taxonomy code Q1:")]
    assert finding["severity"] == "WARN"
    assert "handed to the service renderer" in finding["message"]


def test_2237_a_table_cleared_after_it_was_filled_is_copied_into_the_appendix(tmp_path):
    """The same wipe with the copy on: each wiped Q1 record is in the
    Appendix once, verbatim, and its receipt reads elsewhere, not lost."""
    from unified_pipeline.stage6.formatting.docx import _clear_table_data

    gen = WCMTemplateGenerator(verbose=False)
    gen._clear_table_data = lambda table, keep_header=True: _clear_table_data(
        table, keep_header=keep_header)
    receipt, _sidecar = _service_receipt(tmp_path, _gnonha_shaped_entries(), gen)
    q1 = [e for e in _gnonha_shaped_entries() if e["taxonomy_code"] == "Q1"]
    paragraphs = [p.text for p in Document(str(tmp_path / "out.docx")).paragraphs]
    appendix = paragraphs[paragraphs.index("T. APPENDIX"):]
    assert [appendix.count(e["text"]) for e in q1] == [1, 1, 1]
    assert not {e["element_idx_start"] for e in q1} & {lost["element_idx_start"] for lost in receipt["lost"]}


def test_534_a_row_written_after_the_extramural_loop_is_not_the_last_entrys():
    """The Q1 loop ends its receipt cursor: a row added after it is not
    credited to the last entry, so when that entry's own row is removed the
    entry is lost, not vouched for by a row that is not its own."""
    entry = {"text": "2010-2012 Imaginary Society, Treasurer", "taxonomy_code": "Q1",
             "element_idx_start": 5,
             "extracted_fields": {"organization": "Imaginary Society", "role": "Treasurer",
                                  "start_date": "2010", "end_date": "2012"}}
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    gen.doc.add_paragraph().add_run("Leadership in Extramural Organizations").bold = True
    table = gen.doc.add_table(rows=1, cols=3)
    gen._row_receipts.begin_section("service")
    gen._fill_extramural_leadership([entry])
    assert [r.cells[0].text for r in table.rows[1:]] == ["Imaginary Society"]
    gen._add_extramural_row(table, "Later Row", "", "")
    entry_row = table.rows[1]._tr
    entry_row.getparent().remove(entry_row)
    receipt, = gen._row_receipts.receipts({"service": [entry]})
    assert [lost.element_idx_start for lost in receipt.lost] == [5]
