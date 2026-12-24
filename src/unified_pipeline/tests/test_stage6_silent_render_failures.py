"""Regression guard for issue #547 (the silent-failure half) and the render
contracts of the three section writers #739 reworked: a mispositioned patent
table and a skipped postdoc section both used to report success, and the
mentoring/other-education/patents writers had no test pinning where their
content lands.

`patents.py:157-164` (pre-fix line numbers) caught a repositioning failure
with a bare ``except (ValueError, IndexError): pass`` and still incremented
both counters -- so a table stranded at the end of the document, instead of
under its heading, was invisible three times over: nothing logged, the stats
claimed a normal render, and the content is present so a text-only render
gate sees no change either. `postdoc_training.py:309-317` (pre-fix line
numbers) returned silently -- twice -- when the POSTDOCTORAL/TRAINING
heading or its table could not be found in the template, dropping every
postdoc entry with no record of any kind.

Both now emit `logger.warning` naming the section and the entry count,
mirroring `service.py`'s `_fill_journal_reviewing` pattern (:691-698, added
by 993642bf). Every body splice now goes through one helper, `_insert_after`
(stage6/formatting/docx.py), anchored on an element rather than a paragraph
index; a detached anchor raises `DetachedAnchorError`.

Judgement call (disclosed in the PR body): on a reposition failure, patents.py
increments a `tables_misplaced` counter instead of `tables_populated`, so the
latter keeps meaning "landed where it should have"; `entries_inserted` still
increments either way because the content is present in the document. The
cursor is advanced only when the table was placed.

Tests marked "real template" open `key_files/wcm_cv_template_faculty_october_2022_final.docx`
the way `generate()` does and assert on body order around the section
headings, so the synthetic fixtures cannot drift from the shipped structure.
Fixtures are fictional.

    python3 -m pytest src/unified_pipeline/tests/test_stage6_silent_render_failures.py -p no:cacheprovider
"""

import json
import logging
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from docx import Document  # noqa: E402
from docx.oxml import OxmlElement  # noqa: E402
from docx.oxml.ns import qn  # noqa: E402
from docx.table import Table  # noqa: E402
from docx.text.paragraph import Paragraph  # noqa: E402

import unified_pipeline.stage_6_word_template as s6  # noqa: E402
from unified_pipeline.stage6.fan_out import (  # noqa: E402
    LAST_STAGE4_RECORD,
    OWN_TEXT_KEY,
)
from unified_pipeline.stage6.formatting import (  # noqa: E402
    CVICHE_BOX_FILL,
    DetachedAnchorError,
    _insert_after,
    add_cviche_box,
    cviche_box_group,
    cviche_box_item,
    cviche_box_pair,
    cviche_box_text,
    is_cviche_box,
)
from unified_pipeline.stage6.sections.appendix import CODE_ORIGIN_ENTRY  # noqa: E402
from unified_pipeline.stage6.sections.mentoring import (  # noqa: E402
    AWARD_TITLE_MENTEE_CHECK,
    CITED_PAPER_NUMBER_COMMENT,
    N1_HEADING,
    N2_HEADING,
    N2_INSTRUCTION,
    OUTCOME_MENTEE_AUTHOR,
    OUTCOME_MENTEE_CHECK,
    OUTCOME_MENTEE_KEY,
    OUTCOMES_NOTE_TEXT,
    MenteeRecord,
    _looks_like_training_grant_table,
    _outcome_line_from_fields,
    _outcome_mentee_anchor,
    _outcome_mentee_suffix,
    _program_leadership_line,
    _training_grant_is_not_grant_shaped,
    _training_grant_is_sparse,
    _training_grant_rows,
    annotate_outcome_mentees,
    outcome_mentee_warnings,
)
from unified_pipeline.stage6.sections.patents import (  # noqa: E402
    DESCRIPTION_LABEL,
    _build_patent_rows,
    _normalize_patent,
    _renderable_patents,
)
from unified_pipeline.stage_6_word_template import (  # noqa: E402
    GEO_SCOPE_FAILURE_STAT,
    NAMED_REACH_SYSTEM_PROMPT,
    RECLASSIFY_FAILURE_STAT,
    WCMTemplateGenerator,
)

MENTORING_LOGGER = 'unified_pipeline.stage6.sections.mentoring'
PATENTS_LOGGER = 'unified_pipeline.stage6.sections.patents'
POSTDOC_LOGGER = 'unified_pipeline.stage6.sections.postdoc_training'


def _new_generator() -> WCMTemplateGenerator:
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document()
    return gen


def _template_generator() -> WCMTemplateGenerator:
    """A generator over the real WCM template, the way `generate()` opens it."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    return gen


def _warnings(caplog, logger_name: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records
            if r.levelno == logging.WARNING and r.name == logger_name]


def _outcomes_note(doc) -> str:
    """The template's outcomes note, whole: where N4 lines go (#2145)."""
    return next(p.text.strip() for p in doc.paragraphs if p.text.startswith(OUTCOMES_NOTE_TEXT))


def _body_after(doc, heading_text: str, count: int) -> list[tuple[str, str]]:
    """The `count` body elements following the paragraph whose stripped text
    equals `heading_text` (case-insensitive), as ('p', text) or
    ('tbl', text of row 0 cell 1) -- a mentee's name in a mentee table, a
    patent's first value in a patent table."""
    body = list(doc.element.body)
    for para in doc.paragraphs:
        if para.text.strip().lower() == heading_text.lower():
            start = body.index(para._element)
            break
    else:
        raise AssertionError(f"no paragraph {heading_text!r} in document")
    shape = []
    for element in body[start + 1:start + 1 + count]:
        if element.tag == qn('w:sectPr'):
            break
        if element.tag == qn('w:tbl'):
            table = Table(element, doc)
            shape.append(('tbl', table.rows[0].cells[1].text))
        else:
            shape.append(('p', Paragraph(element, doc).text))
    return shape


def _mentee(code: str, name: str, **fields) -> dict:
    return {'taxonomy_code': code, 'text': f"{name} mentee entry",
            'extracted_fields': {'mentee_name': name, **fields}}


# --- shared insertion helper ---------------------------------------------------

def test_insert_after_moves_the_element_to_follow_the_anchor():
    """`add_paragraph`/`add_table` append at the end of the body; the helper
    MOVES the new element (one copy, no duplicate left behind)."""
    doc = Document()
    anchor = doc.add_paragraph("anchor")
    doc.add_paragraph("between")
    moved = doc.add_paragraph("moved")

    _insert_after(anchor._p, moved._p)

    assert [p.text for p in doc.paragraphs] == ["anchor", "moved", "between"]


def test_insert_after_rejects_a_detached_anchor():
    """An anchor removed from the body has nowhere for a sibling to go;
    the helper says so by name rather than lxml's root-element TypeError."""
    doc = Document()
    anchor = doc.add_paragraph("anchor")
    anchor._p.getparent().remove(anchor._p)

    with pytest.raises(DetachedAnchorError):
        _insert_after(anchor._p, OxmlElement('w:p'))


# --- mentoring: ordering, anchors, stats ----------------------------------------

def test_mentoring_tables_render_in_order_with_spacing_between():
    """Reverse insertion is the fragile part: three current mentees must come
    out as A -> spacing -> B -> spacing -> C under "Current Mentees:", each
    table carrying its own mentee's name."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    gen.doc.add_paragraph("Current Mentees:")
    gen.doc.add_paragraph("Past Mentees:")
    entries_by_code = {'N3A': [_mentee('N3A', 'Alice A'),
                               _mentee('N3A', 'Bob B'),
                               _mentee('N3A', 'Carol C')]}

    gen._fill_mentoring(entries_by_code)

    assert _body_after(gen.doc, "Current Mentees:", 7) == [
        ('tbl', 'Alice A'), ('p', ''),
        ('tbl', 'Bob B'), ('p', ''),
        ('tbl', 'Carol C'), ('p', ''),
        ('p', 'Past Mentees:'),
    ]


def test_mentoring_replaces_the_template_placeholder_tables():
    """The template ships one placeholder table under each heading; each is
    removed exactly once and only the rendered tables remain."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    gen.doc.add_paragraph("Current Mentees:")
    gen.doc.add_table(rows=6, cols=2).rows[0].cells[0].text = "Name"
    gen.doc.add_paragraph("Past Mentees:")
    gen.doc.add_table(rows=6, cols=2).rows[0].cells[0].text = "Name"

    gen._fill_mentoring({'N3A': [_mentee('N3A', 'Alice A')],
                         'N3B': [_mentee('N3B', 'Bob B', end_date='2014')]})

    assert [t.rows[0].cells[1].text for t in gen.doc.tables] == ['Alice A', 'Bob B']
    assert gen.stats['tables_populated'] == 2


