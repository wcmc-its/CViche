"""stage6/normalization/citation_note.py: the note a CV writes after a
citation (owner ruling 2026-12-07). Synthetic lines only."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from unified_pipeline.stage6.normalization.citation_note import (  # noqa: E402
    CitationNote,
    split_citation_note,
)

CITATION = "12. Doe J, Roe K, Poe L. An example trial of a new assay. Example J. 2031;4(2):10-19."


@pytest.mark.parametrize("separator", ["\t• ", "\t ", "\n", "\t", " ● "])
def test_a_first_person_note_after_a_separator_is_split_off(separator):
    note = "As the study pathologist, I reviewed every slide and drafted the methods."
    assert split_citation_note(CITATION + separator + note) == CitationNote(note, CITATION)


@pytest.mark.parametrize("note", [
    "Contributed to the study design and the statistical analysis",
    "Acquisition of data, analysis and interpretation of data.",
    "Designed the study and wrote the manuscript.",
    "Role: Senior Author",
    "Joint Senior Author (with editorial)",
    "My role was the imaging analysis.",
    "Based on my thesis work.",
])
def test_a_note_opening_with_a_contributions_wording_is_split_off(note):
    assert split_citation_note(f"{CITATION}\t{note}").note == note


def test_a_closing_parenthetical_note_prints_without_its_brackets():
    text = f"{CITATION} (I mentored the first author; contributed to drafting.)"
    assert split_citation_note(text) == CitationNote("I mentored the first author; contributed to drafting.",
                                                     CITATION)


def test_a_lower_case_note_after_a_full_stop_is_a_note():
    assert split_citation_note(f"{CITATION}\tcontributed to the analysis.").note == "contributed to the analysis."


def test_a_parenthetical_mid_line_is_no_note():
    text = f"{CITATION} (I am co-PI of the grant) and the follow-up trial."
    assert split_citation_note(text).note == ''


@pytest.mark.parametrize("byline", ["Doe, J., & Roe, K. (2019).", "Doe, J. (2019, March).", "Doe J (2019)"])
def test_a_block_after_an_apa_bylines_year_is_its_title(byline):
    text = f"{byline}\nReflections on my career in surgery. New York: Example Press."
    assert split_citation_note(text).note == ''


@pytest.mark.parametrize("citation", [
    "Doe J. An example trial. Example J 4:10-19 (2031).",  # a bracketed year closing the citation
    "Doe, J. (2031). An example trial. Example J, 4, 10-19.",  # an APA citation, its title and journal
])
def test_a_note_after_a_whole_citation_with_a_bracketed_year_is_a_note(citation):
    assert split_citation_note(f"{citation}\tI designed the study.").note == "I designed the study."


def test_a_year_opening_a_later_sentence_of_a_note_is_no_journal_year():
    note = "I was the site PI. 2029 to 2031 I led enrollment at our site."
    assert split_citation_note(f"{CITATION}\t{note}").note == note


def test_a_lower_case_parenthetical_after_no_full_stop_is_a_note():
    text = "Doe J, Roe K. An example review. Example J. 2031,4:10-19. Review (co-first author)."
    assert split_citation_note(text).note == "co-first author"


def test_an_asterisk_led_note_runs_across_its_line_breaks():
    text = f"{CITATION} PMID: 1234567. *I participated in the design,\tdrafting and revision."
    assert split_citation_note(text).note == "I participated in the design, drafting and revision."


@pytest.mark.parametrize("tail", [
    "Roe K, Doe J, Poe L. A second example trial. Example J. 2030;3:1-9.",  # the next citation (#446)
    # one citation shape each
    "I drafted the follow-up in Example J 2030;3 later.",
    "I drafted the follow-up in Example J 2030:3 later.",
    "I drafted the follow-up in Example J 3(2):e5 later.",
    "Reflections on my career in surgery. Example J, 3(2), 10-19.",  # APA vol(issue), pages
    "Why my patients matter. Example J. 2030 Jan.",  # a journal and year end it
    "I drafted it for Example J. 2030.",
    "I drafted it for Example J, 2030.",
    "I drafted the follow-up in Example J 3:10-19 later.",
    "I reviewed it; see https://example.io/item for the dataset.",
    "I reviewed it; see https//example.io/item for the dataset.",  # a link missing its colon
    "I reviewed it; see example.com/item for the dataset.",
    "I reviewed it; see www.example.io for the dataset.",
    "Contributed to the analysis (doi pending).",
    "Contributed to the analysis, 10.1000/xyz123.",
    "Contributed to the analysis, PMID 1234567.",
    "Contributed to the analysis, PMCID pending.",
    "Contributed to the analysis, PMC1234567.",
    "I drafted it, ISBN 978-0-00-000000-0.",
    "I drafted it for Roe (Ed.) later.",
    "I drafted pp 10-19 of it.",
    "I drafted it. In: Roe K, editor.",
    "I drafted it with Roe et al. later.",
    "Contributed to the analysis with Roe K, Poe L, Moe M and others.",
    "Contributed to the analysis with Roe K, Poe L, and others.",  # a two-author byline
    "Analysis of Sex Differences in a Novel Example Cohort for Parkinson Disease. Example J.",
    # no owner's part
    "Contributed presentation",
    "Developed countries and the burden of an example disease.",
    "Directed evolution of an example enzyme.",
    "revised",
    "Results were later extended to a second cohort.",
])
def test_a_tail_with_a_citations_shape_or_no_owners_part_is_no_note(tail):
    assert split_citation_note(f"{CITATION}\t{tail}") == CitationNote('', f"{CITATION}\t{tail}")


def test_a_roman_numeral_is_not_the_first_person():
    tail = "Results of the Phase I trial in a Type I cohort were later extended."
    assert split_citation_note(f"{CITATION}\t{tail}").note == ''


def test_a_block_before_any_year_is_the_lines_head_not_a_note():
    text = "Doe J. I reviewed this example.\tAn example trial. Example J. 2031."
    assert split_citation_note(text).note == ''


def test_a_lower_case_block_after_no_full_stop_is_the_rest_of_a_sentence():
    text = f"{CITATION}\tThis is a study I designed and, when I left in 2030, I\thanded it to a colleague."
    assert split_citation_note(text).note == ("This is a study I designed and, when I left in 2030, I "
                                              "handed it to a colleague.")
    head = "Doe J. An example trial without a year.\tThis began in 2030, when I\thanded it on to a colleague."
    assert split_citation_note(head).note == ''
