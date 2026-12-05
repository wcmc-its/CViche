"""Regression test for issue #317: M1 (Research Activities) entries silently
dropped when the Stage 4.5 research summary is absent.

`_fill_research_summary` renders only the Stage 4.5 synthesized summary; the raw
M1 entries are consumed upstream by Stage 4.5. When Stage 4.5 produced nothing,
the summary did not render AND M1 was in `mapped_codes` (excluded from the
appendix), so M1 content vanished (C0ZGFW). The fix makes `_fill_research_summary`
report whether it rendered, and routes M1 entries to the appendix when it did not.

Self-contained: no DB, no network, no PII. Uses the bundled WCM template and
python-docx. The LLM-driven appendix-reconsider pass is neutralized so the test
is deterministic and needs no credentials. Run with:

    python3 -m pytest src/unified_pipeline/tests/test_m1_appendix_fallback.py -p no:cacheprovider
"""

import json
import sys
from pathlib import Path

import pytest
from docx import Document

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage6.normalization import _squash  # noqa: E402
from unified_pipeline.stage6.render_check import (  # noqa: E402
    _RENDER_TOKEN_RE,
    _norm,
    m1_record_rendered,
    token_pairs,
)
from unified_pipeline.stage_6_word_template import WCMTemplateGenerator  # noqa: E402

M1_TOKEN = "DISTINCTIVE_M1_TOKEN"


_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _output_text(docx_path) -> str:
    """Every paragraph's w:t text, tracked insertions included -- python-docx's
    `paragraph.text` skips runs inside w:ins, which is how stage 6 writes the
    research summary and Appendix lines."""
    body = Document(str(docx_path)).element.body
    return "\n".join("".join(t.text or "" for t in p.iter(f"{_W_NS}t"))
                     for p in body.iter(f"{_W_NS}p"))


def _render(tmp_path, entries, research_summary=None) -> str:
    gen = WCMTemplateGenerator(verbose=False)
    # Neutralize the LLM-driven appendix-reconsider pass: isolates the routing
    # under test and keeps the render deterministic + credential-free.
    gen._reconsider_appendix_entries = lambda: None
    data = {"document_uid": "TESTAA", "entries": entries}
    ip = tmp_path / "in.json"
    op = tmp_path / "out.docx"
    ip.write_text(json.dumps(data))
    summary_path = None
    if research_summary is not None:
        summary_path = tmp_path / "summary.json"
        summary_path.write_text(json.dumps({"research_summary": research_summary}))
    gen.generate(str(ip), str(op), research_summary_path=str(summary_path) if summary_path else None)
    return _output_text(op)


def test_m1_entry_rendered_when_no_research_summary(tmp_path):
    """The bug: with no Stage 4.5 summary, the M1 entry rendered nowhere. After
    the fix it falls through to the appendix and its content survives."""
    entries = [
        {"text": "Name: Jane Q. Public, MD", "taxonomy_code": "A",
         "extracted_fields": {}, "element_idx_start": 0},
        {"text": f"The {M1_TOKEN} research program on widget dynamics ran 2010 to 2014",
         "taxonomy_code": "M1", "extracted_fields": {"narrative": "ran 2010 to 2014"},
         "element_idx_start": 5},
    ]
    text = _render(tmp_path, entries)
    assert M1_TOKEN in text, "M1 entry was dropped when no research summary rendered"


def test_fill_research_summary_reports_whether_it_rendered():
    """The signal the fix depends on: False when nothing renders."""
    gen = WCMTemplateGenerator(verbose=False)
    assert gen._fill_research_summary(None) is False
    assert gen._fill_research_summary({"research_summary": {"text": ""}}) is False
    assert gen._fill_research_summary({"research_summary": {"text": "too short"}}) is False


RECODED_TOKEN = "DISTINCTIVE_RECODED_TOKEN"
OWN_M1_TOKEN = "DISTINCTIVE_OWN_M1_TOKEN"
SUMMARY_TOKEN = "DISTINCTIVE_SUMMARY_TOKEN"


def _summary(method: str, text: str) -> dict:
    return {"text": text, "generation_method": method, "word_count": len(text.split())}


SUMMARY_TEXT = f"The {SUMMARY_TOKEN} program studies how widget surfaces wear under load."