def test_mentoring_current_only_keeps_the_past_placeholder():
    """#1942 (reversing #845): mentees under ONLY "Current Mentees:" leave
    "Past Mentees:"'s own placeholder in place, empty, for the N/A pass --
    a heading's placeholder goes only when that heading has content."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    gen.doc.add_paragraph("Current Mentees:")
    gen.doc.add_table(rows=6, cols=2).rows[0].cells[0].text = "Name"
    gen.doc.add_paragraph("Past Mentees:")
    gen.doc.add_table(rows=6, cols=2).rows[0].cells[0].text = "Name"

    gen._fill_mentoring({'N3A': [_mentee('N3A', 'Alice A')]})

    assert [t.rows[0].cells[1].text for t in gen.doc.tables] == ['Alice A', '']
    assert _body_after(gen.doc, "Past Mentees:", 1)[0][0] == 'tbl'
    assert gen.stats['tables_populated'] == 1


def test_mentoring_no_entries_does_not_remove_a_non_placeholder_table():
    """Guard negative path, with no mentees at all: a table that is not a
    pristine "Name" placeholder survives: with no mentees nothing is removed
    at all (#1942), and the guard would refuse it anyway."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    gen.doc.add_paragraph("Current Mentees:")
    foreign = gen.doc.add_table(rows=1, cols=3)
    foreign.rows[0].cells[0].text = "Name of Committee"
    gen.doc.add_paragraph("Past Mentees:")

    gen._fill_mentoring({})

    assert len(gen.doc.tables) == 1
    assert gen.doc.tables[0].rows[0].cells[0].text == "Name of Committee"


def test_mentoring_real_template_no_entries_keeps_every_placeholder():
    """#1942, real template: with zero N1-N4 entries, N2's placeholder and
    both mentee placeholders all stay (#845 and #529's removals reversed),
    for the N/A pass, while N1's own template slot and its neighbours are
    untouched."""
    gen = _template_generator()
    template_tables = len(gen.doc.tables)
    n1_neighbours_before = _body_after(gen.doc, N1_HEADING, 2)

    gen._fill_mentoring({})

    assert len(gen.doc.tables) == template_tables
    assert sum(t.rows[0].cells[0].text.strip() == 'Name' for t in gen.doc.tables) == 2
    assert _body_after(gen.doc, N1_HEADING, 2) == n1_neighbours_before
    assert gen.stats['tables_populated'] == 0
    assert gen.stats['entries_inserted'] == 0


def test_mentoring_missing_every_heading_logs_warning_with_count(caplog):
    gen = _new_generator()
    gen.doc.add_paragraph("Some Unrelated Section")
    entries_by_code = {'N3A': [_mentee('N3A', 'Alice A')],
                       'N4': [{'taxonomy_code': 'N4', 'text': 'An outcome.',
                               'extracted_fields': {}}]}

    with caplog.at_level(logging.WARNING, logger=MENTORING_LOGGER):
        gen._fill_mentoring(entries_by_code)

    assert [w.getMessage() for w in _warnings(caplog, MENTORING_LOGGER)] == [
        "Mentoring: none of 'Current Mentees:', 'Past Mentees:' or MENTORING "
        "found in template; 2 entries not rendered"]
    assert len(gen.doc.tables) == 0


def test_mentoring_missing_one_heading_logs_warning_and_renders_the_other(caplog):
    """Only "Current Mentees:" exists: the past group is reported with its
    count, the current group still renders."""
    gen = _new_generator()
    gen.doc.add_paragraph("Current Mentees:")
    entries_by_code = {'N3A': [_mentee('N3A', 'Alice A')],
                       'N3B': [_mentee('N3B', 'Bob B', end_date='2014'),
                               {'taxonomy_code': 'N3B', 'text': 'Completed: 27',
                                'extracted_fields': {}}]}

    with caplog.at_level(logging.WARNING, logger=MENTORING_LOGGER):
        gen._fill_mentoring(entries_by_code)

    assert [w.getMessage() for w in _warnings(caplog, MENTORING_LOGGER)] == [
        "Mentoring: 'Past Mentees:' heading not found in template; "
        "2 entries not rendered"]
    assert _body_after(gen.doc, "Current Mentees:", 2) == [('tbl', 'Alice A'), ('p', '')]


def test_mentoring_missing_mentoring_header_logs_warning_for_outcomes(caplog):
    gen = _new_generator()
    gen.doc.add_paragraph("Current Mentees:")
    gen.doc.add_paragraph("Past Mentees:")
    entries_by_code = {'N4': [{'taxonomy_code': 'N4', 'text': 'An outcome.',
                               'extracted_fields': {}}]}

    with caplog.at_level(logging.WARNING, logger=MENTORING_LOGGER):
        gen._fill_mentoring(entries_by_code)

    assert [w.getMessage() for w in _warnings(caplog, MENTORING_LOGGER)] == [
        "Mentoring: MENTORING heading not found in template; "
        "1 outcome lines not rendered"]


def test_mentoring_single_heading_fallback_renders_both_groups():
    """A template with only a MENTORING header (neither mentee heading):
    both groups land under it, current above past, nothing dropped."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    entries_by_code = {'N3A': [_mentee('N3A', 'Alice A')],
                       'N3B': [_mentee('N3B', 'Bob B', end_date='2014')]}

    gen._fill_mentoring(entries_by_code)

    assert _body_after(gen.doc, "MENTORING", 4) == [
        ('tbl', 'Alice A'), ('p', ''), ('tbl', 'Bob B'), ('p', '')]


def test_mentoring_stats_count_only_tables_that_were_built():
    """A record with no name renders nothing and moves no counter; a named
    one moves both. The line writer counts entries_inserted on its own."""
    gen = _new_generator()
    anchor = gen.doc.add_paragraph("Current Mentees:")._element

    assert gen._create_mentee_table_with_spacing(MenteeRecord(name=''), anchor) is None
    assert gen.stats['tables_populated'] == 0
    assert gen.stats['entries_inserted'] == 0

    assert gen._create_mentee_table_with_spacing(MenteeRecord(name='Alice A'), anchor) is not None
    assert gen.stats['tables_populated'] == 1
    assert gen.stats['entries_inserted'] == 1

    gen._insert_mentoring_line("Completed: 27", anchor)
    assert gen.stats['tables_populated'] == 1
    assert gen.stats['entries_inserted'] == 2


def test_mentoring_detached_anchor_raises_instead_of_stranding_content():
    """The old `except (ValueError, IndexError): pass` left the paragraph at
    the end of the document and still counted it. A cursor that no longer
    points into the body is now a loud failure, and nothing is counted."""
    gen = _new_generator()
    anchor = gen.doc.add_paragraph("Current Mentees:")._element
    anchor.getparent().remove(anchor)

    with pytest.raises(DetachedAnchorError):
        gen._insert_mentoring_line("Completed: 27", anchor)
    with pytest.raises(DetachedAnchorError):
        gen._create_mentee_table_with_spacing(MenteeRecord(name='Alice A'), anchor)
    assert gen.stats['entries_inserted'] == 0
    assert gen.stats['tables_populated'] == 0


def test_mentoring_real_template_body_order():
    """Real template: summary line, then the mentee tables with spacing,
    directly under each heading and above the template's own "Duplicate
    table below as needed" instruction; the two placeholder tables are gone;
    N4 sits under the template's outcomes note at the section's end, and
    nothing is written under the MENTORING heading (#2145)."""
    gen = _template_generator()
    template_tables = len(gen.doc.tables)
    entries_by_code = {
        'N3A': [_mentee('N3A', 'Alice A', start_date='2022'),
                _mentee('N3A', 'Bob B', start_date='2023'),
                {'taxonomy_code': 'N3A', 'text': 'Current Ph.D. Students: 2',
                 'extracted_fields': {}}],
        'N3B': [_mentee('N3B', 'Carol C', start_date='2015', end_date='2019')],
        'N4': [{'taxonomy_code': 'N4', 'text': 'One mentee now leads a lab.',
                'extracted_fields': {}}],
    }

    # 2022 so the two start-only N3A mentees are not judged ended
    # (`_n3a_entry_has_ended`); this test is about body order, not dates.
    gen._fill_mentoring(entries_by_code, current_year=2022)

    current = _body_after(gen.doc, "Current Mentees:", 6)
    assert current[:5] == [('p', 'Current Ph.D. Students: 2'),
                           ('tbl', 'Alice A'), ('p', ''),
                           ('tbl', 'Bob B'), ('p', '')]
    assert current[5][0] == 'p' and current[5][1].startswith('Duplicate table below')
    past = _body_after(gen.doc, "Past Mentees:", 3)
    assert past[:2] == [('tbl', 'Carol C'), ('p', '')]
    assert past[2][1].startswith('Duplicate table below')
    assert _body_after(gen.doc, _outcomes_note(gen.doc), 1) == [('p', 'One mentee now leads a lab.')]
    assert _body_after(gen.doc, "MENTORING", 1) == [('p', '')]
    # Two mentee placeholders out, three mentee tables in. With no N2
    # entries the N2 placeholder stays (#1942).
    assert len(gen.doc.tables) == template_tables - 2 + 3
    assert gen.stats['tables_populated'] == 3
    assert gen.stats['entries_inserted'] == 5


# --- a mentee named only by an award title is refused (#1702) ------------------

def test_mentee_named_only_inside_an_award_title_goes_to_the_appendix():
    """YIXQFB 2590's shape: stage 4 took the honoree of "<program> <person>
    Scholar Award" as the mentee. No Past Mentees table; the entry, its name
    cleared, joins the declined entries `generate()` hands to the Appendix,
    with a WARN naming the element, not the text. The input is untouched."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    gen.doc.add_paragraph("Current Mentees:")
    gen.doc.add_paragraph("Past Mentees:")
    entry = _mentee('N3B', 'Dorran Pethwick', site_position='Brindlemoor Scholar Award',
                    current_position='Assistant Professor, Northfield')
    entry['text'] = ("Brindlemoor Dorran Pethwick Scholar Award\t"
                     "Assistant Professor, Northfield")
    entry['element_idx_start'] = 2590

    gen._fill_mentoring({'N3B': [entry]})

    assert gen.doc.tables == []
    assert len(gen._declined_grant_entries) == 1
    declined = gen._declined_grant_entries[0]
    assert 'mentee_name' not in declined['extracted_fields']
    assert declined['text'] == entry['text']
    assert entry['extracted_fields']['mentee_name'] == 'Dorran Pethwick'
    [warning] = [w for w in gen._section_failures if w['check'] == AWARD_TITLE_MENTEE_CHECK]
    assert warning['severity'] == 'WARN'
    assert warning['evidence'] == ['element_idx_start=2590']
    assert 'Pethwick' not in warning['message']


def test_mentee_whose_name_also_stands_alone_still_renders():
    """The same award won by a real mentee, whose row names her on its own
    as well: she is the mentee, and the award stays in her row."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    gen.doc.add_paragraph("Current Mentees:")
    gen.doc.add_paragraph("Past Mentees:")
    entry = _mentee('N3B', 'Dorran Pethwick', start_date='2015', end_date='2019')
    entry['text'] = ("Dorran Pethwick, PhD 2015-2019\t"
                     "Brindlemoor Dorran Pethwick Scholar Award")

    gen._fill_mentoring({'N3B': [entry]})

    assert _body_after(gen.doc, "Past Mentees:", 1) == [('tbl', 'Dorran Pethwick')]
    assert gen._declined_grant_entries == []
    assert not any(w['check'] == AWARD_TITLE_MENTEE_CHECK for w in gen._section_failures)


@pytest.mark.parametrize('noun', ['Award', 'Fellowship', 'Prize', 'Lecture', 'Medal'])
def test_a_current_mentee_named_only_inside_an_award_title_is_refused(noun):
    """N3A takes the same refusal as N3B, for every award noun: no Current
    Mentees table, the entry goes to the Appendix."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    gen.doc.add_paragraph("Current Mentees:")
    gen.doc.add_paragraph("Past Mentees:")
    entry = _mentee('N3A', 'Dorran Pethwick')
    entry['text'] = f"Brindlemoor Dorran Pethwick {noun}"

    gen._fill_mentoring({'N3A': [entry]})

    assert gen.doc.tables == []
    assert len(gen._declined_grant_entries) == 1


def test_a_mentee_the_text_never_names_still_renders():
    """Stage 4 may reorder a name ("Pethwick, Dorran"); a name the text never
    spells out is not refused."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")
    gen.doc.add_paragraph("Current Mentees:")
    gen.doc.add_paragraph("Past Mentees:")
    entry = _mentee('N3B', 'Dorran Pethwick', start_date='2015', end_date='2019')
    entry['text'] = "Pethwick, Dorran, PhD 2015-2019"

    gen._fill_mentoring({'N3B': [entry]})

    assert _body_after(gen.doc, "Past Mentees:", 1) == [('tbl', 'Dorran Pethwick')]
    assert gen._declined_grant_entries == []


# --- N4: a scrambled outcome row renders from its fields (#1434) ---------------

# A wrapped four-column outcome row (date | award | project | mentee) the way
# stage 2 flattens it: each cell's lines interleaved. Synthetic values.
_SCRAMBLED_OUTCOME_TEXT = ("2021 Kestrel Travel Spray drying of Jane Roe\t"
                           "Award protein\tformulations")
_OUTCOME_FIELDS = {'output_type': 'Kestrel Travel Award', 'mentee_name': 'Jane Roe',
                   'title': 'Spray drying of protein formulations', 'date': '2021'}
_OUTCOME_LINE = "2021 — Kestrel Travel Award — Spray drying of protein formulations — Jane Roe"


@pytest.mark.parametrize('project, commented', [
    ('Published an invented paper (CV # 12, 14)', True),
    ('Co-author, publications #3, 4', True),
    ('First author of paper No. 7', True),
    ('Published 12 papers', False),
    ('Curriculum committee, CV workshop 2019', False),
    ('Invented Study #9', False),
])
def test_mentee_row_citing_a_paper_by_number_gets_one_comment(project, commented):
    """The bibliography is renumbered, so the faculty member is told, even
    with classification comments off (production's setting)."""
    gen = _new_generator()
    gen.emit_comments = False
    anchor = gen.doc.add_paragraph('Current Mentees')
    gen._create_mentee_table(MenteeRecord(name='Jordan Testperson', project=project), anchor._element)
    assert [c['text'] for c in gen._comments] == [CITED_PAPER_NUMBER_COMMENT] * commented
    cell = gen.doc.tables[0].rows[3].cells[1]
    assert cell.text == project
    assert bool(cell._tc.findall('.//' + qn('w:commentReference'))) is commented


def _n4(text: str, **fields) -> dict:
    return {'taxonomy_code': 'N4', 'text': text, 'extracted_fields': fields}


def test_outcome_line_rebuilds_a_scrambled_row_from_its_fields():
    assert _outcome_line_from_fields(_n4(_SCRAMBLED_OUTCOME_TEXT, **_OUTCOME_FIELDS)) == _OUTCOME_LINE


def test_outcome_line_reads_start_and_end_dates_when_there_is_no_date():
    fields = {**_OUTCOME_FIELDS, 'date': None, 'start_date': '2016', 'end_date': '2019'}
    text = "2016 - Kestrel Travel Spray drying of Jane Roe\t2019 Award protein\tformulations"
    assert _outcome_line_from_fields(_n4(text, **fields)) == (
        "2016-2019 — Kestrel Travel Award — Spray drying of protein formulations — Jane Roe")


def test_outcome_line_keeps_the_text_when_the_fields_lost_a_word():
    """A partial extraction: the source says "Graduate", no field does."""
    text = _SCRAMBLED_OUTCOME_TEXT.replace('Kestrel', 'Kestrel Graduate')
    assert _outcome_line_from_fields(_n4(text, **_OUTCOME_FIELDS)) is None


def test_outcome_line_keeps_the_text_when_a_field_adds_a_word():
    """A normalised value says something the source does not ("07")."""
    fields = {**_OUTCOME_FIELDS, 'date': '2021-07'}
    assert _outcome_line_from_fields(_n4(_SCRAMBLED_OUTCOME_TEXT, **fields)) is None


def test_outcome_line_keeps_the_text_when_a_field_is_a_placeholder():
    fields = {**_OUTCOME_FIELDS, 'title': 'Not specified'}
    assert _outcome_line_from_fields(_n4(_SCRAMBLED_OUTCOME_TEXT, **fields)) is None


def test_outcome_line_leaves_a_row_that_already_reads_in_order():
    text = "2021\tKestrel Travel Award\tSpray drying of protein formulations\tJane Roe"
    assert _outcome_line_from_fields(_n4(text, **_OUTCOME_FIELDS)) is None


@pytest.mark.parametrize('missing,text', [
    ('output_type', "2021 Spray drying of Jane Roe\tprotein\tformulations"),
    ('mentee_name', "2021 Kestrel Travel Spray drying of\tAward protein\tformulations"),
])
def test_outcome_line_needs_an_output_and_a_mentee(missing, text):
    """Even when the remaining fields say exactly what the text says: a row
    with no outcome or no mentee is not the outcome-table shape."""
    fields = {**_OUTCOME_FIELDS, missing: ''}
    assert _outcome_line_from_fields(_n4(text, **fields)) is None


def test_outcome_line_is_only_for_outcomes():
    entry = {**_n4(_SCRAMBLED_OUTCOME_TEXT, **_OUTCOME_FIELDS), 'taxonomy_code': 'N3A'}
    assert _outcome_line_from_fields(entry) is None


def test_mentoring_real_template_renders_a_scrambled_outcome_from_its_fields():
    """End to end: the scrambled row lands under the outcomes note as the field line;
    a narrative outcome beside it is still written verbatim."""
    gen = _template_generator()
    gen._fill_mentoring({'N4': [_n4(_SCRAMBLED_OUTCOME_TEXT, **_OUTCOME_FIELDS),
                                _n4('One mentee now leads a lab.')]})
    assert _body_after(gen.doc, _outcomes_note(gen.doc), 2) == [
        ('p', _OUTCOME_LINE), ('p', 'One mentee now leads a lab.')]


# --- N4: a line naming no mentee takes the one above it (#1251) ---------------

# The shape: a students heading, one N3A/N3B line naming the student, then
# that student's awards, none of which names anyone. Invented values.
_STUDENTS = ['Example Trainee Prizes']
_OTHER_HEADING = ['Example Advising']


def _coded(code: str, idx: int, name: str | None = None, heading=None,
           text: str = 'Brindlemoor Prize (2020)', key: str = 'mentee_name') -> tuple[dict, str]:
    entry = {'taxonomy_code': code, 'text': text, 'element_idx_start': idx,
             'hierarchy': list(_STUDENTS if heading is None else heading),
             'extracted_fields': {key: name}}
    return entry, code


def _inherited(coded) -> list:
    return [entry.get(OUTCOME_MENTEE_KEY) for entry, _code in coded]


def test_each_award_line_takes_the_student_named_above_it():
    coded = [_coded('N3B', 1, 'Vantrel Quillfeather', heading=_OTHER_HEADING),
             _coded('N3B', 2, 'Ilsabet Corvane'), _coded('N4', 3), _coded('N4', 4),
             _coded('N3A', 5, 'Dorran Pethwick'), _coded('N4', 6)]
    coded[-1][0]['extracted_fields'] = None  # stage 4 extracted nothing
    assert annotate_outcome_mentees(coded) == [(3, 2), (4, 2), (6, 5)]
    assert _inherited(coded) == [None, None, 'Ilsabet Corvane', 'Ilsabet Corvane',
                                 None, 'Dorran Pethwick']


def test_a_mentee_first_under_its_heading_with_nothing_before_it_is_unambiguous():
    # The trailing mentee is no predecessor of the first one: index 0 has none.
    coded = [_coded('N3B', 1, 'Ilsabet Corvane'), _coded('N4', 2),
             _coded('N3B', 3, 'Dorran Pethwick')]
    assert _outcome_mentee_anchor(coded, 1) == 0


def test_the_name_field_wins_over_mentee_name_as_it_does_for_the_table():
    entry, code = _coded('N3B', 1, 'Ilsabet Corvane', key='name')
    entry['extracted_fields']['mentee_name'] = 'Dorran Pethwick'
    coded = [(entry, code), _coded('N4', 2)]
    annotate_outcome_mentees(coded)
    assert _inherited(coded)[1] == 'Ilsabet Corvane'


@pytest.mark.parametrize('coded', [
    # A summary after a list of mentees belongs to no single one of them.
    [_coded('N3B', 1, 'Dorran Pethwick'), _coded('N3B', 2, 'Ilsabet Corvane'), _coded('N4', 3)],
    # Even when the list's first item is a summary line naming no one.
    [_coded('N3B', 1), _coded('N3B', 2, 'Ilsabet Corvane'), _coded('N4', 3)],
    # An N4 that names its own mentee starts a new owner for the lines below.
    [_coded('N3B', 1, 'Ilsabet Corvane'), _coded('N4', 2, 'Dorran Pethwick'), _coded('N4', 3)],
    # Another code under the same heading stands between them.
    [_coded('N3B', 1, 'Ilsabet Corvane'), _coded('H', 2), _coded('N4', 3)],
    # Another heading stands between them.
    [_coded('N3B', 1, 'Ilsabet Corvane'), _coded('N4', 2, heading=_OTHER_HEADING),
     _coded('N4', 3)],
    # The mentee is under a different heading than the line.
    [_coded('N3B', 1, 'Ilsabet Corvane', heading=_OTHER_HEADING), _coded('N4', 2)],
    # The line above is a mentee code that names no one.
    [_coded('N3A', 1), _coded('N4', 2)],
    # Nothing above it at all -- the mentee after it is not "above" it.
    [_coded('N4', 1)],
    [_coded('N4', 1), _coded('N3B', 2, 'Ilsabet Corvane')],
    # An N4 naming its own mentee is no N3A/N3B line, even with nothing above it.
    [_coded('N4', 1, 'Dorran Pethwick'), _coded('N4', 2)],
], ids=['after-a-list', 'after-a-list-led-by-a-summary', 'n4-names-its-own',
        'other-code-between', 'other-heading-between', 'mentee-under-other-heading',
        'unnamed-mentee-line', 'first-entry', 'first-entry-mentee-below',
        'named-n4-alone'])
def test_no_unambiguous_mentee_leaves_the_line_as_written(coded):
    assert annotate_outcome_mentees(coded) == []
    assert _inherited(coded) == [None] * len(coded)


def test_only_an_n4_line_with_no_mentee_of_its_own_is_considered():
    coded = [_coded('N3B', 1, 'Ilsabet Corvane'), _coded('N4', 2, 'Dorran Pethwick'),
             _coded('N3B', 3), _coded('N3B', 4, 'Ilsabet Corvane'), _coded('H', 5)]
    assert [_outcome_mentee_anchor(coded, i) for i in range(5)] == [None] * 5


def test_outcome_mentee_warning_names_entries_by_index_only():
    [record] = outcome_mentee_warnings([(3, 2), (4, 2)])
    assert (record['check'], record['code'], record['severity']) == (
        'outcome_mentee_inherited', 'N4', 'INFO')
    assert record['check'] == OUTCOME_MENTEE_CHECK
    assert record['section'] is None
    assert record['message'] == (
        "N4 line with no mentee took the N3A/N3B mentee above it: 2 entries")
    assert record['evidence'] == ['element_idx_start 3 <- 2', 'element_idx_start 4 <- 2']
    assert outcome_mentee_warnings([(3, 2)])[0]['message'].endswith(': 1 entry')
    assert outcome_mentee_warnings([]) == []


@pytest.mark.parametrize('text,mentee,expected', [
    ('Brindlemoor Prize (2020)', 'Ilsabet Corvane', ' — Ilsabet Corvane'),
    ('Brindlemoor Prize to ilsabet corvane', 'Ilsabet Corvane', ''),
    ('Brindlemoor Prize (2020)', None, ''),
    ('Brindlemoor', None, ''),
    ('Brindlemoor Prize (2020)', '  ', ''),
    ('', 'Ilsabet Corvane', ''),
], ids=['appended', 'already-named', 'no-mentee', 'no-mentee-word-only', 'blank-mentee',
        'no-text'])
def test_outcome_mentee_suffix(text, mentee, expected):
    entry = {} if mentee is None else {OUTCOME_MENTEE_KEY: mentee}
    assert _outcome_mentee_suffix(text, entry) == expected


def _inserted_runs(paragraph) -> list[tuple[str, str]]:
    """(author, text) of each tracked insertion in `paragraph`."""
    return [(ins.get(qn('w:author')), ''.join(t.text for t in ins.iter(qn('w:t'))))
            for ins in paragraph.iter(qn('w:ins'))]


def test_mentoring_real_template_renders_an_award_line_with_its_mentee():
    """End to end: the inherited mentee follows the N4 line as a tracked
    insertion -- CViche's words, not the source's, so the plain text is the
    source line alone; a line with none is still written verbatim."""
    gen = _template_generator()
    award = {**_n4('Ospry Fellowship (2021)'), OUTCOME_MENTEE_KEY: 'Ilsabet Corvane'}
    gen._fill_mentoring({'N4': [award, _n4('One mentee now leads a lab.')]})
    assert _body_after(gen.doc, _outcomes_note(gen.doc), 2) == [
        ('p', 'Ospry Fellowship (2021)'), ('p', 'One mentee now leads a lab.')]
    body = list(gen.doc.element.body)
    heading = next(p for p in gen.doc.paragraphs if p.text.startswith(OUTCOMES_NOTE_TEXT))
    award_p, plain_p = body[body.index(heading._element) + 1:body.index(heading._element) + 3]
    assert _inserted_runs(award_p) == [(OUTCOME_MENTEE_AUTHOR, ' — Ilsabet Corvane')]
    assert OUTCOME_MENTEE_AUTHOR == 'CViche: mentee named on the line above'
    assert _inserted_runs(plain_p) == []
    assert gen.stats['track_changes_added'] == 1


def test_inherited_mentee_is_not_rendered_text_for_the_recovery_passes():
    """The haystack the sub-point and recovery passes read skips w:ins, so
    the added name cannot vouch for another entry's prose (EHGXAL A/B)."""
    gen = _template_generator()
    award = {**_n4('Ospry Fellowship (2021)'), OUTCOME_MENTEE_KEY: 'Ilsabet Corvane'}
    gen._fill_mentoring({'N4': [award]})
    lines = gen._rendered_output_lines()
    assert 'Ospry Fellowship (2021)' in lines
    assert not any('Corvane' in line for line in lines)


def test_without_track_changes_the_inherited_mentee_is_plain_text():
    gen = _template_generator()
    gen.emit_track_changes = False
    award = {**_n4('Ospry Fellowship (2021)'), OUTCOME_MENTEE_KEY: 'Ilsabet Corvane'}
    gen._fill_mentoring({'N4': [award]})
    assert _body_after(gen.doc, _outcomes_note(gen.doc), 1) == [
        ('p', 'Ospry Fellowship (2021) — Ilsabet Corvane')]


# --- N1/N2: pure builders (#529) -------------------------------------------------

def test_program_leadership_line_uses_text_verbatim_when_present():
    """(a) The line equals the entry `text` exactly (stripped) -- no field
    assembly at all (#529 round 3)."""
    fields = {'role': 'Director', 'program_name': 'Scholars Program',
              'institution': 'Test University', 'start_date': '2019',
              'end_date': '2022'}
    assert _program_leadership_line(fields, '  Directed the Scholars Program.  ') == \
        'Directed the Scholars Program.'


def test_program_leadership_line_ignores_fields_when_text_present():
    """A role-only entry keeps its FULL text rather than shrinking to just
    the field -- the round 1-2 defect this round fixes (#529 round 3)."""
    assert _program_leadership_line(
        {'role': 'Director'}, 'Directed a mentoring initiative in 2019.') == \
        'Directed a mentoring initiative in 2019.'


def test_program_leadership_line_empty_text_falls_back_to_joined_fields():
    """(b) Empty `text` with fields present -> the non-empty fields joined
    with ', ' -- the only fallback (#529 round 3)."""
    fields = {'role': 'Director', 'program_name': 'Scholars Program',
              'institution': 'Test University', 'start_date': '2019',
              'end_date': '2022'}
    assert _program_leadership_line(fields, '') == \
        'Director, Scholars Program, Test University, 2019-2022'


def test_program_leadership_line_empty_text_falls_back_to_partial_fields():
    assert _program_leadership_line({'role': 'Director'}, '') == 'Director'
    assert _program_leadership_line(
        {'program_name': 'Scholars Program', 'institution': 'Test University'}, '') == \
        'Scholars Program, Test University'


def test_program_leadership_line_empty_text_and_fields_is_empty_string():
    """Never a blank paragraph: `_fill_program_leadership` checks for a
    non-empty line before inserting, so this is the one input that produces
    no line at all rather than an inserted blank one (#529 round 3)."""
    assert _program_leadership_line({}, '') == ''
    assert _program_leadership_line({}, '   ') == ''


def test_program_leadership_line_none_text_is_safe():
    """(d) `None`/missing `text` is safe -- falls back to fields exactly
    like an empty string does (#529 round 3)."""
    assert _program_leadership_line({'role': 'Director'}, None) == 'Director'
    assert _program_leadership_line({}, None) == ''


def test_program_leadership_line_none_field_values_are_safe():
    fields = {'role': None, 'program_name': None, 'institution': None,
              'start_date': None, 'end_date': None}
    assert _program_leadership_line(fields, None) == ''
    assert _program_leadership_line(fields, '') == ''


def test_training_grant_rows_full_fields():
    fields = {'agency': 'National Test Institute', 'grant_number': 'T32-999',
              'role': 'Mentor', 'grant_title': 'Test Training Program',
              'start_date': '2018', 'end_date': '2021'}
    assert _training_grant_rows(fields) == [
        ('Award Source (funding agency, type of grant):',
         'National Test Institute (T32-999) (Mentor)'),
        ('Project title:', 'Test Training Program'),
        ('Duration of support (mm/yyyy-mm/yyyy):', '2018-2021'),
    ]


def test_training_grant_rows_grant_number_already_in_agency_is_not_repeated():
    fields = {'agency': 'National Test Institute T32-999', 'grant_number': 'T32-999'}
    assert _training_grant_rows(fields)[0] == (
        'Award Source (funding agency, type of grant):',
        'National Test Institute T32-999')


def test_training_grant_rows_title_precedence_grant_title_then_title():
    assert _training_grant_rows({'grant_title': 'A', 'title': 'B'})[1] == \
        ('Project title:', 'A')
    assert _training_grant_rows({'title': 'B'})[1] == ('Project title:', 'B')


def test_training_grant_rows_none_values_are_safe():
    fields = {'agency': None, 'grant_number': None, 'role': None,
              'grant_title': None, 'title': None, 'start_date': None, 'end_date': None}
    assert _training_grant_rows(fields) == [
        ('Award Source (funding agency, type of grant):', ''),
        ('Project title:', ''),
        ('Duration of support (mm/yyyy-mm/yyyy):', ''),
    ]


def test_training_grant_rows_render_a_stated_length_when_there_are_no_dates():
    """N2 shares the grant table's fallback to a stated length (#2094)."""
    text = 'Invented Training Grant\nDuration of support: | 2 years'
    assert _training_grant_rows({'agency': 'Invented Fund'}, text)[2] == (
        'Duration of support (mm/yyyy-mm/yyyy):', '2 years')
    assert _training_grant_rows({'start_date': '2018', 'end_date': '2021'}, text)[2][1] == '2018-2021'


def test_training_grant_is_sparse_true_when_no_identifying_field():
    assert _training_grant_is_sparse({}) is True
    assert _training_grant_is_sparse({'role': 'Mentor'}) is True


def test_training_grant_is_sparse_false_when_any_identifying_field_present():
    assert _training_grant_is_sparse({'grant_number': 'T32-1'}) is False
    assert _training_grant_is_sparse({'agency': 'A'}) is False
    assert _training_grant_is_sparse({'grant_title': 'A'}) is False


# --- N2: the person a grant's own line labels (#1710 residual 1) -------------------

_AWARD_SOURCE_LABEL = 'Award Source (funding agency, type of grant):'


def _award_source(fields: dict, text: str) -> str:
    return dict(_training_grant_rows(fields, text))[_AWARD_SOURCE_LABEL]


@pytest.mark.parametrize('line, phrase', [
    ('Primary Mentor to Jordan Testperson, MD, PhD\t2019-2021',
     'Primary Mentor to Jordan Testperson, MD, PhD'),
    ('Mentor to Jordan Testperson\tInvented Agency Name', 'Mentor to Jordan Testperson'),
    ('Primary  Mentor to Jordan Testperson', 'Primary Mentor to Jordan Testperson'),
    ('Mentor to Dr. Alex Bo Inventedname Madeup', 'Mentor to Dr. Alex Bo Inventedname Madeup'),
    ('Co-Mentor for Dr. Alex Inventedname', 'Co-Mentor for Dr. Alex Inventedname'),
    ('Mentor to Jordan Testperson, MHS\t2019', 'Mentor to Jordan Testperson, MHS'),
    ('Mentor to Jordan Testperson, RD, PhD', 'Mentor to Jordan Testperson, RD, PhD'),
    ('Mentor to Jordan Testperson, BSN', 'Mentor to Jordan Testperson, BSN'),
    ('Mentor to Jordan Testperson, MSCI', 'Mentor to Jordan Testperson, MSCI'),
    ('Mentor to Jordan Testperson, MSN', 'Mentor to Jordan Testperson, MSN'),
    ('Mentor to Jordan Testperson, MSc', 'Mentor to Jordan Testperson, MSc'),
    ('Mentor to Jordan Testperson, MD, MBA', 'Mentor to Jordan Testperson, MD, MBA'),
    ('Mentor to Jordan Testperson, MASS Invented', 'Mentor to Jordan Testperson'),
    ('Sponsor to Sam Placeholder.', 'Sponsor to Sam Placeholder'),
    ('PI Name: Riley Fictional', 'PI Name: Riley Fictional'),
    ('PI  Name: Riley Fictional', 'PI Name: Riley Fictional'),
    ('PI : Riley Fictional', 'PI: Riley Fictional'),
    ('Principal investigator: Casey Madeup PhD, Department of Invention',
     'Principal investigator: Casey Madeup PhD, Department of Invention'),
    ('Trainees: Morgan Sample and Taylor Example', 'Trainees: Morgan Sample and Taylor Example'),
    ('Post-doctoral trainee: Morgan Sample', 'Post-doctoral trainee: Morgan Sample'),
    ('Mentee: Morgan Sample', 'Mentee: Morgan Sample'),
    ('Fellow: Morgan Sample', 'Fellow: Morgan Sample'),
    ('Scholars: Morgan Sample', 'Scholars: Morgan Sample'),
    ('Awardee: Morgan Sample', 'Awardee: Morgan Sample'),
])
def test_training_grant_rows_name_the_person_the_line_labels(line, phrase):
    """The label and the name, as the line writes them, join Award Source;
    with no role they make the parenthetical."""
    assert _award_source({'agency': 'Invented Fund'}, f'Invented Fund\t{line}') == (
        f'Invented Fund ({phrase})')


def test_training_grant_rows_labelled_person_replaces_the_role_it_contains():
    fields = {'agency': 'Invented Fund', 'role': 'Postdoctoral Fellow'}
    text = ('Invented Fund  $5,000\tPI: Jordan Testperson, Postdoctoral Fellow\t'
            'Mentor: Alex Inventedname')
    assert _award_source(fields, text) == (
        'Invented Fund (PI: Jordan Testperson, Postdoctoral Fellow)')


def test_training_grant_rows_labelled_person_follows_a_role_it_does_not_contain():
    fields = {'agency': 'Invented Institutes', 'grant_number': 'K12-000',
              'role': 'Core Faculty, Mentor'}
    text = 'Invented Career Program\tPI: Riley Fictional, MD and Casey Madeup, MD'
    assert _award_source(fields, text) == (
        'Invented Institutes (K12-000) (Core Faculty, Mentor; '
        'PI: Riley Fictional, MD and Casey Madeup, MD)')
    # A role is replaced only by phrases holding its words, not its letters.
    assert _award_source({'agency': 'Invented Fund', 'role': 'PI'}, 'Trainee: Jordan Pinvented') == (
        'Invented Fund (PI; Trainee: Jordan Pinvented)')


def test_training_grant_rows_with_no_agency_the_people_make_the_cell():
    text = 'Invented Study\tPI: Riley Fictional'
    assert _award_source({'grant_title': 'Invented Study'}, text) == '(PI: Riley Fictional)'


@pytest.mark.parametrize('line', [
    'Mentor: Alex Inventedname',               # "Mentor:" names the owner, never added
    'pi: Alex Inventedname',                   # "PI" is a label in capitals only
    'API: Alex Inventedname',                  # a label inside a word
    'Mentor for the invented program',         # a lower-case word after "for" names nobody
    'Dementor to Alex Inventedname',           # "mentor" inside a word
    'Trainee: n/a',
    'Trainee: N/A',                            # no capitalised word of two letters
    'Trainee: none listed',
    'Trainee: 2019-2021',
])
def test_training_grant_rows_add_no_person_without_a_label_and_a_name(line):
    assert _award_source({'agency': 'Invented Fund', 'role': 'Mentor'},
                         f'Invented Fund\t{line}') == 'Invented Fund (Mentor)'


def test_training_grant_rows_add_no_person_a_cell_already_shows():
    fields = {'agency': 'Invented Fund', 'grant_title': 'Invented Award to Jordan Testperson'}
    assert _award_source(fields, 'Invented Fund\tTrainee: Jordan Testperson') == 'Invented Fund'
    fields = {'agency': 'Invented Fund', 'role': 'Mentor to Jordan Testperson'}
    assert _award_source(fields, 'Invented Fund\tPI: Jordan Testperson') == (
        'Invented Fund (Mentor to Jordan Testperson)')


@pytest.mark.parametrize('line, name', [
    ('PI: Jordan Testperson, 2019-2021', 'Jordan Testperson'),
    ('PI: Jordan Testperson (7/2019-6/2021)', 'Jordan Testperson'),
    ('PI: Jordan Testperson; Mentor: Alex Inventedname', 'Jordan Testperson'),
    ('PI: Jordan Testperson.   Invented Fund Two', 'Jordan Testperson'),
    ('PI: Jordan Testperson | Invented Fund Two', 'Jordan Testperson'),
    ('PI: Jordan Testperson “Invented Study”', 'Jordan Testperson'),
    ('PI: Jordan Testperson, MD)', 'Jordan Testperson, MD'),
    ('PI: Jordan Testperson (Invented Lab)', 'Jordan Testperson (Invented Lab)'),
])
def test_training_grant_rows_labelled_name_stops_where_the_name_ends(line, name):
    assert _award_source({'agency': 'Invented Fund'}, f'Invented Fund\t{line}') == (
        f'Invented Fund (PI: {name})')


def test_training_grant_rows_name_each_labelled_person_once():
    text = ('Invented Fund\tPI: Jordan Testperson\tPrimary Mentor to Jordan Testperson\t'
            'Trainee: Sam Placeholder')
    assert _award_source({'agency': 'Invented Fund'}, text) == (
        'Invented Fund (PI: Jordan Testperson; Trainee: Sam Placeholder)')


def test_training_grant_rows_read_the_record_line_over_the_entry_text():
    """A record of a split entry reads only its own line for the person
    (`record_line`); the entry's text, every sibling's line, still feeds the
    Duration fallback (#2094)."""
    text = 'PI: Sam Placeholder\tPI: Morgan Sample\nDuration of support: | 2 years'
    rows = dict(_training_grant_rows({'agency': 'Invented Fund'}, text, 'PI: Morgan Sample'))
    assert rows[_AWARD_SOURCE_LABEL] == 'Invented Fund (PI: Morgan Sample)'
    assert rows['Duration of support (mm/yyyy-mm/yyyy):'] == '2 years'
    assert _award_source({'agency': 'Invented Fund'}, 'PI: Sam Placeholder') == (
        'Invented Fund (PI: Sam Placeholder)')
    assert dict(_training_grant_rows({'agency': 'Invented Fund'}, text, ''))[
        _AWARD_SOURCE_LABEL] == 'Invented Fund'


_TWO_COLUMN_GRANT = ('Award Source: | Invented Fund\nName of Principal Investigator: | {name}\n'
                     'Your role* | Co-Mentor\n{amount}')


@pytest.mark.parametrize('name, amount, added', [
    ('Jordan Testperson, PhD', '', '; Principal Investigator: Jordan Testperson, PhD'),
    ('Jordan Testperson', 'Amount | 25,000',
     '; Principal Investigator: Jordan Testperson; Amount: 25,000'),
    ('', 'Total Award Amount: | $1,000,000M', '; Total Award Amount: $1,000,000M'),
    ('', 'Amount | ', ''),                      # both cells empty: the next row is no name
    ('', 'Amount | 3 awards', ''),              # a cell that holds more than an amount
])
def test_training_grant_rows_read_a_two_column_table(name, amount, added):
    """#2292: the value of a label is the next cell of its own row."""
    text = _TWO_COLUMN_GRANT.format(name=name, amount=amount)
    fields = {'agency': 'Invented Fund', 'role': 'Co-Mentor'}
    assert _award_source(fields, text) == f'Invented Fund (Co-Mentor{added})'


def test_training_grant_rows_empty_name_cell_beside_another_label():
    text = 'PI: | Your role: | Co-Mentor'
    assert _award_source({'agency': 'Invented Fund', 'role': 'Co-Mentor'}, text) == (
        'Invented Fund (Co-Mentor)')


def test_training_grant_rows_prefer_the_stage_4_total_over_the_amount_row():
    fields = {'agency': 'Invented Fund', 'total_funding': '60000'}
    assert _award_source(fields, 'Amount | 25,000') == 'Invented Fund (Total award: $60,000)'
    assert _award_source({'agency': 'Invented Fund', 'grant_title': 'Award of 25,000'},
                         'Amount | 25,000') == 'Invented Fund'


# --- N2 widened (#1710, owner ruling 2026-11-06): mm/yyyy, no invented Present,
# --- and M2's PI, total and notes in Award Source -----------------------------

_DURATION_LABEL = 'Duration of support (mm/yyyy-mm/yyyy):'


def _duration(fields: dict, text: str = '') -> str:
    return dict(_training_grant_rows(fields, text))[_DURATION_LABEL]


def test_training_grant_rows_print_the_months_a_grant_states():
    fields = {'agency': 'Invented Fund', 'start_date': '2000-11', 'end_date': '2002-06'}
    assert _duration(fields) == '11/2000-06/2002'
    # A year gains no month: a year range stays years, a year start's month end its year.
    assert _duration({'agency': 'Invented Fund', 'start_date': '2018', 'end_date': '2021'}) == '2018-2021'
    assert _duration({'agency': 'Invented Fund', 'start_date': '2016', 'end_date': '2018-06'}) == '2016-2018'


@pytest.mark.parametrize('start, end, text, expected', [
    # A start alone whose text closes it is that start alone, never "-Present".
    ('2014', '', 'Invented Fund\tInvented Award\t2014', '2014'),
    ('FY07', '', 'Invented Fund\tInvented Award\tFY07', 'FY07'),
    ('2014-09', '', 'Invented Fund\tInvented Award\t09/2014', '09/2014'),
    # Present only where the record says so: its text leaves the year open, or
    # the stored end is present/current/ongoing.
    ('2014', '', 'Invented Fund\tInvented Award\t2014-', '2014-Present'),
    ('2014', '', 'Invented Fund\tInvented Award\t2014 - present', '2014-Present'),
    ('2014', 'present', 'Invented Fund\tInvented Award\t2014', '2014-Present'),
    ('2014', 'current', 'Invented Fund\tInvented Award\t2014', '2014-Present'),
    ('2014', 'ongoing', 'Invented Fund\tInvented Award\t2014', '2014-Present'),
])
def test_training_grant_rows_print_present_only_when_the_record_says_so(start, end, text, expected):
    assert _duration({'agency': 'Invented Fund', 'start_date': start, 'end_date': end}, text) == expected


def test_training_grant_rows_add_the_pi_the_total_and_the_notes_after_the_role():
    fields = {'agency': 'Invented Fund', 'role': 'Mentor', 'pi_name': 'Riley Fictional',
              'total_funding': '60000', 'notes': 'Invented Bridge Track'}
    assert _award_source(fields, 'Invented Fund\tInvented Study') == (
        'Invented Fund (Mentor; PI: Riley Fictional; Total award: $60,000; Invented Bridge Track)')
    # With no role or agency they make the parenthetical alone.
    assert _award_source({'grant_title': 'Invented Study', 'total_funding': 1500}, 'Invented Study') == (
        '(Total award: $1,500)')


@pytest.mark.parametrize('line, label', [
    ('Invented Fund\tTotal Grant Amount: $60,000', 'Total Grant Amount'),
    ('Invented Fund\tTotal  Grant Amount: $60,000', 'Total Grant Amount'),
    ('Invented Fund | Award amount:  60,000.00', 'Award amount'),
    ('Invented Fund\tDirect: $40,000; Total: $60,000', 'Total'),
    # No colon label in the amount's own cell: M2's label.
    ('Invented Fund\tDirect Costs: $40,000', 'Total award'),
    ('Invented Fund\tTotal Grant Amount:\t$60,000', 'Total award'),
    ('Invented Fund\t$60,000', 'Total award'),
])
def test_training_grant_rows_write_the_total_under_the_label_its_cell_gives(line, label):
    assert _award_source({'agency': 'Invented Fund', 'total_funding': 60000}, line) == (
        f'Invented Fund ({label}: $60,000)')


def test_training_grant_rows_read_the_total_label_off_the_record_line_and_a_short_amount():
    """A record of a split entry takes its own line's label, not a sibling's,
    and a three-digit amount has a label as much as a long one."""
    text = 'Invented Fund A\tAward Amount: $60,000\nInvented Fund B\tTotal: $60,000'
    rows = dict(_training_grant_rows({'agency': 'Invented Fund B', 'total_funding': 60000}, text,
                                     'Invented Fund B\tTotal: $60,000'))
    assert rows[_AWARD_SOURCE_LABEL] == 'Invented Fund B (Total: $60,000)'
    assert _award_source({'agency': 'Invented Fund', 'total_funding': 500},
                         'Invented Fund\tStipend: $500') == 'Invented Fund (Stipend: $500)'


def test_training_grant_rows_write_the_notes_verbatim_however_long():
    notes = ' '.join(f'Invented{n}' for n in range(40))
    assert _award_source({'agency': 'Invented Fund', 'notes': notes}, 'Invented Fund') == (
        f'Invented Fund ({notes})')


def test_training_grant_rows_never_name_the_cv_owner_as_pi():
    fields = {'agency': 'Invented Fund', 'role': 'Mentor', 'pi_name': 'R. Fictional'}
    rows = dict(_training_grant_rows(fields, 'Invented Fund', None, 'Riley Fictional'))
    assert rows[_AWARD_SOURCE_LABEL] == 'Invented Fund (Mentor)'
    # Another person who shares the owner's given name is a PI.
    fields['pi_name'] = 'Riley Othername'
    rows = dict(_training_grant_rows(fields, 'Invented Fund', None, 'Riley Fictional'))
    assert rows[_AWARD_SOURCE_LABEL] == 'Invented Fund (Mentor; PI: Riley Othername)'


@pytest.mark.parametrize('fields, line, expected', [
    # The PI a #2108 labelled phrase already names.
    ({'pi_name': 'Riley Fictional'}, 'Invented Fund\tPI Name: Riley Fictional',
     'Invented Fund (PI Name: Riley Fictional)'),
    # A total whose digits a cell already writes, cents or not.
    ({'grant_title': 'Invented Award of $60,000', 'total_funding': '60000.50'}, 'Invented Fund',
     'Invented Fund'),
    # Notes whose every word a cell or an earlier phrase already holds.
    ({'grant_title': 'Invented Study', 'notes': 'Invented study'}, 'Invented Fund', 'Invented Fund'),
    ({'notes': 'Invented Fund'}, 'Invented Fund', 'Invented Fund'),
    ({'start_date': '2018', 'end_date': '2021', 'notes': '2018-2021'}, 'Invented Fund',
     'Invented Fund'),
    ({'pi_name': 'Riley Fictional', 'notes': 'PI: Riley Fictional'}, 'Invented Fund',
     'Invented Fund (PI: Riley Fictional)'),
    ({'total_funding': '60000', 'notes': 'Total award $60,000'}, 'Invented Fund',
     'Invented Fund (Total award: $60,000)'),
    # Only M2's three names are read, never a look-alike key.
    ({'pi': 'Riley Fictional', 'principal_investigator': 'Casey Madeup', 'amount': '5000',
      'annual_funding': '5000', 'remarks': 'Invented remark'}, 'Invented Fund', 'Invented Fund'),
    # Blank values add nothing.
    ({'pi_name': ' ', 'total_funding': None, 'notes': ''}, 'Invented Fund', 'Invented Fund'),
])
def test_training_grant_rows_add_no_value_a_cell_already_shows(fields, line, expected):
    assert _award_source({'agency': 'Invented Fund', **fields}, line) == expected


# --- N2: an entry that is not a grant (#1710 residual 4) ---------------------------

@pytest.mark.parametrize('fields, line', [
    ({'grant_title': 'Invented Graduate Program'}, 'Invented Graduate Program'),
    ({'agency': 'Invented University'}, 'Invented University'),
    ({'agency': 'Invented University (Invented College)'},
     'Invented University (Invented College)'),
    ({'title': 'Ninth Street Invented Center'}, 'Ninth Street Invented Center'),
    # M2's PI, total and notes (#1710) do not move a program to a table: their
    # labels are not the line's words.
    ({'grant_title': 'Invented Graduate Program', 'pi_name': 'Riley Fictional',
      'notes': 'Invented remark', 'total_funding': 'n/a'}, 'Invented Graduate Program'),
])
def test_n2_entry_with_no_number_grant_word_or_funder_is_not_grant_shaped(fields, line):
    assert _training_grant_is_not_grant_shaped(fields, line) is True


@pytest.mark.parametrize('fields, line', [
    ({'grant_title': 'Invented Program', 'grant_number': '0001'}, 'Invented Program 0001'),
    ({'grant_title': 'Invented T32 Program'}, 'Invented T32 Program'),
    ({'grant_title': 'Invented Training Grant'}, 'Invented Training Grant'),
    ({'grant_title': 'Invented Award Program'}, 'Invented Award Program'),
    ({'grant_title': 'Invented NRSA Program'}, 'Invented NRSA Program'),
    ({'grant_title': 'Invented Program'}, 'Invented Program funding'),
    ({'grant_title': 'Invented Program'}, 'Invented Program, NINDS'),
    ({'grant_title': 'Invented Program'}, 'Invented Program, NIH'),
    ({'grant_title': 'Invented Program'}, 'Invented Program $5,000'),
    ({'grant_title': 'Invented Scholars Program'}, 'Invented Scholars Program'),
    ({'grant_title': 'Invented Program'}, 'Invented Program, funded 2019'),
    ({'grant_title': 'Invented Program', 'title': 'Invented Fellowship'}, 'Invented Program'),
    ({'agency': 'Invented Foundation'}, 'Invented Foundation Invented Program'),
    ({'grant_title': 'Invented Program', 'agency': 'Invented Program'}, 'Invented Program'),
    ({'title': 'Invented Program', 'agency': 'Invented Program'}, 'Invented Program'),
    ({'grant_title': 'Invented Program', 'role': 'Mentor'}, 'Invented Program'),
    ({'grant_title': 'Invented Program', 'start_date': '2019', 'end_date': '2021'},
     'Invented Program 2019-2021'),
    ({'grant_title': 'Invented Program', 'end_date': '2021'}, 'Invented Program 2021'),
    ({'grant_title': 'Invented Program', 'start_date': '2019'}, 'Invented Program 2019'),
    ({}, '  '),
])
def test_n2_entry_with_a_number_grant_word_or_funder_stays_a_grant(fields, line):
    """Each inverse risk: a grant number; a grant word in the line, or in a
    title the table does not show; a funder (an agency that is not the line
    itself, or one with a title); a date, which fills the table's duration; a
    cell word the line does not hold, which the line route would drop; or no
    line at all."""
    assert _training_grant_is_not_grant_shaped(fields, line) is False


# --- N1/N2: rendering into their template slots (#529) ---------------------------

def _n1(**fields) -> dict:
    text = fields.pop('text', 'N1 entry')
    return {'taxonomy_code': 'N1', 'text': text, 'extracted_fields': fields}


def _n2(**fields) -> dict:
    text = fields.pop('text', 'N2 entry')
    return {'taxonomy_code': 'N2', 'text': text, 'extracted_fields': fields}


def test_n1_missing_anchor_falls_back_to_mentoring_header(caplog):
    """Blank Document() with only MENTORING: warning emitted, the entry
    still renders (as a fallback line), nothing raised (#529)."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")

    with caplog.at_level(logging.WARNING, logger=MENTORING_LOGGER):
        gen._fill_mentoring({'N1': [_n1()]})

    assert [w.getMessage() for w in _warnings(caplog, MENTORING_LOGGER)] == [
        "Mentoring: 'Leadership and mentoring in programs (Describe "
        "activity; include dates)' heading not found; 1 entries rendered "
        "under MENTORING instead"]
    assert _body_after(gen.doc, "MENTORING", 1) == [('p', 'N1 entry')]


def test_n2_missing_anchor_falls_back_to_mentoring_header(caplog):
    """Same fallback shape as N1, for the table-shaped code (#529)."""
    gen = _new_generator()
    gen.doc.add_paragraph("MENTORING")

    with caplog.at_level(logging.WARNING, logger=MENTORING_LOGGER):
        gen._fill_mentoring({'N2': [_n2(agency='National Test Institute')]})

    assert [w.getMessage() for w in _warnings(caplog, MENTORING_LOGGER)] == [
        "Mentoring: 'Institutional Training Grants and Mentored Trainee "
        "Grants' heading not found; 1 entries rendered under MENTORING "
        "instead"]
    assert len(gen.doc.tables) == 1
    assert gen.doc.tables[0].rows[0].cells[1].text == 'National Test Institute'


def test_n1_real_template_three_lines_in_order_text_verbatim_and_fallback():
    """(c) Real template: three N1 entries land after "Leadership and
    mentoring in programs..." in input order (#529). The first two render
    their own `text` verbatim -- unshortened, even though the second's
    fields alone would describe less -- and the third has no `text` at all
    so it falls back to its non-empty fields joined with ', ' (#529
    round 3)."""
    gen = _template_generator()
    entries_by_code = {
        'N1': [
            _n1(role='Director', text='Directed the Scholars Program from 2015-2020.'),
            _n1(program_name='Scholars Program', institution='Test University',
                text='Served as a mentor to junior faculty in the program.'),
            _n1(role='Advisor', institution='Test University', text=''),
        ],
    }

    gen._fill_mentoring(entries_by_code)

    assert _body_after(gen.doc, N1_HEADING, 3) == [
        ('p', 'Directed the Scholars Program from 2015-2020.'),
        ('p', 'Served as a mentor to junior faculty in the program.'),
        ('p', 'Advisor, Test University'),
    ]
    assert gen.stats['entries_inserted'] == 3


def test_n1_entry_with_empty_text_and_no_fields_inserts_no_blank_line():
    """An N1 entry with nothing to say -- empty `text`, no populated fields --
    must not become a blank paragraph under the heading (#529 round 3). The
    `if line:` guard in `_fill_program_leadership` is what keeps it out; the
    two real entries around it still render, in order, and the counter only
    counts what was written."""
    gen = _template_generator()
    entries_by_code = {
        'N1': [
            _n1(text='First real line.'),
            _n1(text='', role='', program_name=None),
            _n1(text='Second real line.'),
        ],
    }

    gen._fill_mentoring(entries_by_code)

    assert _body_after(gen.doc, N1_HEADING, 2) == [
        ('p', 'First real line.'),
        ('p', 'Second real line.'),
    ]
    assert gen.stats['entries_inserted'] == 2


def test_n2_real_template_tables_in_order_placeholder_removed_sparse_as_line():
    """Real template: two N2 entries -> placeholder table gone, two 3-row
    tables land AFTER the instruction paragraph ("Duplicate table below
    as needed...") in input order with a spacer between -- heading ->
    instruction -> tables, the template's own order (#529 round 2, F1;
    was between the heading and the instruction before this fix). A
    third, sparse entry renders as one plain line and adds no table.
    No N3A/N3B/N4 entries here, so both mentee placeholders stay (#1942)."""
    gen = _template_generator()
    template_tables = len(gen.doc.tables)
    entries_by_code = {
        'N2': [
            _n2(grant_title='Test Training Program A', agency='National Test Institute',
                grant_number='T32-100', role='Mentor', start_date='2018', end_date='2021'),
            _n2(title='Test Training Program B', agency='Regional Test Foundation',
                start_date='2020', end_date='2023'),
            _n2(text='A sparse training-grant line with no identifying field.'),
        ],
    }

    gen._fill_mentoring(entries_by_code)

    n2_region = _body_after(gen.doc, N2_HEADING, 6)
    assert n2_region[0] == ('p', N2_INSTRUCTION)
    assert n2_region[1] == ('tbl', 'National Test Institute (T32-100) (Mentor)')
    assert n2_region[2] == ('p', '')
    assert n2_region[3] == ('tbl', 'Regional Test Foundation')
    assert n2_region[4] == ('p', '')
    assert n2_region[5] == (
        'p', 'A sparse training-grant line with no identifying field.')
    body = list(gen.doc.element.body)
    instruction_idx = next(
        i for i, el in enumerate(body) if el.tag == qn('w:p')
        and Paragraph(el, gen.doc).text.strip() == N2_INSTRUCTION)
    table_a = Table(body[instruction_idx + 1], gen.doc)
    assert [row.cells[1].text for row in table_a.rows] == [
        'National Test Institute (T32-100) (Mentor)', 'Test Training Program A', '2018-2021']
    # N2's own placeholder out, two grant tables in; the sparse entry built
    # none; both mentee placeholders stay (no mentees at all, #1942).
    assert len(gen.doc.tables) == template_tables - 1 + 2
    assert sum(t.rows[0].cells[0].text.strip() == 'Name' for t in gen.doc.tables) == 2
    assert gen.stats['tables_populated'] == 2
    assert gen.stats['entries_inserted'] == 3


def test_n2_real_template_tables_after_heading_when_instruction_paragraph_missing():
    """F1 fallback (#529 round 2): with the instruction paragraph absent
    from the template, N2's tables anchor on the heading itself instead of
    raising or landing under the wrong content."""
    gen = _template_generator()
    instruction_idx = next(
        i for i, p in enumerate(gen.doc.paragraphs)
        if p.text.strip() == N2_INSTRUCTION)
    instruction_element = gen.doc.paragraphs[instruction_idx]._element
    instruction_element.getparent().remove(instruction_element)
    assert gen._find_paragraph_exact(N2_INSTRUCTION) is None

    gen._fill_mentoring({'N2': [_n2(agency='National Test Institute')]})

    assert _body_after(gen.doc, N2_HEADING, 1) == [('tbl', 'National Test Institute')]


def test_n2_foreign_table_after_heading_survives_the_shape_guard():
    """Shape guard, negative path (#529 round 2, F3): a table that does not
    look like N2's own placeholder is never removed, even though it is the
    first (and only) table `_first_table_after` finds; the new N2 table is
    inserted ahead of it, after the heading."""
    gen = _new_generator()
    gen.doc.add_paragraph(N2_HEADING)
    foreign = gen.doc.add_table(rows=5, cols=2)
    foreign.rows[0].cells[0].text = 'Something else:'
    assert not _looks_like_training_grant_table(foreign)

    gen._fill_mentoring({'N2': [_n2(agency='National Test Institute')]})

    assert len(gen.doc.tables) == 2
    # New N2 table, its spacer paragraph, then the foreign table -- still
    # there, unharmed.
    region = _body_after(gen.doc, N2_HEADING, 3)
    assert region[0] == ('tbl', 'National Test Institute')
    assert region[1] == ('p', '')
    assert region[2] == ('tbl', '')
    tables_by_label = {t.rows[0].cells[0].text: t for t in gen.doc.tables}
    assert 'Something else:' in tables_by_label
    assert len(tables_by_label['Something else:'].rows) == 5


def test_n2_table_renders_the_duration_line_span_from_the_entry_text():
    """The N2 table writer hands the entry's text to the Duration fallback
    (#2094): no dates, no `duration` key, only a span on the entry's own
    Duration line, and the rendered cell still reads that span."""
    gen = _new_generator()
    gen.doc.add_paragraph(N2_HEADING)
    entry = _n2(agency='Invented Training Fund',
                text='Invented Training Grant\nDuration of support: | 3 years')

    gen._fill_mentoring({'N2': [entry]})

    (table,) = gen.doc.tables
    assert [(r.cells[0].text, r.cells[1].text) for r in table.rows][2] == (
        'Duration of support (mm/yyyy-mm/yyyy):', '3 years')


def test_n2_real_template_names_labelled_trainees_and_lines_a_program():
    """#1710, through `_fill_mentoring`: a grant held for a trainee names the
    trainee in Award Source as the line labels them; a program that is not
    a grant renders as its own line in N2's slot, not a 3-row table; a
    "Mentor:" name stays out of every cell. Title and Duration are as before."""
    gen = _template_generator()
    template_tables = len(gen.doc.tables)
    entries_by_code = {'N2': [
        _n2(agency='Invented Institute on Aging', grant_number='K01AG000000',
            start_date='2019', end_date='2021',
            text=('Invented Institute on Aging K01AG000000\t'
                  'Primary Mentor to Jordan Testperson, PhD')),
        _n2(grant_title='Invented Graduate Program', text='Invented Graduate Program'),
        _n2(agency='Invented Fund', role='Postdoctoral Fellow', grant_title='Invented Study',
            text='Invented Fund\tInvented Study\tPI: Riley Fictional, Postdoctoral Fellow\t'
                 'Mentor: Alex Inventedname'),
    ]}

    gen._fill_mentoring(entries_by_code)

    assert _body_after(gen.doc, N2_HEADING, 6) == [
        ('p', N2_INSTRUCTION),
        ('tbl', 'Invented Institute on Aging (K01AG000000) '
                '(Primary Mentor to Jordan Testperson, PhD)'),
        ('p', ''),
        ('p', 'Invented Graduate Program'),
        ('tbl', 'Invented Fund (PI: Riley Fictional, Postdoctoral Fellow)'),
        ('p', ''),
    ]
    body = list(gen.doc.element.body)
    instruction_idx = next(
        i for i, el in enumerate(body) if el.tag == qn('w:p')
        and Paragraph(el, gen.doc).text.strip() == N2_INSTRUCTION)
    assert [[row.cells[1].text for row in Table(body[instruction_idx + offset], gen.doc).rows][1:]
            for offset in (1, 4)] == [['', '2019-2021'], ['Invented Study', '']]
    assert not any('Inventedname' in cell.text for t in gen.doc.tables
                   for row in t.rows for cell in row.cells)
    assert len(gen.doc.tables) == template_tables - 1 + 2
    assert gen.stats['tables_populated'] == 2
    assert gen.stats['entries_inserted'] == 3


def _last_stage4_record(text: str, own_line: str | None, **fields) -> dict:
    """The last of stage 4's records after fan-out: the parent's whole text,
    its own line under `LAST_STAGE4_RECORD` (None when it has none)."""
    return {'taxonomy_code': 'N2', 'text': text, 'extracted_fields': fields,
            LAST_STAGE4_RECORD: {'key': 'records', 'index': 1, 'count': 2, OWN_TEXT_KEY: own_line}}


def test_n2_split_record_reads_only_its_own_line():
    """A fan-out's last record carries every sibling's line as its text. The
    person it names and the line it renders as are its own line's; with no
    line of its own it names nobody, never a sibling's person, and keeps
    its table."""
    gen = _new_generator()
    gen.doc.add_paragraph(N2_HEADING)
    whole = 'Invented Fund A\tPI: Sam Placeholder\tInvented Fund B\tPI: Morgan Sample'
    entries = [
        _last_stage4_record(whole, 'Invented Fund B\tPI: Morgan Sample', agency='Invented Fund B'),
        _last_stage4_record(whole, None, agency='Invented Fund B'),
        _last_stage4_record('Invented Program A\tInvented Program B', 'Invented Program B',
                            grant_title='Invented Program B'),
    ]

    gen._fill_mentoring({'N2': entries})

    assert _body_after(gen.doc, N2_HEADING, 5) == [
        ('tbl', 'Invented Fund B (PI: Morgan Sample)'),
        ('p', ''),
        ('tbl', 'Invented Fund B'),
        ('p', ''),
        ('p', 'Invented Program B'),
    ]


def _cell_text(cell) -> str:
    """A cell's text with its tracked insertions (`w:ins`) read too."""
    return ''.join(t.text or '' for t in cell._tc.iter(qn('w:t')))


@pytest.mark.parametrize('cv_owner, document_uid', [
    ({'first_name': 'Riley', 'last_name': 'Fictional'}, 'TESTAA'),
    ({}, '2015_Fictional'),   # no owner record: its name read off the uid
])
def test_n2_generate_prints_months_no_invented_present_and_never_the_owner_as_pi(
        tmp_path, cv_owner, document_uid):
    """#1710 through the call the pipeline makes, `generate()`: its section
    dispatch hands `_fill_mentoring` the CV owner, so a `pi_name` that names
    the owner adds no PI; the total takes the label the grant's own line
    gives it, the notes follow; Duration prints the months a grant states,
    and a lone start its text closes prints alone."""
    entries = [
        {'taxonomy_code': 'N2', 'element_idx_start': 10,
         'text': 'Invented Institute T32XX000000\tInvented Scholars Program\t'
                 'Total Grant Amount: $250,000\t09/2010-08/2015',
         'extracted_fields': {'agency': 'Invented Institute', 'grant_number': 'T32XX000000',
                              'grant_title': 'Invented Scholars Program', 'role': 'Mentor',
                              'pi_name': 'R. Fictional', 'total_funding': '250000',
                              'notes': 'Invented Bridge Track', 'start_date': '2010-09',
                              'end_date': '2015-08'}},
        {'taxonomy_code': 'N2', 'element_idx_start': 12,
         'text': 'Invented Foundation\tInvented Bridge Award\t2014',
         'extracted_fields': {'agency': 'Invented Foundation', 'grant_title': 'Invented Bridge Award',
                              'start_date': '2014'}},
    ]
    source, target = tmp_path / 'in.json', tmp_path / 'out.docx'
    source.write_text(json.dumps({'document_uid': document_uid, 'entries': entries,
                                  'cv_owner': cv_owner}))

    WCMTemplateGenerator(verbose=False).generate(str(source), str(target), research_summary_path=None)

    tables = [[(_cell_text(row.cells[0]), _cell_text(row.cells[1])) for row in table.rows]
              for table in Document(str(target)).tables
              if table.rows and _cell_text(table.rows[0].cells[0]) == _AWARD_SOURCE_LABEL]
    assert tables == [
        [(_AWARD_SOURCE_LABEL, 'Invented Institute (T32XX000000) (Mentor; Total Grant Amount: '
                               '$250,000; Invented Bridge Track)'),
         ('Project title:', 'Invented Scholars Program'), (_DURATION_LABEL, '09/2010-08/2015')],
        [(_AWARD_SOURCE_LABEL, 'Invented Foundation'), ('Project title:', 'Invented Bridge Award'),
         (_DURATION_LABEL, '2014')],
    ]


def test_n2_sparse_entry_with_no_text_inserts_no_blank_line():
    """The line route writes nothing for an entry with no text, as before
    #1710 moved it below the route choice: no blank paragraph, no count."""
    gen = _new_generator()
    gen.doc.add_paragraph(N2_HEADING)

    gen._fill_mentoring({'N2': [_n2(text='', role='Mentor')]})

    assert len(gen.doc.paragraphs) == 1
    assert gen.stats['entries_inserted'] == 0


def test_n2_real_template_no_entries_leaves_the_region_unchanged():
    """With NO N2 entries the placeholder table stays (#1942, reversing
    #529 round 2 F3's removal with no entries), and every element of the
    MENTORING -> Mentees body region is untouched at the XML level."""
    from lxml import etree

    def region_elements(doc):
        body = list(doc.element.body)
        start = next(i for i, el in enumerate(body) if el.tag == qn('w:p')
                     and Paragraph(el, doc).text.strip() == 'MENTORING')
        end = next(i for i, el in enumerate(body) if el.tag == qn('w:p')
                   and Paragraph(el, doc).text.strip() == 'Mentees')
        return body[start:end]

    gen = _template_generator()
    before = region_elements(gen.doc)
    assert sum(1 for el in before if el.tag == qn('w:tbl')) == 1
    before_non_tables = [etree.tostring(el) for el in before if el.tag != qn('w:tbl')]

    gen._fill_mentoring({})

    after = region_elements(gen.doc)
    after_non_tables = [etree.tostring(el) for el in after if el.tag != qn('w:tbl')]
    assert after_non_tables == before_non_tables
    assert [etree.tostring(el) for el in after] == [etree.tostring(el) for el in before]


def test_n1_n2_only_entries_still_render_when_no_n3_n4_content():
    """N1/N2 must not depend on the N3/N4 partition being non-empty -- a CV
    with ONLY N1/N2 content must not hit `_fill_mentoring`'s early return
    for an empty mentee/outcome partition (#529)."""
    gen = _template_generator()
    gen._fill_mentoring({'N1': [_n1()],
                         'N2': [_n2(agency='National Test Institute')]})

    assert _body_after(gen.doc, N1_HEADING, 1) == [('p', 'N1 entry')]
    n2_region = _body_after(gen.doc, N2_HEADING, 2)
    assert n2_region[0] == ('p', N2_INSTRUCTION)
    assert n2_region[1] == ('tbl', 'National Test Institute')


# --- other education: template structure, three-column rendering -----------------

OTHER_EDUCATION_LOGGER = 'unified_pipeline.stage6.sections.other_education'


def _b2(program: str, **fields) -> dict:
    return {'taxonomy_code': 'B2', 'text': f"{program} entry",
            'extracted_fields': {'program_name': program, **fields}}


def test_other_education_missing_heading_logs_warning_with_count(caplog):
    gen = _new_generator()
    gen.doc.add_paragraph("Some Unrelated Section")

    with caplog.at_level(logging.WARNING, logger=OTHER_EDUCATION_LOGGER):
        gen._fill_other_education([_b2('Certificate A'), _b2('Certificate B')])

    assert [w.getMessage() for w in _warnings(caplog, OTHER_EDUCATION_LOGGER)] == [
        "Other Educational Experiences: section heading not found in template; "
        "2 entries not rendered"]
    assert gen.stats['tables_populated'] == 0
    assert gen.stats['entries_inserted'] == 0


def test_other_education_missing_table_logs_warning_with_count(caplog):
    """The heading exists but no table follows it: template structure,
    not empty data, and reported as such."""
    gen = _new_generator()
    gen.doc.add_paragraph("OTHER EDUCATIONAL")
    gen.doc.add_paragraph("No table follows this heading.")

    with caplog.at_level(logging.WARNING, logger=OTHER_EDUCATION_LOGGER):
        gen._fill_other_education([_b2('Certificate A')])

    assert [w.getMessage() for w in _warnings(caplog, OTHER_EDUCATION_LOGGER)] == [
        "Other Educational Experiences: table not found after section heading; "
        "1 entries not rendered"]
    assert gen.stats['tables_populated'] == 0


@pytest.mark.parametrize("columns", [2, 4])
def test_other_education_wrong_column_count_logs_warning_and_writes_nothing(caplog, columns):
    """The writer always builds program | institution | dates; a grid of any
    other width would land content in the wrong column, so it is refused."""
    gen = _new_generator()
    gen.doc.add_paragraph("OTHER EDUCATIONAL")
    table = gen.doc.add_table(rows=1, cols=columns)

    with caplog.at_level(logging.WARNING, logger=OTHER_EDUCATION_LOGGER):
        gen._fill_other_education([_b2('Certificate A')])

    assert [w.getMessage() for w in _warnings(caplog, OTHER_EDUCATION_LOGGER)] == [
        f"Other Educational Experiences: expected a 3-column table, found "
        f"{columns} columns; 1 entries not rendered"]
    assert len(table.rows) == 1
    assert gen.stats['tables_populated'] == 0
    assert gen.stats['entries_inserted'] == 0


def test_other_education_real_template_three_column_rows():
    """Real template: the B2 table has three columns; the header row survives,
    the placeholder row is cleared, entries land most-recent-first with
    program | institution, location | dates, and a sparse entry (no program,
    no institution) is skipped and not counted."""
    gen = _template_generator()
    entries = [
        _b2('Certificate in Epidemiology', institution='Some College',
            location='Boston, MA', start_date='2017-08', end_date='2018-05'),
        _b2('Workshop on Grant Writing', institution='Another Institute', year='2021'),
        {'taxonomy_code': 'B2', 'text': 'stray line', 'extracted_fields': {'year': '2020'}},
    ]

    gen._fill_other_education(entries)

    table = gen._find_table_after_paragraph(
        gen._find_paragraph_with_text("OTHER EDUCATIONAL"))
    assert len(table.columns) == 3
    assert [c.text for c in table.rows[0].cells] == [
        'Description', 'Institution, city and state',
        'Dates attended (mm/yy – mm/yy)']
    assert [[c.text for c in row.cells] for row in table.rows[1:]] == [
        ['Workshop on Grant Writing', 'Another Institute', '2021'],
        ['Certificate in Epidemiology', 'Some College, Boston, MA', '08/17-05/18'],
    ]
    assert gen.stats['tables_populated'] == 1
    assert gen.stats['entries_inserted'] == 2


# --- patents: reposition failure ------------------------------------------------

def _patent(text: str, **fields) -> dict:
    return {'taxonomy_code': 'M2D', 'text': text, 'extracted_fields': fields}


def test_patents_detached_cursor_logs_warning_counts_misplaced_and_holds_cursor(caplog):
    """The real failure mode: `_add_spacing_paragraph` (shared, on the
    generator) removes its paragraph from the body and re-inserts it with
    `body.insert`; when that insert fails it swallows the error and returns
    the now-DETACHED element, which the section had been adopting as its
    cursor. Forcing the FIRST `body.insert` call to raise (and only that
    one) reproduces exactly that -- and, unlike an always-raising mock,
    lets a second table's own insert succeed if the code ever hands it a
    chance to. It must not get that chance: once the cursor is detached,
    `_place_patent_table` must keep failing (and keep reporting) for every
    later table instead of quietly recovering on the next placement it
    happens to try.

    The first table is placed (before any spacing exists). The one forced
    `body.insert` failure detaches the spacing paragraph after it, so every
    later table finds a detached cursor: each is logged with its ordinal
    and the caught exception, counted in tables_misplaced, and left at the
    document end -- immediately after the previous one, with no spacing
    paragraph between them, because the cursor never became attached again.

    This pins the regression a cursor-advances-on-failure bug would cause:
    if the guard were removed, the second table's own spacing attempt would
    reach the now-unmocked `body.insert`, succeed, and the third table
    would land correctly spaced after the second -- one warning and
    `tables_populated == 2` instead of two warnings and `tables_populated
    == 1`, with a spacing paragraph between Widget B and Widget C that must
    not exist here."""
    gen = _new_generator()
    gen.doc.add_paragraph().add_run("Patents & Inventions").bold = True

    real_insert = gen.doc.element.body.insert
    calls = {'n': 0}

    def _raise_once(*args, **kwargs):
        calls['n'] += 1
        if calls['n'] == 1:
            raise ValueError("forced for test")
        return real_insert(*args, **kwargs)

    gen.doc.element.body.insert = _raise_once

    entries = [_patent('newest', title='Widget A', year='2021'),
               _patent('middle', title='Widget B', year='2020'),
               _patent('oldest', title='Widget C', year='2019')]

    with caplog.at_level(logging.WARNING, logger=PATENTS_LOGGER):
        gen._fill_patents(entries)  # must not raise

    warnings = _warnings(caplog, PATENTS_LOGGER)
    assert [w.getMessage() for w in warnings] == [
        "Patents & Inventions: table reposition failed for entry 2 of 3; "
        "table left at document end instead of under the section heading",
        "Patents & Inventions: table reposition failed for entry 3 of 3; "
        "table left at document end instead of under the section heading",
    ]
    # exc_info=True on the warning call -- the caught DetachedAnchorError
    # must reach the log, not just its message text.
    assert all(w.exc_info is not None and isinstance(w.exc_info[1], DetachedAnchorError)
               for w in warnings)

    # Content not lost: all three tables exist, the first under the heading.
    assert [t.rows[0].cells[1].text for t in gen.doc.tables] == [
        'Widget A', 'Widget B', 'Widget C']
    assert _body_after(gen.doc, "Patents & Inventions", 1) == [('tbl', 'Widget A')]
    # Widget C lands directly after Widget B with no spacing between them --
    # the cursor never recovered, so no spacing insert was ever attempted
    # for either. A guard that advanced the cursor on failure would let the
    # forced insert fail once and then heal, spacing C correctly after B.
    assert _body_after(gen.doc, "Patents & Inventions", 3) == [
        ('tbl', 'Widget A'), ('tbl', 'Widget B'), ('tbl', 'Widget C')]
    # Failure stats: placed vs misplaced are distinct; entries_inserted counts both.
    assert gen.stats['tables_populated'] == 1
    assert gen.stats['tables_misplaced'] == 2
    assert gen.stats['entries_inserted'] == 3


def test_patents_success_stats_have_no_misplaced_count():
    gen = _new_generator()
    gen.doc.add_paragraph().add_run("Patents & Inventions").bold = True

    gen._fill_patents([_patent('a', title='Widget A', year='2021'),
                       _patent('b', title='Widget B', year='2020')])

    assert gen.stats['tables_populated'] == 2
    assert gen.stats['entries_inserted'] == 2
    assert gen.stats.get('tables_misplaced', 0) == 0


def test_patents_missing_heading_logs_warning_with_count(caplog):
    gen = _new_generator()
    gen.doc.add_paragraph("Some Unrelated Section")

    with caplog.at_level(logging.WARNING, logger=PATENTS_LOGGER):
        gen._fill_patents([_patent('a', title='Widget A'), _patent('b', title='Widget B')])

    assert [w.getMessage() for w in _warnings(caplog, PATENTS_LOGGER)] == [
        "Patents & Inventions: section heading not found in template; "
        "2 entries not rendered"]
    assert len(gen.doc.tables) == 0


def test_patents_render_twice_replaces_the_first_render():
    """Rendering the section again into the same document used to append a
    second set of tables; the previously rendered tables (and the spacing
    between them) are now cleared first, so the body shape is identical."""
    gen = _new_generator()
    gen.doc.add_paragraph().add_run("Patents & Inventions").bold = True
    gen.doc.add_paragraph("Please include inventors, title of invention and patent number.")
    gen.doc.add_paragraph("MENTORING")
    entries = [_patent('a', title='Widget A', year='2021'),
               _patent('b', title='Widget B', year='2020')]

    gen._fill_patents(entries)
    first = _body_after(gen.doc, "Patents & Inventions", 6)
    gen._fill_patents(entries)

    assert first == [('tbl', 'Widget A'), ('p', ''), ('tbl', 'Widget B'),
                     ('p', ''), ('p', 'MENTORING')]
    assert _body_after(gen.doc, "Patents & Inventions", 6) == first
    assert len(gen.doc.tables) == 2


def test_patents_real_template_body_order():
    """Real template: the tables sit directly under the heading, most recent
    first, one spacing paragraph between them, the blanked instruction line
    and the template's two blank paragraphs below, then MENTORING."""
    gen = _template_generator()
    template_tables = len(gen.doc.tables)

    gen._fill_patents([_patent('older', title='Older Widget', patent_number='US1',
                               issue_date='2019-05-01', year='2019'),
                       _patent('newer', title='Newer Widget', patent_number='US2',
                               issue_date='2021-11-01', year='2021')])

    assert _body_after(gen.doc, "Patents & Inventions", 7) == [
        ('tbl', 'Newer Widget'), ('p', ''), ('tbl', 'Older Widget'),
        ('p', ''), ('p', ''), ('p', ''), ('p', 'MENTORING')]
    assert len(gen.doc.tables) == template_tables + 2
    assert gen.stats['tables_populated'] == 2
    assert gen.stats.get('tables_misplaced', 0) == 0


# --- patents: stage 4's off-schema notes (#817, EBYSBC E14) -----------------------

_LICENCE_LINE = 'Exclusive licensee of Kestrel Widgets LLC, agreement No. 12-345'


def test_a_note_copied_from_the_source_renders_as_the_description():
    """A record stage 4 reduced to `notes` alone (a licence line under the
    patents) was skipped as sparse: the whole line was lost."""
    patents = _renderable_patents([_patent(_LICENCE_LINE, title=None, notes=_LICENCE_LINE)])
    assert [_build_patent_rows(p) for p in patents] == [((DESCRIPTION_LABEL, _LICENCE_LINE),)]


def test_a_note_follows_the_narrative_in_the_description():
    narrative = 'A widget that folds itself in half'
    patent = _normalize_patent(_patent(f'{narrative}. {_LICENCE_LINE}', title='Widget A',
                                       narrative=narrative, notes=_LICENCE_LINE))
    assert dict(_build_patent_rows(patent))[DESCRIPTION_LABEL] == f'{narrative} {_LICENCE_LINE}'
    repeat = _normalize_patent(_patent(_LICENCE_LINE, title='Widget A',
                                       narrative=_LICENCE_LINE, notes=_LICENCE_LINE.upper()))
    assert dict(_build_patent_rows(repeat))[DESCRIPTION_LABEL] == _LICENCE_LINE


@pytest.mark.parametrize('notes', [
    'Entry contains one licence agreement, not a patent',  # stage 4's own remark
    'licence agreement',  # in the text, but too short to be a description
    None, '', '   ',
])
def test_a_note_that_is_not_a_substantive_source_line_is_dropped(notes):
    assert _renderable_patents([_patent(_LICENCE_LINE, notes=notes)]) == ()


def test_a_narrative_alone_still_does_not_make_a_patent_renderable():
    assert _renderable_patents([_patent('x', narrative='A widget that folds itself in half')]) == ()


# --- postdoc training: missing template structure --------------------------------

def test_postdoc_missing_heading_logs_warning(caplog):
    """A template with neither "POSTDOCTORAL" nor "TRAINING" anywhere used to
    return silently, dropping every entry with no diagnostic (postdoc_training.py,
    first bare return)."""
    gen = _new_generator()
    gen.doc.add_paragraph("Some Unrelated Section")

    entries_by_code = {
        'C1': [{'taxonomy_code': 'C1', 'text': 'A postdoc research entry',
                'extracted_fields': {'institution': 'Some Hospital'}}],
    }

    with caplog.at_level(logging.WARNING, logger=POSTDOC_LOGGER):
        gen._fill_postdoc_training(entries_by_code)  # must not raise

    warnings = _warnings(caplog, POSTDOC_LOGGER)
    assert len(warnings) == 1, "expected exactly one warning, got: %r" % (
        [r.message for r in warnings],)
    message = warnings[0].getMessage()
    assert 'Postdoctoral Training' in message
    assert '1 entries not rendered' in message
    assert len(gen.doc.tables) == 0


def test_postdoc_missing_table_logs_warning(caplog):
    """A template whose POSTDOCTORAL heading exists but has no table after
    it used to return silently (postdoc_training.py, second bare return)."""
    gen = _new_generator()
    gen.doc.add_paragraph("POSTDOCTORAL TRAINING")
    gen.doc.add_paragraph("No table follows this heading.")

    entries_by_code = {
        'C1': [{'taxonomy_code': 'C1', 'text': 'A postdoc research entry',
                'extracted_fields': {'institution': 'Some Hospital'}}],
    }

    with caplog.at_level(logging.WARNING, logger=POSTDOC_LOGGER):
        gen._fill_postdoc_training(entries_by_code)  # must not raise

    warnings = _warnings(caplog, POSTDOC_LOGGER)
    assert len(warnings) == 1, "expected exactly one warning, got: %r" % (
        [r.message for r in warnings],)
    message = warnings[0].getMessage()
    assert 'Postdoctoral Training' in message
    assert '1 entries not rendered' in message


# ---- geographic-scope classification failure (#547, instance 3) ----

S6_LOGGER = 'unified_pipeline.stage_6_word_template'

_OWNER_LOCATION = {
    'inference_success': True,
    'primary_location': {'institution': 'Example University Medical Center',
                         'city': 'Springfield', 'state': 'XX'},
    'locations': [],
    'metro_area': 'Springfield',
}
_PRESENTATION = {'text': 'Talk at Sample Institute', 'taxonomy_code': 'R',
                 'extracted_fields': {'organization': 'Sample Institute'}}


def _raising_llm(*args, **kwargs):
    raise RuntimeError('simulated LLM outage')


def _scope_generator() -> WCMTemplateGenerator:
    gen = WCMTemplateGenerator(verbose=False)
    gen.cv_owner_location = _OWNER_LOCATION
    return gen


def test_geo_scope_failure_warns_counts_and_defaults_national_when_not_verbose(
        monkeypatch, caplog):
    monkeypatch.setattr(s6, 'call_llm', _raising_llm)
    gen = _scope_generator()
    with caplog.at_level(logging.WARNING, logger=S6_LOGGER):
        assert gen._classify_geographic_scope(_PRESENTATION) == 'National'
    warnings = _warnings(caplog, S6_LOGGER)
    assert len(warnings) == 1
    assert 'Geographic scope classification failed' in warnings[0].getMessage()
    assert warnings[0].exc_info and warnings[0].exc_info[0] is RuntimeError
    assert gen.stats[GEO_SCOPE_FAILURE_STAT] == 1


def test_geo_scope_success_does_not_count_a_failure(monkeypatch, caplog):
    monkeypatch.setattr(
        s6, 'call_llm', lambda *a, **k: {'content': '{"scope": "Regional"}'})
    gen = _scope_generator()
    with caplog.at_level(logging.WARNING, logger=S6_LOGGER):
        assert gen._classify_geographic_scope(_PRESENTATION) == 'Regional'
    assert not _warnings(caplog, S6_LOGGER)
    assert gen.stats[GEO_SCOPE_FAILURE_STAT] == 0
    assert gen._geo_scope_failure_warnings() == []


def test_geo_scope_failure_reaches_the_render_warnings_sidecar(
        monkeypatch, tmp_path):
    monkeypatch.setattr(s6, 'call_llm', _raising_llm)
    gen = WCMTemplateGenerator(verbose=False, recover_unrendered_records=False)
    gen._reconsider_appendix_entries = lambda: None
    input_path = tmp_path / 'in.json'
    input_path.write_text(json.dumps({
        'document_uid': 'T547G',
        'cv_owner_location': _OWNER_LOCATION,
        'entries': [
            {'text': 'Name: Jane Q. Public, MD', 'taxonomy_code': 'A',
             'extracted_fields': {}, 'element_idx_start': 0},
            dict(_PRESENTATION, element_idx_start=1),
        ]}))
    gen.generate(str(input_path), str(tmp_path / 'out.docx'))
    sidecar = json.loads((tmp_path / 'T547G_render_warnings.json').read_text())
    found = [w for w in sidecar['warnings']
             if w.get('check') == GEO_SCOPE_FAILURE_STAT]
    assert len(found) == 1
    assert found[0]['severity'] == 'WARN'
    assert found[0]['evidence'] == [f'{GEO_SCOPE_FAILURE_STAT}=1']


# ---- named reach before distance (#1579 item 4) ----

_STATE_OWNER_LOCATION = {
    'inference_success': True,
    'primary_location': {'institution': 'Example University', 'city': 'Springfield',
                         'state': 'Westland', 'country': 'USA'},
    'locations': [],
    'metro_area': 'Springfield',
}


class _ScopeLLM:
    """Answers the named-reach step with `reach` and the distance step with
    `distance`, recording every prompt it is asked."""

    def __init__(self, reach, distance='National'):
        self.reach, self.distance = reach, distance
        self.asked: list[tuple[str, str]] = []

    def __call__(self, *args, **kwargs):
        system, user = (m['content'] for m in kwargs['messages'])
        step = 'reach' if system == NAMED_REACH_SYSTEM_PROMPT else 'distance'
        self.asked.append((step, user))
        if step == 'reach':
            return {'content': json.dumps({'reach': self.reach})}
        return {'content': json.dumps({'scope': self.distance})}

    def steps(self):
        return [step for step, _ in self.asked]


def _reach_generator(monkeypatch, llm) -> WCMTemplateGenerator:
    monkeypatch.setattr(s6, 'call_llm', llm)
    gen = WCMTemplateGenerator(verbose=False)
    gen.cv_owner_location = _STATE_OWNER_LOCATION
    return gen


@pytest.mark.parametrize('reach', ['International', 'National', 'Regional'])
def test_a_named_reach_wins_and_distance_is_not_asked(monkeypatch, reach):
    # ATRKVV 90: a talk at a society's International Conference held in the
    # owner's own metro went Regional by distance.
    llm = _ScopeLLM(reach=reach, distance='Regional' if reach != 'Regional' else 'International')
    gen = _reach_generator(monkeypatch, llm)
    assert gen._classify_geographic_scope(_PRESENTATION) == reach
    assert llm.steps() == ['reach']


@pytest.mark.parametrize('reach', ['none', 'Statewide', None])
def test_no_named_reach_keeps_the_distance_answer(monkeypatch, reach):
    # FMIGLR 286 and its siblings: a bare "Nominating Committee, 1996-1997"
    # names no reach, so it keeps the distance prompt's answer.
    llm = _ScopeLLM(reach=reach, distance='Regional')
    gen = _reach_generator(monkeypatch, llm)
    assert gen._classify_geographic_scope(_PRESENTATION) == 'Regional'
    assert llm.steps() == ['reach', 'distance']


def test_the_distance_step_sees_the_prompt_stage6_always_used(monkeypatch):
    llm = _ScopeLLM(reach='none')
    gen = _reach_generator(monkeypatch, llm)
    gen._classify_geographic_scope(_PRESENTATION)
    distance_prompt = llm.asked[1][1]
    assert distance_prompt.startswith('Classify the geographic scope of this academic activity')
    assert '**Activity Location/Organization**: Sample Institute\n' in distance_prompt
    assert '**CV Owner\'s Institution(s)**: Example University, Springfield, Westland\n' in distance_prompt
    assert 'Activity Text' not in distance_prompt


def test_the_named_reach_step_sees_the_owners_state_and_the_records_text(monkeypatch):
    # The other-state error (FMIGLR 687, OKRTPJ 966): the state rule is the
    # owner's own state only. SXPHOG 553: the text is shown even when an
    # organization is present.
    llm = _ScopeLLM(reach='none')
    gen = _reach_generator(monkeypatch, llm)
    entry = {'text': 'Talk, Westland Society of Examples Annual Meeting, 2019', 'taxonomy_code': 'R',
             'extracted_fields': {'organization': 'Sample Institute'}}
    gen._classify_geographic_scope(entry)
    reach_prompt = llm.asked[0][1]
    assert "**CV Owner's Home State/Province and Country**: Westland, USA" in reach_prompt
    assert "owner's own state or province (Westland)" in reach_prompt
    assert '**Activity Location/Organization**: Sample Institute' in reach_prompt
    assert '**Activity Text**: Talk, Westland Society of Examples Annual Meeting, 2019' in reach_prompt


def test_national_and_international_are_tied_to_the_owners_country(monkeypatch):
    # YUYVIG round 2: a foreign country's national society (BCTOGR 142,
    # OKRTPJ 870) went International -> National.
    llm = _ScopeLLM(reach='none')
    gen = _reach_generator(monkeypatch, llm)
    gen._classify_geographic_scope(_PRESENTATION)
    reach_prompt = llm.asked[0][1]
    assert "meeting of a country other than the owner's (USA)" in reach_prompt
    assert "college of the owner's own country (USA)" in reach_prompt


def test_another_states_regional_society_is_national_not_regional(monkeypatch):
    # YUYVIG round 2: chapter societies outside the owner's state filed
    # Regional (BCTOGR 184, XNWSZN 922).
    llm = _ScopeLLM(reach='none')
    gen = _reach_generator(monkeypatch, llm)
    gen._classify_geographic_scope(_PRESENTATION)
    reach_prompt = llm.asked[0][1]
    assert 'chapter society of the owner\'s country whose area does not include the owner\'s state' in reach_prompt
    assert 'a regional society whose area includes the owner\'s state or province' in reach_prompt


def test_a_title_audience_company_or_own_institution_names_no_reach(monkeypatch):
    # YUYVIG round 2: ECXGAT 1147 (audience), FMIGLR 681 (title word),
    # IXJMKS 904 (a company named International).
    llm = _ScopeLLM(reach='none')
    gen = _reach_generator(monkeypatch, llm)
    gen._classify_geographic_scope(_PRESENTATION)
    reach_prompt = llm.asked[0][1]
    assert "A talk's title, topic or audience is never the body" in reach_prompt
    assert 'a company or product whose name contains "International" or "National" names no reach' in reach_prompt
    assert "including any talk at the owner's own institution(s)" in reach_prompt


def test_the_named_reach_is_asked_again_for_another_owner_country(monkeypatch):
    llm = _ScopeLLM(reach='National')
    gen = _reach_generator(monkeypatch, llm)
    gen._classify_geographic_scope(_PRESENTATION)
    primary = _STATE_OWNER_LOCATION['primary_location'] | {'country': 'Canada'}
    gen.cv_owner_location = _STATE_OWNER_LOCATION | {'primary_location': primary}
    gen._classify_geographic_scope(_PRESENTATION)
    assert llm.steps() == ['reach', 'reach']
    assert "and Country**: Westland, Canada" in llm.asked[1][1]


def test_an_unknown_owner_state_is_said_so(monkeypatch):
    llm = _ScopeLLM(reach='none')
    gen = _reach_generator(monkeypatch, llm)
    gen.cv_owner_location = _OWNER_LOCATION | {'primary_location': {'institution': 'Example University'}}
    gen._classify_geographic_scope(_PRESENTATION)
    assert "**CV Owner's Home State/Province and Country**: Unknown, Unknown" in llm.asked[0][1]


def test_the_named_reach_is_asked_once_per_activity_and_text(monkeypatch):
    llm = _ScopeLLM(reach='National')
    gen = _reach_generator(monkeypatch, llm)
    other_text = dict(_PRESENTATION, text='Panel at Sample Institute')
    assert [gen._classify_geographic_scope(e) for e in (_PRESENTATION, _PRESENTATION, other_text)] == [
        'National'] * 3
    assert llm.steps() == ['reach', 'reach']


def test_a_later_render_reuses_the_first_ones_answers(monkeypatch):
    """`RenderAnswers`: the automatic repair renders one CV many times and must
    neither pay again nor see an entry change section."""
    llm = _ScopeLLM(reach='none', distance='Regional')
    answers = s6.RenderAnswers()
    first = _reach_generator(monkeypatch, llm)
    first._answers = answers
    assert first._classify_geographic_scope(_PRESENTATION) == 'Regional'

    monkeypatch.setattr(s6, 'call_llm', _raising_llm)
    again = WCMTemplateGenerator(verbose=False, answers=answers)
    again.cv_owner_location = _STATE_OWNER_LOCATION
    assert again._classify_geographic_scope(_PRESENTATION) == 'Regional'
    assert again.stats[GEO_SCOPE_FAILURE_STAT] == 0


def test_run_stage6_renders_with_the_callers_answers(monkeypatch, tmp_path):
    seen = []

    class Stop(Exception):
        pass

    def generator(*args, answers=None, **kwargs):
        seen.append(answers)
        raise Stop
    monkeypatch.setattr(s6, "WCMTemplateGenerator", generator)
    source = tmp_path / "SYNTH1_citation_formatted.json"
    source.write_text(json.dumps({"entries": []}))
    answers = s6.RenderAnswers()
    with pytest.raises(Stop):
        s6.run_stage6(str(source), str(tmp_path / "SYNTH1_wcm.docx"), verbose=False, answers=answers)
    assert seen[0] is answers


def test_a_scope_that_could_not_be_asked_stays_national_in_a_later_render(monkeypatch):
    answers = s6.RenderAnswers()
    for llm in (_raising_llm, _ScopeLLM(reach='Regional')):
        gen = _reach_generator(monkeypatch, llm)
        gen._answers = answers
        assert gen._classify_geographic_scope(_PRESENTATION) == 'National'
        assert gen.stats[GEO_SCOPE_FAILURE_STAT] == 1


def test_a_later_render_reuses_reclassified_segments_and_counts_a_failure_again(monkeypatch):
    answers = s6.RenderAnswers()
    monkeypatch.setattr(s6, 'call_llm', lambda *a, **k: {'content': f'P: {_RECLASSIFY_TEXT}'})
    WCMTemplateGenerator(verbose=False, answers=answers)._reclassify_entry_segments(_RECLASSIFY_TEXT, 'P')
    monkeypatch.setattr(s6, 'call_llm', _raising_llm)
    again = WCMTemplateGenerator(verbose=False, answers=answers)
    assert again._reclassify_entry_segments(_RECLASSIFY_TEXT, 'P') == [(_RECLASSIFY_TEXT, 'P')]
    assert again._reclassify_entry_segments('Another line, 2011', 'P') is None
    third = WCMTemplateGenerator(verbose=False, answers=answers)
    assert third._reclassify_entry_segments('Another line, 2011', 'P') is None
    assert third.stats[RECLASSIFY_FAILURE_STAT] == 1


def test_an_owner_affiliation_listed_twice_is_named_once(monkeypatch):
    llm = _ScopeLLM(reach='none')
    gen = _reach_generator(monkeypatch, llm)
    primary = _STATE_OWNER_LOCATION['primary_location']
    gen.cv_owner_location = _STATE_OWNER_LOCATION | {'locations': [primary]}
    gen._classify_geographic_scope(_PRESENTATION)
    assert llm.asked[1][1].count('Example University, Springfield, Westland') == 1


def test_no_owner_institution_files_national_without_asking(monkeypatch):
    llm = _ScopeLLM(reach='Regional')
    gen = _reach_generator(monkeypatch, llm)
    gen.cv_owner_location = _STATE_OWNER_LOCATION | {'primary_location': {'city': 'Springfield'}}
    assert gen._classify_geographic_scope(_PRESENTATION) == 'National'
    assert llm.asked == []


def test_an_unknown_distance_answer_files_national(monkeypatch):
    gen = _reach_generator(monkeypatch, _ScopeLLM(reach='none', distance='Continental'))
    assert gen._classify_geographic_scope(_PRESENTATION) == 'National'


def test_a_distance_failure_after_no_named_reach_warns_and_counts_once(monkeypatch, caplog):
    def reach_then_outage(*args, **kwargs):
        if kwargs['messages'][0]['content'] == NAMED_REACH_SYSTEM_PROMPT:
            return {'content': json.dumps({'reach': 'none'})}
        raise RuntimeError('simulated LLM outage')

    gen = _reach_generator(monkeypatch, reach_then_outage)
    with caplog.at_level(logging.WARNING, logger=S6_LOGGER):
        assert gen._classify_geographic_scope(_PRESENTATION) == 'National'
    assert len(_warnings(caplog, S6_LOGGER)) == 1
    assert gen.stats[GEO_SCOPE_FAILURE_STAT] == 1


# ---- segment-reclassification failure (#652) ----

_RECLASSIFY_TEXT = 'Visiting Lecturer, Example Institute, 2010'


def test_reclassify_failure_warns_counts_and_returns_none_when_verbose(
        monkeypatch, caplog):
    """The `except Exception` arm of `_reclassify_entry_segments` returns
    None, logs, and counts the failure."""
    monkeypatch.setattr(s6, 'call_llm', _raising_llm)
    gen = WCMTemplateGenerator(verbose=True)
    with caplog.at_level(logging.WARNING, logger=S6_LOGGER):
        assert gen._reclassify_entry_segments(_RECLASSIFY_TEXT, 'P') is None
    warnings = _warnings(caplog, S6_LOGGER)
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        'LLM reclassification failed; entry stays in the appendix unsplit')
    assert warnings[0].exc_info and warnings[0].exc_info[0] is RuntimeError
    assert gen.stats[RECLASSIFY_FAILURE_STAT] == 1


def test_reclassify_failure_warns_and_counts_when_not_verbose(
        monkeypatch, caplog):
    """#652: production runs are not verbose, so the fallback must be visible
    without it (CODING_STANDARDS 5.3): a warning with the traceback and a
    stat. The None return is unchanged."""
    monkeypatch.setattr(s6, 'call_llm', _raising_llm)
    gen = WCMTemplateGenerator(verbose=False)
    with caplog.at_level(logging.WARNING, logger=S6_LOGGER):
        assert gen._reclassify_entry_segments(_RECLASSIFY_TEXT, 'P') is None
    warnings = _warnings(caplog, S6_LOGGER)
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        'LLM reclassification failed; entry stays in the appendix unsplit')
    assert warnings[0].exc_info and warnings[0].exc_info[0] is RuntimeError
    assert gen.stats[RECLASSIFY_FAILURE_STAT] == 1


