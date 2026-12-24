"""What the automatic repair takes as stated by the source CV (`repair/facts.py`)."""
import pytest

from unified_pipeline.repair.facts import Source

SOURCE = Source("| Member<br>Chair | June 2019-<br>2020 |\nExample Award, 05/21\nNothing else\n"
                "Eligible in Example ScienceBoard Eligible 2026\nJ McExample, PubMed")


@pytest.mark.parametrize("value", ["06/2019", "May 2021", "Example Award", "present", "",
                                   "Eligible in Example Science", "McExample", "MCEXAMPLE", "Pubmed"])
def test_a_value_the_source_states_in_another_form_is_stated(value):
    assert SOURCE.states(value)


@pytest.mark.parametrize("value", ["07/2019", "Invented Prize", "Board Certified", "Example Award\nInvented"])
def test_a_value_the_source_does_not_state_is_not(value):
    assert not SOURCE.states(value)


TABLES = Source("| Talk one alpha | Boston | 2019 |\n| Talk two beta | Chicago | 2020 |\n| Talk three gamma |  | 2021 |"
                "\n\n| Prize red<br><br>Prize blue | Rome<br><br>Oslo |\n\n| Title | Trial of X |\n| Agency | NIH |")


@pytest.mark.parametrize("title, value", [("Talk one alpha", "Chicago"), ("Prize red", "Oslo")])
def test_a_value_of_a_sibling_record_is_mispaired(title, value):
    assert TABLES.mispaired(title, value)


@pytest.mark.parametrize("title, value", [
    ("Talk one alpha", "Boston"), ("Prize blue", "Oslo"), ("Trial of X", "NIH"),
    ("Talk three gamma", "Chicago"),  # its own cell is empty: no evidence against
    ("Unknown thing", "Oslo"),
])
def test_a_value_the_source_gives_no_other_record_is_not(title, value):
    assert not TABLES.mispaired(title, value)


def test_of_two_records_with_one_title_either_value_is_right():
    source = Source("| Talk one alpha<br><br>Talk one alpha<br><br>Talk two beta | Rome<br><br>Oslo<br><br>Bern |")
    assert not source.mispaired("Talk one alpha", "Oslo") and not source.mispaired("Talk one alpha", "Rome")
    assert source.mispaired("Talk one alpha", "Bern")


def test_a_tab_reads_as_a_gap_and_as_the_entries_drop_it():
    source = Source("Example Hospital, Springfield, IL\tJul. 2023")
    assert source.states("Springfield, IL") and source.states("07/2023") and source.states("Springfield, ILJul. 2023")