def _summary_paragraph(tmp_path, method: str, text: str = SUMMARY_TEXT):
    """Render a CV with only a name line and a research summary produced by
    *method*; return the one body paragraph that carries the summary text. A
    verbatim summary renders the CV's M1 entries, so the CV carries *text* as one."""
    summary = _summary(method, text)
    entries = [{"text": "Name: Jane Q. Public, MD", "taxonomy_code": "A",
                "extracted_fields": {}, "element_idx_start": 0}]
    if method == "existing_content":
        entries.append({"text": text, "taxonomy_code": "M1",
                        "extracted_fields": {"narrative": text}, "element_idx_start": 3})
    _render(tmp_path, entries, research_summary=summary)
    body = Document(str(tmp_path / "out.docx")).element.body
    hits = [p for p in body.iter(f"{_W_NS}p")
            if SUMMARY_TOKEN in "".join(t.text or "" for t in p.iter(f"{_W_NS}t"))]
    assert len(hits) == 1, f"expected the summary in exactly one paragraph, found {len(hits)}"
    return hits[0]


def test_owner_verbatim_research_summary_renders_as_plain_text(tmp_path):
    """#1939: an existing_content summary IS the owner's own M1 text. It must not
    be labelled as an "LLM Research Summary" tracked insertion. It is written in
    the document font, and a stray control character in the owner's text is
    stripped rather than failing the render (#552), as the tracked path does."""
    para = _summary_paragraph(tmp_path, "existing_content", SUMMARY_TEXT.replace("program", "pro\x0bgram"))
    assert list(para.iter(f"{_W_NS}ins")) == [], "owner's own text rendered as a tracked insertion"
    runs = para.findall(f"{_W_NS}r")
    assert "".join(t.text or "" for r in runs for t in r.iter(f"{_W_NS}t")) == SUMMARY_TEXT
    assert [r.find(f"{_W_NS}rPr/{_W_NS}sz").get(f"{_W_NS}val") for r in runs] == ["22"]


def test_generated_research_summary_renders_as_llm_tracked_insertion(tmp_path):
    """A generated summary stays a tracked insertion attributed to the LLM."""
    para = _summary_paragraph(tmp_path, "llm_generated")
    insertions = list(para.iter(f"{_W_NS}ins"))
    assert [ins.get(f"{_W_NS}author") for ins in insertions] == ["LLM Research Summary"]
    assert SUMMARY_TOKEN in "".join(t.text or "" for t in insertions[0].iter(f"{_W_NS}t"))


def _recoded_and_own_m1_entries() -> list[dict]:
    """An owner's own M1 research statement, plus a website line stage 3b's
    T-validation recoded from T to M1 (AUTOPSY-s7ab-batch-2026-10-02 class 11)."""
    return [
        {"text": "Name: Jane Q. Public, MD", "taxonomy_code": "A",
         "extracted_fields": {}, "element_idx_start": 0},
        {"text": f"My {OWN_M1_TOKEN} research program studies widget dynamics in depth",
         "taxonomy_code": "M1", "extracted_fields": {"narrative": "widget dynamics"},
         "element_idx_start": 5},
        {"text": f"https://lab.example.org/ - {RECODED_TOKEN} website for the widget lab",
         "taxonomy_code": "M1", "t_validation_applied": True,
         "classification_reasoning": "[T-validation reclassified from T] lab site",
         "extracted_fields": {"narrative": "website for the widget lab", "url": "https://lab.example.org/"},
         "element_idx_start": 9},
    ]


def test_t_validation_recoded_m1_reaches_the_appendix_when_a_generated_summary_renders(tmp_path):
    """Class 11: the generated summary paraphrases M1, so the recoded entry was
    lost. It now reaches the Appendix; the owner's own M1 statement still feeds
    the summary only and is not repeated there."""
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    text = _render(tmp_path, _recoded_and_own_m1_entries(), research_summary=summary)
    assert SUMMARY_TOKEN in text, "the research summary did not render"
    assert RECODED_TOKEN in text, "T-validation-recoded M1 entry rendered nowhere"
    assert OWN_M1_TOKEN not in text, "the owner's own M1 entry leaked to the Appendix"


def test_t_validation_recoded_m1_is_not_repeated_when_the_summary_is_the_m1_text(tmp_path):
    """A verbatim summary (generation_method existing_content) renders every M1
    entry itself, the recoded one included, so the Appendix must not repeat it."""
    summary = _summary("existing_content",
                       f"The {SUMMARY_TOKEN} summary is the CV's own M1 text, joined verbatim here.")
    text = _render(tmp_path, _recoded_and_own_m1_entries(), research_summary=summary)
    assert (text.count(OWN_M1_TOKEN), text.count(RECODED_TOKEN)) == (1, 1)