def test_reclassify_success_does_not_count_a_failure(monkeypatch, caplog):
    monkeypatch.setattr(
        s6, 'call_llm', lambda *a, **k: {'content': f'P: {_RECLASSIFY_TEXT}'})
    gen = WCMTemplateGenerator(verbose=False)
    with caplog.at_level(logging.WARNING, logger=S6_LOGGER):
        assert gen._reclassify_entry_segments(_RECLASSIFY_TEXT, 'P')
    assert not _warnings(caplog, S6_LOGGER)
    assert gen.stats[RECLASSIFY_FAILURE_STAT] == 0
    assert gen._reclassify_failure_warnings() == []


# ---- reclassify reply must cover its source (#1230) ----

_FUSED_WORDS = ['zeolite', 'marigold', 'quartzite', 'nasturtium', 'basalt',
                'chrysanthemum', 'obsidian', 'hyacinth', 'feldspar',
                'delphinium', 'granite', 'snapdragon']
_FUSED_LINES = [
    f'Doe J, Roe K. Synthetic study of {word} outcomes. '
    f'Journal of Invented {word.title()} Findings; volume {i}.'
    for i, word in enumerate(_FUSED_WORDS)
]
_FUSED_TEXT = '\n'.join(_FUSED_LINES)


def _reply_llm(content):
    return lambda *a, **k: {'content': content}


