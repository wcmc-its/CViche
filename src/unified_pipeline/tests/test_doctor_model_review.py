"""doctor/lints/model_review.py: lint 14bi, the model reading the source beside the output (#2172).

No model is called: `call` is a stub with call_llm's signature. Synthetic text only.
"""

import json
import threading

import pytest

from unified_pipeline.doctor.lints import model_review as mr
from unified_pipeline.doctor.shared import STATUS_SKIPPED
from unified_pipeline.llm_client import LlmUsage

OUTPUT = "[O1] EDUCATION\n[O2.0] | Degree | Institution | Dates |\n[O2.1] | MD | Example School |  |"


def _entry(idx, text, hierarchy=("EDUCATION",), etype="paragraph"):
    return {"element_idx_start": idx, "element_idx_end": idx, "element_type": etype,
            "text": text, "hierarchy": list(hierarchy)}


def _stage2(*entries):
    return {"document_uid": "TEST01", "entries": list(entries)}


def _echo_first(user):
    """An extent check that finds nothing to change in the first reading."""
    return f'{{"findings": {user.split("FIRST:", 1)[1].split("REVERSE:", 1)[0]}}}'


class _Stub:
    """call_llm's shape. ``replies`` maps a source tag ("[E3]") to the forward
    pass's reply for the chunk that holds it, since the calls after the first
    run concurrently; ``reverse`` answers every output section, and ``extent``
    every extent check (by default, the first reading unchanged). A reply that
    is an exception is raised."""

    def __init__(self, replies, reverse='{"findings": []}', extent=_echo_first):
        self.replies = replies
        self.reverse = reverse
        self.extent = extent
        self.calls = []
        self._lock = threading.Lock()

    def users(self, opening):
        """The user messages of one pass, by the words they open with."""
        return [m[-1]["content"] for _, m in self.calls if m[-1]["content"].startswith(opening)]

    def __call__(self, stage, messages, response_format=None, **kwargs):
        with self._lock:
            self.calls.append((stage, messages))
        user = messages[-1]["content"]
        if user.startswith("OUTPUT SECTION"):
            reply = self.reverse
        elif user.startswith("EXTENT CHECK"):
            reply = self.extent(user) if callable(self.extent) else self.extent
        else:
            reply = next(r for tag, r in self.replies.items() if tag in user)
        if isinstance(reply, Exception):
            raise reply
        return {"content": reply, "cost": 0.01, "prompt_tokens": 100, "completion_tokens": 10,
                "cache_read_tokens": 80, "cache_write_tokens": 0}


def _reply(*claims):
    return json.dumps({"findings": list(claims)})


def _claim(idx, kind="wrong_value", output="MD | Example School | 2010", source="MD, Example School, 2009"):
    return {"idx": idx, "kind": kind, "severity": "high", "confidence": "high",
            "source_quote": source, "output_quote": output, "output_block": "O2.1",
            "why": "The output gives 2010; the CV says 2009."}


# --- chunking -------------------------------------------------------------------

def test_chunks_follow_top_level_headings_and_name_the_path():
    stage2 = _stage2(
        _entry(0, "EDUCATION", etype="header"),
        _entry(1, "MD, Example School, 2009", hierarchy=("EDUCATION", "Degrees")),
        _entry(2, "", etype="break"),
        _entry(3, "GRANTS", hierarchy=("GRANTS",), etype="header"),
        _entry(4.1, "R01 Example\tgrant", hierarchy=("GRANTS",)))
    first, second = mr.review_chunks(stage2)
    assert first.top == "EDUCATION" and second.top == "GRANTS"
    assert first.lines == ["[E0] ## EDUCATION", "(heading path: EDUCATION > Degrees)",
                           "[E1] MD, Example School, 2009"]
    assert second.lines == ["[E3] ## GRANTS", "[E4.1] R01 Example\tgrant"]
    assert second.idxs == frozenset({3, 4})


def test_a_long_section_is_cut_at_the_entry_ceiling(monkeypatch):
    monkeypatch.setattr(mr, "CHUNK_MAX_ENTRIES", 2)
    chunks = mr.review_chunks(_stage2(*(_entry(i, f"Course {i}") for i in range(5))))
    assert [sorted(c.idxs) for c in chunks] == [[0, 1], [2, 3], [4]]