def test_t_validation_recoded_m1_is_written_once_when_no_summary_renders(tmp_path):
    """With no summary every M1 entry already reaches the Appendix through the
    unmapped-code path (#317); the recoded one must not be added a second time."""
    text = _render(tmp_path, _recoded_and_own_m1_entries())
    assert text.count(RECODED_TOKEN) == 1
    assert text.count(OWN_M1_TOKEN) == 1


# AUTOPSY-EBYSBC-batch-2026-10-02 class E27: a dated M1 record (a position, a
# project) handed to a generated summary that never reproduces it rendered
# nowhere. "Quorvex", "Zentrix", "Plimsoll" and "Vantorel" are invented words
# that occur nowhere else in the fixtures or the bundled template.
RECORD_TOKEN = "Quorvex"
SHORT_RECORD_TOKEN = "Zentrix"
PROSE_FIELDS_TOKEN = "Plimsoll"
EMPTY_FIELDS_TOKEN = "Vantorel"


def _dated_record() -> dict:
    return {"text": f"2004-2007: Research Associate, {RECORD_TOKEN} Widget Institute, "
                    "Springfield; studied gear lubrication kinetics",
            "taxonomy_code": "M1",
            "extracted_fields": {"position": "Research Associate",
                                 "institution": f"{RECORD_TOKEN} Widget Institute",
                                 "start_date": "2004", "end_date": "2007", "narrative": None},
            "element_idx_start": 12}


def _record_entries(*records: dict) -> list[dict]:
    """The owner's own prose M1 statement plus *records*."""
    return _recoded_and_own_m1_entries()[:2] + list(records)


def _render_with_sidecar(tmp_path, entries, research_summary=None) -> tuple[str, list[dict]]:
    """The output text and the sidecar's M1 Appendix-diversion warnings."""
    text = _render(tmp_path, entries, research_summary=research_summary)
    sidecar = json.loads((tmp_path / "TESTAA_render_warnings.json").read_text())
    return text, [w for w in sidecar["warnings"]
                  if w.get("check") == "appendix_diversion" and w.get("code") == "M1"]


def _prose_m1_entries() -> list[dict]:
    """Two M1 entries that are prose, not records: only the prose fields are
    populated, or a record field is present but empty."""
    return [
        {"text": f"Our {PROSE_FIELDS_TOKEN} group asks how widget surfaces wear under repeated load",
         "taxonomy_code": "M1", "element_idx_start": 16,
         "extracted_fields": {"narrative": "how widget surfaces wear", "description": "surface wear",
                              "research_area": "tribology"}},
        {"text": f"A {EMPTY_FIELDS_TOKEN} theme across the program concerns lubricant chemistry broadly",
         "taxonomy_code": "M1", "element_idx_start": 18,
         "extracted_fields": {"narrative": "lubricant chemistry", "start_date": None, "title": ""}},
    ]


def test_dated_m1_record_a_generated_summary_leaves_out_reaches_the_appendix(tmp_path):
    """E27: the record reaches the Appendix with its own warning reason; the
    owner's prose statements still feed the summary only."""
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    entries = _record_entries(_dated_record(), *_prose_m1_entries())
    text, diversions = _render_with_sidecar(tmp_path, entries, summary)
    assert SUMMARY_TOKEN in text
    assert text.count(RECORD_TOKEN) == 1, "the dated M1 record rendered nowhere, or twice"
    for token in (OWN_M1_TOKEN, PROSE_FIELDS_TOKEN, EMPTY_FIELDS_TOKEN):
        assert token not in text, f"a prose M1 entry ({token}) leaked to the Appendix"
    assert [(w["code"], w["reason"], w["count"]) for w in diversions] == [
        ("M1", "m1_record_not_in_summary", 1)]


def test_dated_m1_record_the_summary_reproduces_is_not_repeated(tmp_path):
    """The summary paragraph is a tracked insertion; it still counts as the
    page the reader sees, so a record it carries stays out of the Appendix."""
    summary = _summary("llm_generated",
                       f"From 2004 to 2007 Dr. Public was a Research Associate at the {RECORD_TOKEN} "
                       "Widget Institute in Springfield, studying gear lubrication kinetics.")
    text = _render(tmp_path, _record_entries(_dated_record()), research_summary=summary)
    assert text.count(RECORD_TOKEN) == 1


def test_dated_m1_record_too_short_to_verify_stays_out(tmp_path):
    """A record with too few distinctive words cannot be proven absent, so it
    is not added: the Appendix only takes a verified miss."""
    short = {"text": f"2019-2020: {SHORT_RECORD_TOKEN} lab", "taxonomy_code": "M1",
             "extracted_fields": {"start_date": "2019", "end_date": "2020"}, "element_idx_start": 14}
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    text = _render(tmp_path, _record_entries(short), research_summary=summary)
    assert SHORT_RECORD_TOKEN not in text