def test_reclassify_summary_reply_is_rejected_and_counted(monkeypatch, caplog):
    """A reply that stands one bracketed line in for the whole list covers a
    sliver of the source: refused (None, so the caller keeps the entry whole)
    and counted with the failures."""
    summary = 'KEEP: [All 12 publication entries follow, first Doe J0 last Doe J11]'
    monkeypatch.setattr(s6, 'call_llm', _reply_llm(summary))
    gen = WCMTemplateGenerator(verbose=False)
    with caplog.at_level(logging.WARNING, logger=S6_LOGGER):
        assert gen._reclassify_entry_segments(_FUSED_TEXT, 'T') is None
    assert gen.stats[RECLASSIFY_FAILURE_STAT] == 1
    assert any('covered under' in w.getMessage()
               for w in _warnings(caplog, S6_LOGGER))


def test_reclassify_faithful_reply_is_accepted(monkeypatch):
    reply = '\n'.join(f'KEEP: {line}' for line in _FUSED_LINES)
    monkeypatch.setattr(s6, 'call_llm', _reply_llm(reply))
    gen = WCMTemplateGenerator(verbose=False)
    segments = gen._reclassify_entry_segments(_FUSED_TEXT, 'T')
    assert [text for text, _ in segments] == _FUSED_LINES
    assert gen.stats[RECLASSIFY_FAILURE_STAT] == 0


