"""The doctor's model-review findings as the repair prompt reads them (`repair/findings.py`)."""
from unified_pipeline.doctor.lints.model_review import (
    ABSENT,
    KIND_LABELS,
    MODEL_REVIEW_LINT,
)
from unified_pipeline.repair.findings import by_section, element_texts, read_finding

SOURCE = "## HONORS\nExample Award, 2019\n## TALKS\nTalk one alpha, Rome 2020"
TEXTS = {"1": "Example Award, 2019", "2": "Talk one alpha, Rome 2020"}


def _reported(kind, evidence, lint=MODEL_REVIEW_LINT):
    return {"lint": lint, "message": f"{KIND_LABELS[kind]}: because", "evidence": evidence}


def test_a_lost_record_is_absent_from_the_output():
    found = read_finding(_reported("record_lost", ["Example Award, 2019", "entry 1"]), 4, TEXTS, SOURCE, "")
    assert (found.kind, found.source_quote, found.output_quote) == ("record_lost", "Example Award, 2019", ABSENT)
    assert (found.entries, found.why, found.report_index) == (("1",), "because", 4)


def test_an_output_row_with_no_source_record_is_absent_from_the_source():
    kind = next(kind for kind in KIND_LABELS if kind != "record_lost")
    assert read_finding(_reported(kind, ["Invented row"]), 0, TEXTS, SOURCE, "Invented row").source_quote == ABSENT


def test_another_lints_finding_is_not_one():
    assert read_finding(_reported("record_lost", ["x"], lint="pipe_leaks"), 0, TEXTS, SOURCE, "") is None
    assert read_finding({"lint": MODEL_REVIEW_LINT, "message": "3 sections not checked"}, 0, TEXTS, SOURCE, "") is None


def test_findings_are_numbered_in_the_order_of_the_cv():
    report = [_reported("record_lost", ["Talk one alpha, Rome 2020", "entry 2"]), {"lint": "x", "message": "y"},
              _reported("record_lost", ["Example Award, 2019", "entry 1"])]
    long = SOURCE.replace("## TALKS", "filler\n" * 5000 + "## TALKS")
    groups = by_section(report, TEXTS, long, "")
    assert [(f.id, f.entries, f.report_index) for group in groups for f in group.findings] == [
        ("F1", ("1",), 2), ("F2", ("2",), 0)]
    assert "Example Award" in groups[0].section and "Talk one" in groups[1].section


def test_the_first_artifact_names_an_elements_text():
    assert element_texts({"entries": [{"element_idx_start": 1.0, "text": "a"}]},
                         {"entries": [{"element_idx_start": 1, "text": "b"}, {"element_idx_start": "2.3"}]}
                         ) == {"1": "a", "2.3": ""}