def test_dated_m1_record_is_not_repeated_when_the_summary_is_the_m1_text(tmp_path):
    summary = _summary("existing_content",
                       f"The {SUMMARY_TOKEN} summary is the CV's own M1 text, joined verbatim here.")
    text = _render(tmp_path, _record_entries(_dated_record()), research_summary=summary)
    assert text.count(RECORD_TOKEN) == 1


def _m1_paragraph_texts(docx_path) -> list[str]:
    """The text of each body paragraph after the RESEARCH ACTIVITIES heading's
    blank spacer, up to the next blank paragraph."""
    paras = ["".join(t.text or "" for t in p.iter(f"{_W_NS}t"))
             for p in Document(str(docx_path)).element.body.iter(f"{_W_NS}p")]
    start = next(i for i, text in enumerate(paras) if "RESEARCH ACTIVITIES" in text.upper()) + 2
    end = next(i for i in range(start, len(paras)) if not paras[i].strip())
    return paras[start:end]


def test_verbatim_summary_renders_every_m1_entry_in_cv_order_and_not_the_artifact_text(tmp_path):
    """Paul, 2026-12-04: a CV with M1 entries gets its own text, every entry,
    verbatim, one paragraph each, in CV order -- the records too. The artifact's
    joined text is not what renders; the entries stage 6 was given are."""
    entries = _record_entries(_dated_record(), *_prose_m1_entries())
    summary = _summary("existing_content",
                       f"The {SUMMARY_TOKEN} text stage 4.5 joined; stage 6 renders the entries instead.")
    text, diversions = _render_with_sidecar(tmp_path, entries, summary)
    m1_texts = [e["text"] for e in entries if e["taxonomy_code"] == "M1"]
    assert _m1_paragraph_texts(tmp_path / "out.docx") == m1_texts
    assert SUMMARY_TOKEN not in text
    for token in (OWN_M1_TOKEN, RECORD_TOKEN, PROSE_FIELDS_TOKEN, EMPTY_FIELDS_TOKEN):
        assert text.count(token) == 1, f"{token} rendered {text.count(token)} times"
    assert diversions == []


def test_verbatim_summary_writes_a_row_receipt_for_every_m1_entry(tmp_path):
    """Each verbatim paragraph is receipted against its entry (#534), so no M1
    entry the summary prints is reported lost."""
    entries = _record_entries(_dated_record(), *_prose_m1_entries())
    _render(tmp_path, entries, research_summary=_summary("existing_content", "unused " * 10))
    sidecar = json.loads((tmp_path / "TESTAA_render_warnings.json").read_text())
    receipt, = [r for r in sidecar["row_receipts"] if r["section"] == "research_summary"]
    assert (receipt["given"], receipt["written"], receipt["lost"]) == (4, 4, [])


def test_verbatim_summary_with_no_m1_entry_renders_nothing():
    """The artifact's joined text never renders on its own: with no M1 entry to
    print, the verbatim summary reports False, as an empty summary does."""
    gen = WCMTemplateGenerator(verbose=False)
    gen.doc = Document(gen.template_path)
    assert gen._fill_research_summary(
        {"research_summary": _summary("existing_content", SUMMARY_TEXT)}, []) is False


def test_dated_m1_record_is_written_once_with_the_old_reason_when_no_summary_renders(tmp_path):
    """No summary: every M1 entry reaches the Appendix through the unmapped-code
    path (#317) and is reported as such, not as a record the summary left out."""
    text, diversions = _render_with_sidecar(tmp_path, _record_entries(_dated_record()))
    assert text.count(RECORD_TOKEN) == 1
    assert [(w["code"], w["reason"], w["count"]) for w in diversions] == [
        ("M1", "renderer_declined", 2)]


def test_t_validation_recoded_m1_with_only_prose_fields_still_reaches_the_appendix(tmp_path):
    """#1328 routes every recode, whether or not stage 4 found a record field
    in it. A recode carrying only `narrative` is not an E27 record, so the
    recode test alone must bring it to the Appendix, with its own reason."""
    entries = _recoded_and_own_m1_entries()
    entries[2]["extracted_fields"] = {"narrative": "website for the widget lab"}
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    text, diversions = _render_with_sidecar(tmp_path, entries, summary)
    assert text.count(RECODED_TOKEN) == 1, "a prose-only T-validation recode rendered nowhere"
    assert [(w["code"], w["reason"], w["count"]) for w in diversions] == [
        ("M1", "t_validation_recoded", 1)]