def test_reconsider_keeps_the_whole_entry_when_the_reply_is_a_summary(
        monkeypatch):
    """End to end through `_reconsider_appendix_entries`: the summary reply is
    refused, so every source line lands in the appendix, none vanishes."""
    summary = 'KEEP: [All 12 publication entries follow, first Doe J0 last Doe J11]'
    monkeypatch.setattr(s6, 'call_llm', _reply_llm(summary))
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    gen._appendix_pending = [({'text': _FUSED_TEXT, 'taxonomy_code': 'T',
                               'extracted_fields': {}}, 5.0)]
    gen._reconsider_appendix_entries()
    body = '\n'.join(p.text for p in gen.doc.paragraphs)
    assert all(line in body for line in _FUSED_LINES)
    assert 'publication entries follow' not in body


def test_reclassify_failure_reaches_the_render_warnings_sidecar(
        monkeypatch, tmp_path):
    monkeypatch.setattr(s6, 'call_llm', _raising_llm)
    gen = WCMTemplateGenerator(verbose=False, recover_unrendered_records=False)
    real_reconsider = gen._reconsider_appendix_entries

    def seed_then_reconsider():
        # Queue one overflow entry, then run the REAL reconsideration so the
        # real _reclassify_entry_segments except-arm fires inside generate().
        gen._appendix_pending = [({'text': _RECLASSIFY_TEXT,
                                   'taxonomy_code': 'P',
                                   'extracted_fields': {}}, 40)]
        return real_reconsider()

    gen._reconsider_appendix_entries = seed_then_reconsider
    input_path = tmp_path / 'in.json'
    input_path.write_text(json.dumps({
        'document_uid': 'T652G',
        'entries': [{'text': 'Name: Jane Q. Public, MD', 'taxonomy_code': 'A',
                     'extracted_fields': {}, 'element_idx_start': 0}]}))
    gen.generate(str(input_path), str(tmp_path / 'out.docx'))
    sidecar = json.loads((tmp_path / 'T652G_render_warnings.json').read_text())
    found = [w for w in sidecar['warnings']
             if w.get('check') == RECLASSIFY_FAILURE_STAT]
    assert len(found) == 1
    assert found[0]['severity'] == 'WARN'
    # Literals, not the constant: lint_stage6_warnings copies evidence and
    # message verbatim into the doctor report and onto the Teams card.
    assert found[0]['evidence'] == ['segment_reclassification_failures=1']
    assert found[0]['section'] == 'appendix'
    assert found[0]['message'] == (
        '1 appendix entry reclassification(s) failed or came back incomplete; those entries stayed in '
        'the appendix whole instead of being split and routed to their sections')