# --- the model's reply ------------------------------------------------------------

@pytest.mark.parametrize("text", [
    '{"findings": []}',
    'Here you are:\n```json\n{"findings": []}\n```',
    'Sure. {"findings": []} Done.',
])
def test_a_reply_parses_bare_fenced_or_wrapped(text):
    assert mr.parse_reply(text) == []


def test_a_raw_tab_inside_a_quote_still_parses():
    """A CV's tab layout reaches the quotes as raw tabs, which strict JSON refuses."""
    assert mr.parse_reply('{"findings": [{"why": "a\tb"}]}') == [{"why": "a\tb"}]


def test_a_reply_with_no_findings_list_is_none():
    assert mr.parse_reply("I could not do that.") is None
    assert mr.parse_reply('{"result": []}') is None


# --- one claim -> one finding --------------------------------------------------------

def test_a_claim_becomes_an_info_finding_the_scorer_can_locate():
    chunk = mr.review_chunks(_stage2(_entry(12, "MD, Example School, 2009")))[0]
    finding = mr.claim_finding(_claim(["E12"]), chunk)
    assert finding["lint"] == mr.MODEL_REVIEW_LINT and finding["severity"] == "INFO"
    assert finding["message"] == f"{mr.KIND_LABELS['wrong_value']}: The output gives 2010; the CV says 2009."
    # Output quote first (where a comment can sit), then the CV's, then the entry
    # index doctor_vs_autopsy.py matches labels by.
    assert finding["evidence"] == ["MD | Example School | 2010", "MD, Example School, 2009", "entry 12"]


#: The measurement behind each WARN kind's PRECISION.md shape row.
WARN_KIND_MEASUREMENTS = {"field_lost": "MR-O1", "misplaced": "MR-O1", "split": "MR-O1", "record_lost": "MR-H1"}
#: PRECISION.md's WARN bar: 80% as worded, on 10 or more judged.
WARN_BAR_PRECISION = 0.8
WARN_BAR_JUDGED = 10


@pytest.mark.parametrize("kind", sorted(mr.KIND_LABELS))
def test_a_warn_kind_is_warn_and_reads_its_own_precision_row(kind):
    """MR-O1, MR-H1: only the kinds over the WARN bar (a lost detail, a lost
    record, a wrong section, a cut entry) count toward the score, and each reads the
    PRECISION.md shape row of its label, so rewording a label cannot silently
    drop it back to the lint's pooled row."""
    from unified_pipeline.doctor.precision import finding_precision

    chunk = mr.review_chunks(_stage2(_entry(12, "MD, Example School, 2009")))[0]
    finding = mr.claim_finding(_claim(["E12"], kind=kind), chunk)
    warn = kind in WARN_KIND_MEASUREMENTS
    assert finding["severity"] == ("WARN" if warn else "INFO")
    row = finding_precision(finding["lint"], finding["message"])
    assert (row.shape == mr.KIND_LABELS[kind]) is warn
    assert row.measured == WARN_KIND_MEASUREMENTS.get(kind, "MR-V2")
    if warn:
        assert row.precision >= WARN_BAR_PRECISION and row.judged >= WARN_BAR_JUDGED


@pytest.mark.parametrize("kind", sorted(mr.KIND_LABELS))
def test_a_messages_severity_is_the_one_its_claim_gets_today(kind):
    """The quality score reads a stored finding's severity back from its
    message (#1595, 2026-12-08), so the two must agree for every kind."""
    chunk = mr.review_chunks(_stage2(_entry(12, "MD, Example School, 2009")))[0]
    finding = mr.claim_finding(_claim(["E12"], kind=kind), chunk)
    assert mr.message_severity(finding["message"]) == finding["severity"]


def test_a_message_naming_no_kind_has_no_severity():
    assert mr.message_severity(f"{mr.NOT_CHECKED_PREFIX}3 of 9 chunks not checked") is None
    assert mr.message_severity(mr.KIND_LABELS["record_lost"]) is None  # the label alone, no claim