# Invented token for the instruction-box case below.
BOX_RECORD_TOKEN = "Mardella"


def test_dated_m1_record_is_not_vouched_for_by_the_template_instruction_box(tmp_path):
    """The template's instruction box is still in the document when the M1
    check runs and is deleted before save. A record whose second line shares
    its words with the box's "'Local' refers to the home institution;
    'regional' refers to city, state and nearby states" prompt must not count
    as rendered on the strength of that box text, or it is lost with the box."""
    record = {"text": f"2011-2015: Outreach Liaison, {BOX_RECORD_TOKEN} Widget Office\n"
                      "Linked the home institution with local, regional and nearby states",
              "taxonomy_code": "M1",
              "extracted_fields": {"position": "Outreach Liaison", "start_date": "2011",
                                   "end_date": "2015"},
              "element_idx_start": 20}
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    text = _render(tmp_path, _record_entries(record), research_summary=summary)
    assert "delete this instruction box" not in text.lower()
    assert text.count(BOX_RECORD_TOKEN) == 1, "the instruction box vouched for an M1 record"


# #1429 (AUTOPSY-NDMRSO-batch-2026-10-04): one fragment of a dated M1 record
# vouched for the whole record -- its "<years> Department of <dept>, <school>"
# fragment matched an appointment row, or its project title matched a summary
# paragraph that only shares its topic words. "Gearwick", "Tarnholm" and
# "Pellucid" are invented words.
PROJECT_TOKEN = "Pellucid"


def _project_record() -> dict:
    return {"text": "2015 to 2017 Department of Gearwork, Tarnholm Widget University\t"
                    "Principal Investigator: Robin Gearwick\t"
                    f"Description: {PROJECT_TOKEN} lubricant fatigue modelling in planetary gearboxes",
            "taxonomy_code": "M1",
            "extracted_fields": {"start_date": "2015", "end_date": "2017",
                                 "department": "Department of Gearwork",
                                 "narrative": "lubricant fatigue modelling in planetary gearboxes"},
            "element_idx_start": 22}


def _letter_token_sets(*lines: str) -> list[set]:
    return [set(_RENDER_TOKEN_RE.findall(_norm(line))) for line in lines]


def _haystack(*lines: str) -> str:
    return "\x00".join(_squash(line) for line in lines)


def _rendered(text: str, *lines: str) -> bool | None:
    """`m1_record_rendered` of *text* against an output made of *lines*."""
    return m1_record_rendered(text, _haystack(*lines), _letter_token_sets(*lines),
                              [token_pairs(line) for line in lines])


def test_m1_record_is_not_vouched_for_by_its_date_and_department_fragment():
    """The record's leading fragment matches an appointment row word for word;
    the record as a whole is not on the page."""
    text = _project_record()["text"]
    appointment = "2015-2017 Assistant Professor, Department of Gearwork, Tarnholm Widget University"
    assert _rendered(text, appointment) is False


def test_m1_record_is_not_vouched_for_by_its_title_inside_a_summary_paragraph():
    summary = ("Dr. Public's program studies lubricant fatigue modelling in planetary gearboxes, "
               "with ongoing work on bearing wear, surface coatings and industrial reliability.")
    text = _project_record()["text"]
    assert _rendered(text, summary) is False


def test_m1_record_rendered_whole_on_one_line_counts_as_rendered():
    """A row that carries the record's own words, reformatted, still vouches."""
    row = ("Principal Investigator Robin Gearwick | Department of Gearwork, Tarnholm Widget University | "
           f"{PROJECT_TOKEN} lubricant fatigue modelling in planetary gearboxes | 2015-2017")
    text = _project_record()["text"]
    assert _rendered(text, row) is True


def test_m1_record_rendered_verbatim_counts_as_rendered():
    text = "2015 to 2017 Tarnholm gear study"
    assert m1_record_rendered(text, _haystack("x", text), _letter_token_sets("x"), [set()]) is True


def test_m1_record_with_too_few_tokens_is_not_verifiable():
    assert _rendered("2019-2020: Tarnholm lab", "x") is None


def test_dated_m1_record_whose_title_a_summary_shares_reaches_the_appendix(tmp_path):
    """End to end: under #1360 the record's title fragment matched the summary
    paragraph at the overlap share and the record rendered nowhere."""
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on lubricant fatigue modelling in "
                       "planetary gearboxes and widget dynamics.")
    text, diversions = _render_with_sidecar(tmp_path, _record_entries(_project_record()), summary)
    assert text.count(PROJECT_TOKEN) == 1, "the M1 project record rendered nowhere"
    assert [(w["code"], w["reason"], w["count"]) for w in diversions] == [
        ("M1", "m1_record_not_in_summary", 1)]