def test_reconsider_sends_entry_to_appendix_when_reclassify_fails(monkeypatch):
    """The None fallback reaches the caller: the entry goes to the appendix
    with its original text and code instead of being dropped -- and the code
    stays the entry's own, since the failed pass coded nothing (#1225)."""
    monkeypatch.setattr(s6, 'call_llm', _raising_llm)
    gen = WCMTemplateGenerator(verbose=False)
    sent = []
    gen._add_remaining_to_appendix = (
        lambda items, origins=(): sent.extend(zip(items, origins, strict=True)) or [])
    entry = {'text': _RECLASSIFY_TEXT, 'taxonomy_code': 'P',
             'extracted_fields': {}}
    gen._appendix_pending = [(entry, 40)]
    gen._reconsider_appendix_entries()
    assert sent == [((_RECLASSIFY_TEXT, 'P', 40), CODE_ORIGIN_ENTRY)]


def test_a_cviche_box_is_one_light_gray_cell_titled_cviche_and_nothing_else_is():
    """#1388: CViche's note to the submitter, told apart from CV tables by
    shape (one cell) and its first line, so table passes can skip it."""
    doc = Document()
    cell = add_cviche_box(doc, "CViche note: delete this box before sending")
    box, = doc.tables
    assert is_cviche_box(box)
    assert cell._tc.tcPr.find(qn("w:shd")).get(qn("w:fill")) == CVICHE_BOX_FILL
    top = cell._tc.tcPr.find(qn("w:tcBorders")).find(qn("w:top"))
    assert (top.get(qn("w:color")), top.get(qn("w:sz"))) == ("808080", "6")
    title = cell.paragraphs[0].runs[0]
    assert title.bold and title.font.small_caps and title.font.name == "Arial"
    assert title.font.size.pt == 9 and str(title.font.color.rgb) == "595959"
    one_cell = doc.add_table(rows=1, cols=1)
    one_cell.cell(0, 0).text = "Example Foundation grant"
    two_cells = doc.add_table(rows=1, cols=2)
    two_cells.cell(0, 0).text = "CViche-looking start"
    assert not is_cviche_box(one_cell) and not is_cviche_box(two_cells)