def test_an_absent_output_quote_is_dropped_and_a_bare_index_is_read():
    chunk = mr.review_chunks(_stage2(_entry(7, "Example Award, 2015")))[0]
    finding = mr.claim_finding(_claim([7], kind="record_lost", output="ABSENT", source="Example Award, 2015"), chunk)
    assert finding["evidence"] == ["Example Award, 2015", "entry 7"]


@pytest.mark.parametrize("claim", [
    _claim(["E99"]),                      # names no element of its chunk
    _claim(["E12"], kind="looks_odd"),    # a kind the lint does not know
    _claim("not an index"),
])
def test_a_claim_the_lint_cannot_place_is_dropped(claim):
    chunk = mr.review_chunks(_stage2(_entry(12, "MD, Example School, 2009")))[0]
    assert mr.claim_finding(claim, chunk) is None


# --- the lint ---------------------------------------------------------------------------

def test_off_is_a_skip_and_calls_nothing():
    [skip] = mr.lint_model_review(_stage2(_entry(1, "x")), OUTPUT, None, None)
    assert skip["status"] == STATUS_SKIPPED and skip["reason"] == "off"


def test_an_empty_output_document_is_a_skip():
    stub = _Stub({})
    [skip] = mr.lint_model_review(_stage2(_entry(1, "x")), "  ", stub, LlmUsage())
    assert skip["status"] == STATUS_SKIPPED and not stub.calls


def test_each_chunk_is_one_call_on_the_review_stage_and_its_cost_is_counted(monkeypatch):
    monkeypatch.setattr(mr, "CHUNK_MAX_ENTRIES", 1)
    stub = _Stub({"[E1]": _reply(_claim(["E1"])), "[E2]": _reply(),
                  "[E3]": _reply(_claim(["E3"], kind="duplicated"))})
    usage = LlmUsage()
    findings = mr.lint_model_review(
        _stage2(_entry(1, "MD, Example School, 2009"), _entry(2, "BS"), _entry(3, "PhD")), OUTPUT, stub, usage)
    assert [f["evidence"][-1] for f in findings] == ["entry 1", "entry 3"]  # chunk order
    assert {stage for stage, _ in stub.calls} == {mr.MODEL_REVIEW_STAGE}
    system, user = stub.calls[0][1]
    assert system["role"] == "system" and system["content"].startswith(mr.REVIEW_PROMPT)
    assert system["content"].endswith(OUTPUT)  # the whole output, behind the prompt, for the cache
    assert "[E1] MD, Example School, 2009" in user["content"]
    assert len(stub.users("SOURCE CHUNK")) == 3 and len(stub.users("OUTPUT SECTION")) == 1
    assert len(stub.users("EXTENT CHECK")) == 2  # not the chunk nobody said anything about
    assert usage.cost == pytest.approx(0.06) and usage.cache_read_tokens == 480


def test_a_first_call_that_raises_stops_the_review():
    """An outage or a model the role may not invoke would fail every call."""
    stub = _Stub({"[E1]": RuntimeError("AccessDenied"), "[E2]": _reply()})
    findings = mr.lint_model_review(
        _stage2(_entry(1, "a", hierarchy=("A",)), _entry(2, "b", hierarchy=("B",))), OUTPUT, stub, LlmUsage())
    assert [f["status"] for f in findings] == [STATUS_SKIPPED]
    assert "the review call failed (RuntimeError" in findings[0]["message"]
    assert len(stub.calls) == 1


def test_a_later_failure_or_unparseable_reply_is_named_and_the_rest_still_count():
    stub = _Stub({"[E1]": _reply(), "[E2]": RuntimeError("Throttling"), "[E3]": "no json here",
                  "[E4]": _reply(_claim(["E4"]))})
    stage2 = _stage2(*(_entry(i, f"record {i}", hierarchy=(f"S{i}",)) for i in range(1, 5)))
    findings = mr.lint_model_review(stage2, OUTPUT, stub, LlmUsage())
    assert findings[0]["evidence"][-1] == "entry 4"
    [not_checked] = findings[1:]
    assert not_checked["message"].startswith(f"{mr.NOT_CHECKED_PREFIX}2 of 4 source chunks not checked")
    assert any(label.startswith("RuntimeError") for label in not_checked["evidence"])
    assert "unparseable reply" in not_checked["evidence"]