# #1572 (AUTOPSY-YUYVIG-batch-2026-10-08): stage 4 extracted a date from some
# items of an M1 list and nothing but `narrative` from the rest, so only the
# dated items counted as records and the undated ones were suppressed as prose
# the summary restates (ECXGAT's virus isolates, LTTYWI's numbered projects).
# "Brindlewort", "Quellmoss", "Sarnicle", "Ottervane" and "Kelpridge" are invented.
LIST_HEADING = ["Isolates Characterized"]
UNDATED_ITEM_TOKEN = "Brindlewort"
CREDITED_PROJECT_TOKEN = "Quellmoss"
OTHER_HEADING_PROSE_TOKEN = "Sarnicle"


def _dated_list_item() -> dict:
    return {"text": "Ottervane widget strain OV-7. Isolated from a gearbox outbreak in June 2004 "
                    "and fully sequenced by the laboratory",
            "taxonomy_code": "M1", "hierarchy": LIST_HEADING, "element_idx_start": 30,
            "extracted_fields": {"narrative": "Isolated from a gearbox outbreak", "date": "2004-06"}}


def _undated_list_item() -> dict:
    return {"text": f"{UNDATED_ITEM_TOKEN} widget strain BW-2. First isolation of the strain "
                    "outside a laboratory setting, with complete genome sequence",
            "taxonomy_code": "M1", "hierarchy": LIST_HEADING, "element_idx_start": 32,
            "extracted_fields": {"narrative": "First isolation of the strain outside a laboratory"}}


def _other_heading_prose() -> dict:
    return {"text": f"My {OTHER_HEADING_PROSE_TOKEN} program asks how widget gears wear and fail "
                    "under sustained cyclic loading in the field",
            "taxonomy_code": "M1", "hierarchy": ["Research Interests"], "element_idx_start": 4,
            "extracted_fields": {"narrative": "how widget gears wear and fail"}}


def test_undated_m1_list_item_under_a_record_heading_reaches_the_appendix(tmp_path):
    """The undated sibling of a dated M1 record is an item of the same record
    list; the generated summary never names it, so it reaches the Appendix. A
    prose statement under another heading still feeds the summary only."""
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    entries = _record_entries(_other_heading_prose(), _dated_list_item(), _undated_list_item())
    text, diversions = _render_with_sidecar(tmp_path, entries, summary)
    assert text.count(UNDATED_ITEM_TOKEN) == 1, "the undated M1 list item rendered nowhere, or twice"
    assert text.count("Ottervane") == 1
    for token in (OWN_M1_TOKEN, OTHER_HEADING_PROSE_TOKEN):
        assert token not in text, f"a prose M1 entry ({token}) leaked to the Appendix"
    assert [(w["code"], w["reason"], w["count"]) for w in diversions] == [
        ("M1", "m1_record_not_in_summary", 2)]


def test_undated_m1_list_item_the_summary_reproduces_is_not_repeated(tmp_path):
    """The sibling rule only makes the item a record; a record the page already
    carries, the summary paragraph included, still stays out."""
    summary = _summary("llm_generated",
                       f"Dr. Public's group reported {UNDATED_ITEM_TOKEN} widget strain BW-2, the first "
                       "isolation of the strain outside a laboratory setting, with complete genome sequence.")
    text = _render(tmp_path, _record_entries(_dated_list_item(), _undated_list_item()), summary)
    assert text.count(UNDATED_ITEM_TOKEN) == 1


def test_m1_project_with_only_narrative_but_an_investigator_credit_is_a_record(tmp_path):
    """A numbered project whose title, investigators and years stage 4 filed
    under `narrative` alone is a record by its credit line, with no dated sibling."""
    project = {"text": f"7. Thermal Evaluation of {CREDITED_PROJECT_TOKEN} Gear Degeneration.\t"
                       "Investigators: Drs. Kelpridge and Public, 1988-1990.",
               "taxonomy_code": "M1", "hierarchy": ["Research Projects"], "element_idx_start": 40,
               "extracted_fields": {"narrative": "Thermal Evaluation of Gear Degeneration"}}
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    text = _render(tmp_path, _record_entries(project), summary)
    assert text.count(CREDITED_PROJECT_TOKEN) == 1, "the credited M1 project rendered nowhere"