def test_a_cviche_box_spans_the_column_with_padding_and_its_own_type_scale():
    """#1388: 6pt/8pt cell padding, the full text width, and 10pt text in
    distinct levels: group label bold with space above (none when first),
    "Removed:"/"Kept:" in italic with the quote hanging, the pair kept together."""
    doc = Document()
    cell = add_cviche_box(doc, "CViche review notes: delete this box before sending")
    tbl_pr = doc.tables[0]._tbl.tblPr
    assert tbl_pr.find(qn("w:tblW")).get(qn("w:type")) == "pct"
    assert tbl_pr.find(qn("w:tblW")).get(qn("w:w")) == "5000"
    mar = tbl_pr.find(qn("w:tblCellMar"))
    assert {e.tag.split("}")[1]: e.get(qn("w:w")) for e in mar} == {
        "top": "120", "bottom": "120", "left": "160", "right": "160"}
    first = cviche_box_group(cell, "Removed as near-duplicates (1)", first=True)
    second = cviche_box_group(cell, "PubMed lookup failed (1)", first=False)
    text = cviche_box_text(cell, "We kept one copy of each.")
    item = cviche_box_item(cell, "Didactic Teaching")
    removed = cviche_box_pair(cell, "Removed:", '"a"', last=False)
    kept = cviche_box_pair(cell, "Kept:", '"b"', last=True)
    assert first.paragraph_format.space_before.pt == 0 and second.paragraph_format.space_before.pt == 6
    assert first.runs[0].bold and first.runs[0].font.size.pt == 10
    assert text.runs[0].font.size.pt == 10 and text.paragraph_format.space_after.pt == 3
    assert item.paragraph_format.first_line_indent < 0  # hanging bullet
    assert removed.runs[0].italic and removed.runs[0].text == "Removed:\t"
    assert removed.paragraph_format.space_after.pt == 0 and removed.paragraph_format.keep_with_next
    assert kept.paragraph_format.space_after.pt == 3
    assert removed.paragraph_format.first_line_indent < 0  # the quote hangs under its opening mark