def test_a_cv_past_the_call_ceiling_is_checked_up_to_it_and_says_so(monkeypatch):
    monkeypatch.setattr(mr, "MAX_CHUNKS", 2)
    stub = _Stub({"[E": _reply()})
    stage2 = _stage2(*(_entry(i, f"record {i}", hierarchy=(f"S{i}",)) for i in range(1, 5)))
    findings = mr.lint_model_review(stage2, OUTPUT, stub, LlmUsage())
    assert len(stub.users("SOURCE CHUNK")) == 2
    assert findings[-1]["message"] == (f"{mr.NOT_CHECKED_PREFIX}2 of 4 source chunks not checked "
                                       f"(only the first 2 are reviewed)")


# --- the reverse and extent passes (#2291) --------------------------------------------------

def _two_chunks():
    return _stage2(_entry(1, "MD, Example School, 2009", hierarchy=("A",)),
                   _entry(2, "Example Award, 2015", hierarchy=("B",)))


def _not_checked(findings):
    return [f["message"] for f in findings if f["message"].startswith(mr.NOT_CHECKED_PREFIX)]


def test_the_reverse_pass_reads_the_output_against_the_whole_source():
    stub = _Stub({"[E": _reply()})
    mr.lint_model_review(_two_chunks(), OUTPUT, stub, LlmUsage())
    [(system, user)] = [(m[0]["content"], m[1]["content"]) for _, m in stub.calls
                        if m[1]["content"].startswith("OUTPUT SECTION")]
    assert system.startswith(mr.REVERSE_PROMPT)
    assert "[E1] MD, Example School, 2009" in system and "[E2] Example Award, 2015" in system
    assert OUTPUT in user


def test_the_extent_check_sees_both_readings_of_its_own_chunk_and_has_the_last_word():
    both = _claim(["E2"], kind="misplaced") | {"why": "Shifted dates."}
    stub = _Stub({"[E1]": _reply(), "[E2]": _reply(_claim(["E2"]))}, reverse=_reply(both),
                 extent=_reply(_claim(["E2"]) | {"why": "One shift, both rows."}))
    [finding] = mr.lint_model_review(_two_chunks(), OUTPUT, stub, LlmUsage())
    assert finding["message"].endswith("One shift, both rows.")
    [user] = stub.users("EXTENT CHECK")
    assert user.startswith("EXTENT CHECK, SOURCE CHUNK 2 of 2.")
    first, reverse = user.split("FIRST:", 1)[1].split("REVERSE:", 1)
    assert "The output gives 2010" in first and "Shifted dates." in reverse


def test_an_extent_check_reads_the_forward_passs_cache():
    """The same system prompt, or the pass pays for the output document again."""
    stub = _Stub({"[E": _reply(_claim(["E1"]))})
    mr.lint_model_review(_stage2(_entry(1, "MD, Example School, 2009")), OUTPUT, stub, LlmUsage())
    systems = {m[1]["content"].split()[0]: m[0]["content"] for _, m in stub.calls}
    assert systems["EXTENT"] == systems["SOURCE"] != systems["OUTPUT"]


@pytest.mark.parametrize("extent", [RuntimeError("Throttling"), "no json here"])
def test_a_failed_extent_check_keeps_both_readings_once_each(extent):
    """The reverse claim that repeats a forward one (same kind, same element)
    is not a second finding."""
    stub = _Stub({"[E1]": _reply(_claim(["E1"])), "[E2]": _reply()},
                 reverse=_reply(_claim(["E1"]), _claim(["E2"], kind="misplaced")), extent=extent)
    findings = mr.lint_model_review(_two_chunks(), OUTPUT, stub, LlmUsage())
    assert [f["evidence"][-1] for f in findings[:2]] == ["entry 1", "entry 2"]
    assert _not_checked(findings) == [f"{mr.NOT_CHECKED_PREFIX}2 of 2 source chunks without an extent check "
                                      "(their findings stand as first made)"]