# #1572 residual (AUTOPSY-YUYVIG-batch-2026-10-08): the overlap share alone let
# a same-topic row vouch for a different study -- a project title against a
# publication on a related question (LTTYWI 403, 415), a short list item against
# the summary paragraph or a publication (ECXGAT 2287, 2290, 2291). The vouching
# line must also repeat the record's wording: `M1_RECORD_MIN_SHARED_PAIRS`
# adjacent token pairs. "Zorvane", "Fennimarsh" and "Kelpridge" are invented.
def test_m1_project_is_not_vouched_for_by_a_same_topic_publication():
    """6 of the project's 8 tokens sit in the publication row (0.75), but only
    2 of its adjacent pairs: the row reports a different study."""
    project = "31. Acoustic Survey of Zorvane Spindle Cracking.\tInvestigators: Drs. Kelpridge and Public, 1961-1963."
    publication = ("44. Kelpridge RQ, Public JQ. Zorvane spindle loads measured by an acoustic probe "
                   "for grading of cracking in turbines. Gear Guild; 1966.")
    assert _rendered(project, publication) is False


def test_m1_project_is_vouched_for_by_the_publication_of_the_same_study():
    project = "62. Spindle Wear Under Fennimarsh Lubricant Cycling.\tInvestigators: Drs. Kelpridge and Public, 1968."
    publication = ("77. Kelpridge RQ, Public JQ. Spindle wear under Fennimarsh lubricant cycling in "
                   "bench gearboxes. Gear Rev. 1971.")
    assert _rendered(project, publication) is True


def test_m1_record_vouched_for_at_exactly_the_minimum_shared_pairs():
    """All six tokens on one line both times; 3 adjacent pairs vouch, 2 do not."""
    record = "Amber Birch Cedar Delta Ember Flint"
    assert _rendered(record, "Amber Birch Cedar Delta | Flint Ember") is True
    assert _rendered(record, "Cedar Amber Birch | Flint Delta Ember") is False


def test_m1_record_with_fewer_pairs_than_the_minimum_needs_all_of_them():
    """A three-token record has two pairs: both on the line vouch, one does not."""
    assert _rendered("Amber Birch Cedar", "Amber and Birch and Cedar") is True
    assert _rendered("Amber Birch Cedar", "Cedar and Amber and Birch") is False


def test_m1_pair_and_overlap_tests_must_hold_on_the_same_line():
    """One line carries the pairs, another the tokens: neither vouches alone."""
    record = "Amber Birch Cedar Delta Ember Flint"
    assert _rendered(record, "Amber Birch Cedar Delta", "Flint Ember Delta Cedar Birch Amber") is False


def test_m1_list_item_whose_words_a_summary_shares_in_another_order_reaches_the_appendix(tmp_path):
    """End to end: the summary carries every word of the isolate item, but not
    its wording, so the item reaches the Appendix once."""
    item = {"text": "Zorvane gear strain ZV-3 from Fennimarsh coastal turbines.",
            "taxonomy_code": "M1", "hierarchy": LIST_HEADING, "element_idx_start": 34,
            "extracted_fields": {"narrative": "Zorvane gear strain from coastal turbines"}}
    summary = _summary("llm_generated",
                       f"Dr. Public's {SUMMARY_TOKEN} group studies coastal turbines and strain in gears, "
                       "including Fennimarsh and Zorvane gearboxes.")
    text, diversions = _render_with_sidecar(tmp_path, _record_entries(_dated_list_item(), item), summary)
    assert text.count("ZV-3") == 1, "the M1 list item the summary only paraphrases rendered nowhere"
    assert [(w["code"], w["reason"], w["count"]) for w in diversions] == [
        ("M1", "m1_record_not_in_summary", 2)]


def test_m1_record_rendered_rejects_unaligned_line_sets():
    """Token and pair sets are index-aligned per output line; a caller that
    builds them from different line lists fails loudly, not by mismatching."""
    record = "Amber Birch Cedar Delta Ember Flint"
    with pytest.raises(ValueError):
        m1_record_rendered(record, _haystack("x"), _letter_token_sets("x", record), [set()])