# ---- #2241: a reply cut off at the token cap ----

def _cut_off_llm(content, answers=None):
    """call_llm on a cut-off reply: the partial reply only with
    keep_truncated=True, as the real one; `answers` maps a system prompt to a
    whole reply for the calls that are not cut off."""
    from unified_pipeline.llm.bedrock import LLMTruncatedError

    result = {'content': content, 'cost': 0.004, 'prompt_tokens': 9, 'completion_tokens': 5,
              'finish_reason': 'length'}

    def fake(*args, **kwargs):
        whole = (answers or {}).get(kwargs['messages'][0]['content'])
        if whole is not None:
            return {'content': whole, 'cost': 0.001}
        if kwargs.get('keep_truncated'):
            return result
        raise LLMTruncatedError('cut', stop_reason='max_tokens', result=result)
    return fake


def test_a_cut_off_reclassify_reply_keeps_the_entry_whole_as_before(monkeypatch):
    """The partial reply covers too little of the source, so the entry stays
    whole and the reply is counted, as before call_llm raised on it."""
    cut = '\n'.join(f'KEEP: {line}' for line in _FUSED_LINES[:3]) + '\nKEEP: Doe J, Ro'
    monkeypatch.setattr(s6, 'call_llm', _cut_off_llm(cut))
    gen = WCMTemplateGenerator(verbose=False)

    assert gen._reclassify_entry_segments(_FUSED_TEXT, 'T') is None
    assert gen.stats[RECLASSIFY_FAILURE_STAT] == 1
    assert (gen.llm_usage.truncated_calls, gen.llm_usage.cost) == (1, pytest.approx(0.004))


def test_a_cut_off_named_reach_reply_files_national_and_is_billed(monkeypatch):
    gen = _reach_generator(monkeypatch, _cut_off_llm('{"reach": "Inter'))

    assert gen._classify_geographic_scope(_PRESENTATION) == 'National'
    assert gen.stats[GEO_SCOPE_FAILURE_STAT] == 1
    assert gen.llm_usage.truncated_calls == 1


def test_a_cut_off_distance_reply_files_national_and_is_billed(monkeypatch):
    llm = _cut_off_llm('{"scope": "Regi', answers={NAMED_REACH_SYSTEM_PROMPT: json.dumps({'reach': 'none'})})
    gen = _reach_generator(monkeypatch, llm)

    assert gen._classify_geographic_scope(_PRESENTATION) == 'National'
    assert gen.llm_usage.truncated_calls == 1