@pytest.mark.parametrize("ceiling, asked", [(0.043, 0), (0.045, 1)])
def test_the_extent_pass_is_left_out_when_it_would_pass_the_cost_ceiling(monkeypatch, ceiling, asked):
    """Two forward calls and one reverse cost 0.03; one chunk of the two has a
    claim, so the pass is projected at one call, 0.014, not at two."""
    monkeypatch.setattr(mr, "REVIEW_COST_CEILING", ceiling)
    stub = _Stub({"[E1]": _reply(_claim(["E1"])), "[E2]": _reply()})
    findings = mr.lint_model_review(_two_chunks(), OUTPUT, stub, LlmUsage())
    assert len(stub.users("EXTENT CHECK")) == asked
    assert findings[0]["evidence"][-1] == "entry 1"
    assert [f["evidence"] for f in findings[1:]] == ([] if asked else [["over the cost ceiling"]])


def test_a_failed_reverse_pass_leaves_the_forward_findings():
    stub = _Stub({"[E1]": _reply(_claim(["E1"])), "[E2]": _reply()}, reverse=RuntimeError("Throttling"))
    findings = mr.lint_model_review(_two_chunks(), OUTPUT, stub, LlmUsage())
    assert findings[0]["evidence"][-1] == "entry 1"
    [message] = _not_checked(findings)
    assert message.startswith(f"{mr.NOT_CHECKED_PREFIX}1 of 1 output sections not read back against the CV")


def test_an_output_entry_with_no_source_record_is_a_finding_on_the_output():
    stub = _Stub({"[E": _reply()}, reverse=_reply(
        _claim([], output="Chair | Example Board", source="ABSENT") | {"why": "No such role in the CV."}))
    [finding] = mr.lint_model_review(_two_chunks(), OUTPUT, stub, LlmUsage())
    assert finding["evidence"] == ["Chair | Example Board"]
    assert finding["message"] == f"{mr.KIND_LABELS['wrong_value']}: No such role in the CV."
    assert not stub.users("EXTENT CHECK")


@pytest.mark.parametrize("claim", [
    _claim([], kind="record_lost", source="ABSENT"),      # one section cannot show a loss
    _claim(["E1"], kind="record_lost"),
    _claim([], source="MD, Example School, 2009"),        # a source record it did not name
    _claim([], output="ABSENT", source="ABSENT"),         # nowhere to put it
    _claim([], kind="looks_odd", source="ABSENT"),
])
def test_a_reverse_claim_the_lint_cannot_use_is_dropped(claim):
    stub = _Stub({"[E": _reply()}, reverse=_reply(claim))
    assert mr.lint_model_review(_two_chunks(), OUTPUT, stub, LlmUsage()) == []


def test_output_sections_cut_at_a_top_heading_and_lose_no_line(monkeypatch):
    monkeypatch.setattr(mr, "SECTION_MAX_CHARS", 60)
    text = "\n".join(["[O1] EDUCATION", "[O2.1] | MD | Example School | 2009 |",
                      "[O3] HONORS, AWARDS", "[O4.1] | Example Award | 2015 |",
                      "[O4.2] | Example Prize | 2016 |", "[O5] COVID-19 response award, 2020"])
    first, second, third = mr.output_sections(text)
    assert first.splitlines()[-1] == "[O2.1] | MD | Example School | 2009 |"
    assert second.startswith("[O3] HONORS, AWARDS")
    assert third.startswith("(continues under: HONORS, AWARDS)\n")  # cut inside the section
    kept = [line for s in (first, second, third) for line in s.splitlines() if line.startswith("[O")]
    assert kept == text.splitlines()


def test_a_nested_tables_row_index_is_read_and_can_be_claimed():
    """Stage 2 numbers a nested table's row "421.0.1", which is no number: the
    lint raised on it, and the CV went without its whole review."""
    stage2 = _stage2(_entry("421.0.1", "MD, Example School, 2009"))
    [chunk] = mr.review_chunks(stage2)
    assert chunk.lines == ["[E421.0.1] MD, Example School, 2009"] and chunk.idxs == {421}
    assert mr.claim_finding(_claim(["E421.0.1"]), chunk)["evidence"][-1] == "entry 421.0.1"


def test_the_prompt_fingerprint_covers_all_three_templates():
    import hashlib
    templates = "\0".join((mr.REVIEW_PROMPT, mr.REVERSE_PROMPT, mr.EXTENT_PROMPT))
    assert hashlib.sha256(templates.encode("utf-8")).hexdigest() == mr.REVIEW_PROMPT_SHA256