def test_long_low_coverage_m1_record_renders_whole_in_the_appendix_not_split_into_sections(tmp_path):
    """#1572 WWRSAL-03: a long M1 record stage 4 barely covered took the
    low-coverage overflow, so its Appendix line was cut mid-word and the
    reconsider pass split it and routed its sentences as bullets under
    unrelated headings. An M1 record now renders whole in the Appendix only."""
    tail = "Kelvaron patent on gear lubrication"
    record = {"text": "2007-2010: Postdoctoral fellow, Quorvex Widget Institute. "
                      + "We studied gear lubrication kinetics in turbine housings. " * 20
                      + f"I was awarded a Zentrix career grant. I co-authored the {tail}.",
              "taxonomy_code": "M1", "element_idx_start": 64,
              "extracted_fields": {"narrative": "Postdoctoral fellow", "start_date": "2007",
                                   "end_date": "2010"},
              "extraction_coverage": {"extraction_coverage_percent": 2.0}}
    gen = WCMTemplateGenerator(verbose=False)
    split_calls = []

    def split(text, code):
        split_calls.append(code)
        return [("I was awarded a Zentrix career grant.", "M2A"), (f"I co-authored the {tail}.", "L2")]
    gen._reclassify_entry_segments = split
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    entries = _record_entries(record)
    ip, op, sp = tmp_path / "in.json", tmp_path / "out.docx", tmp_path / "summary.json"
    ip.write_text(json.dumps({"document_uid": "TESTAA", "entries": entries}))
    sp.write_text(json.dumps({"research_summary": summary}))
    gen.generate(str(ip), str(op), research_summary_path=str(sp))
    text = _output_text(op)
    assert split_calls == [], "the M1 record was handed to the reconsider pass"
    assert text.count(tail) == 1, "the M1 record's tail was cut or routed elsewhere"


# #1572 residual LPPQAJ-03 (AUTOPSY-MIX11-batch-2026-11-03): stage 4 split two
# prose M1 entries into narrative-only `stage4_records`, and `_is_m1_record`
# read that list as a populated record field. So both entries counted as
# records, every entry under their heading followed them, and the owner's
# lead research interest went to the Appendix. "Thrennick" and "Molvaster"
# are invented.
SPLIT_PROSE_TOKEN = "Thrennick"
LEAD_INTEREST_TOKEN = "Molvaster"
INTERESTS_HEADING = ["Research Interests"]


def _split_prose_entry(records: list[dict]) -> dict:
    return {"text": f"My {SPLIT_PROSE_TOKEN} work asks how widget gears wear. A second theme "
                    "concerns lubricant chemistry under sustained cyclic loading in the field",
            "taxonomy_code": "M1", "hierarchy": INTERESTS_HEADING, "element_idx_start": 50,
            "extracted_fields": {"narrative": "how widget gears wear", "stage4_records": records}}


def _lead_interest() -> dict:
    return {"text": f"Our {LEAD_INTEREST_TOKEN} program studies widget surface fatigue across "
                    "many operating regimes and gear materials",
            "taxonomy_code": "M1", "hierarchy": INTERESTS_HEADING, "element_idx_start": 48,
            "extracted_fields": {"narrative": "widget surface fatigue"}}


def test_m1_prose_split_into_narrative_only_stage4_records_is_not_a_record(tmp_path):
    """A `stage4_records` list whose records hold only prose fields is not a
    record field: neither the split entry nor its heading sibling reaches the
    Appendix; the generated summary carries them."""
    narrative_only = [{"narrative": "how widget gears wear"}, {"narrative": "lubricant chemistry"}]
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    entries = _record_entries(_lead_interest(), _split_prose_entry(narrative_only))
    text, diversions = _render_with_sidecar(tmp_path, entries, summary)
    assert SUMMARY_TOKEN in text
    for token in (SPLIT_PROSE_TOKEN, LEAD_INTEREST_TOKEN):
        assert token not in text, f"a prose M1 entry ({token}) leaked to the Appendix"
    assert diversions == []


def test_m1_stage4_record_with_a_record_field_still_makes_the_entry_a_record(tmp_path):
    """A record inside `stage4_records` that fills a field outside the prose
    fields is judged as before: the entry is a record and its heading follows."""
    dated = [{"narrative": "how widget gears wear", "start_date": "2004"},
             {"narrative": "lubricant chemistry"}]
    summary = _summary("llm_generated",
                       f"Dr. Public leads a {SUMMARY_TOKEN} program on widget dynamics and their control.")
    entries = _record_entries(_lead_interest(), _split_prose_entry(dated))
    text, diversions = _render_with_sidecar(tmp_path, entries, summary)
    assert text.count(SPLIT_PROSE_TOKEN) == 1, "the dated split M1 entry rendered nowhere, or twice"
    assert text.count(LEAD_INTEREST_TOKEN) == 1, "its heading sibling rendered nowhere, or twice"
    assert [(w["code"], w["reason"], w["count"]) for w in diversions] == [
        ("M1", "m1_record_not_in_summary", 2)]
