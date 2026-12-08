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
    "contributed equally",
    "Substantial contributions to conception and design.",
    "Contributing author",
    "Role: Senior Author",
    "Contribution - designed the study.",
    "Author contributions: designed the study.",
    "My role was the imaging analysis.",
    "Author's role in this study was the imaging analysis.",
    "Joint Senior Author (with editorial)",
    "Co-first author with the fellow I mentored",
    "Corresponding author",
])
def test_a_note_opening_with_a_role_label_is_split_off(note):
    assert split_citation_note(f"{CITATION}\t{note}").note == note


@pytest.mark.parametrize("separator", ["\t\u2022 ", " \u2022 ", "\t\uf0a7 ", "\t*", " *"])
@pytest.mark.parametrize("note", [
    "Acquisition of data, analysis and interpretation of data.",
    "Analysis of data and manuscript writing.",
    "Designed the study and wrote the manuscript.",
    "Participated in data collection",
    "Conception and design of the study.",
])
def test_a_contributions_wording_after_a_bullet_or_an_asterisk_is_a_note(separator, note):
    # KYRYIJ's form: "\t\u2022 Acquisition of data, analysis and ..."
    assert split_citation_note(CITATION + separator + note) == CitationNote(note, CITATION)


@pytest.mark.parametrize("tail", [
    "\tAcquisition of data, analysis and interpretation of data.",
    "\nDesigned the study and wrote the manuscript.",
    "\tWrote manuscript",  # SJWASY's form, turned away with the rest
    " (Designed the study and wrote the manuscript.)",
    "\t\u2022 (Collected in the best papers of the year)",
    "\t\u2022 Meta-analysis of sepsis outcomes",  # the wording opens the block, not inside it
])
def test_a_contributions_wording_behind_no_bullet_or_asterisk_is_no_note(tail):
    # A tab, a line break or a bracket also leads a title or the next citation.
    assert split_citation_note(CITATION + tail).note == ''


@pytest.mark.parametrize("tail", [
    "Role of the clinician in sepsis care",
    "Contributions of genetic variants to sepsis risk",
    "Significant contribution of rare variants to sepsis",
    "Factors that contributed to sepsis mortality",  # the label opens the block, not inside it
    "*Co-first authors",  # a legend for the byline's asterisks
    "Based on my thesis work.",  # "my" alone is no clause of the owner's
    "I Was Wrong: Lessons from a Failed Trial",  # a title's "I", in title case
])
def test_a_title_opening_like_a_role_is_no_note(tail):
    assert split_citation_note(f"{CITATION}\t{tail}").note == ''


def test_an_i_clause_after_and_is_the_first_person():
    note = "This is a collaborative study and I contributed to its critical revision."
    assert split_citation_note(f"{CITATION}\t{note}").note == note


def test_an_asterisk_on_a_name_is_that_authors_footnote_mark():
    # "Roe K*" marks Roe K: what follows is Roe K's part, not the owner's.
    assert split_citation_note(f"{CITATION} Roe K*Contributed reagents.").note == ''


def test_a_lower_case_note_after_a_full_stop_and_a_space_is_a_note():
    assert split_citation_note(f"{CITATION} \t*corresponding author").note == "corresponding author"


@pytest.mark.parametrize("end", ["?", "!"])
def test_a_lower_case_note_after_a_question_or_exclamation_mark_is_a_note(end):
    text = f"Doe J. Is it time{end} Example J. 2031;4:10-19. Was it worth it{end}\t*corresponding author"
    assert split_citation_note(text).note == "corresponding author"


#: The verifier's leak probes on head 1808cce8 (PR #2256 review round 2):
#: titles, editors, commentary and the next citation, each set off after a
#: citation that states a year. Every one stays in the line.
_ROUND_2_PROBES = [
    "Smith J. Chapter on sepsis. In Handbook of Critical Care, 2nd edition. New York: Springer, 2019. "
    "(Edited by A. Jones and B. Roe)",
    "Smith J. Jones K. Title. Nature 2019.\nDesign and rationale of the SPRINT trial. Am Heart J 2014.",
    "Smith J. Jones K. Title. Nature 2019.\t\u2022 Design and rationale of the SPRINT trial. Am Heart J 2014.",
    "Roe, John. 2018.\nSupervised learning approaches to sepsis prediction. PhD dissertation, Cornell University.",
    "Smith J. 2019. Title of thesis. MD thesis.\tAnalysis of outcomes in older adults with sepsis",
    "Smith J. Title. Circulation. 2019.\nConducted energy weapons and sudden death: a review",
    "Smith J. Title. 2019 Annual Meeting.\nDesign of a novel stent for my lab",
    "Smith AB. Title. Lancet. 2019;3:1-4.\nJones K, Smith AB. Why my patients matter.",
    "Smith J, Doe K. Title. Nature. 2019;5:1-3. (Reviewed by Faculty of 1000)",
    "Smith J, Doe K. Title. Nature. 2019;5:1-3. (Collected in Best of 2019)",
    "Smith AB. Sepsis outcomes. Poster, ATS International Conference, San Diego, CA, May 2019.\n"
    "Led to a multicenter trial",
    "Smith J. Title. Circulation. 2019.\nServed as basis for 2020 guideline",
    "Smith, John. 2019.\nMy Life in Medicine. New York: Penguin.",
    "Smith, J., & Roe, K. (2019). The role of the clinician in my practice. Journal, 4(2), 10-19.",
]


@pytest.mark.parametrize("text", _ROUND_2_PROBES)
def test_a_round_2_leak_probe_is_no_note(text):
    assert split_citation_note(text) == CitationNote('', text)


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
def test_a_title_after_an_apa_bylines_year_is_no_note(byline):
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
    "I drafted the follow-up in Example J, 3(2), 10-19 later.",  # APA vol(issue), pages
    "I drafted it for Example J. 2030 Jan.",  # a journal and year end it
    "I drafted the follow-up in Am Heart J 2030.",  # a journal and year, no full stop between
    "I drafted it for Example J. 2030.",
    "I drafted it for Example J, 2030.",
    "I drafted the follow-up in Example J 3:10-19 later.",
    "I reviewed it; see https://example.io/item for the dataset.",
    "I reviewed it; see https//example.io/item for the dataset.",  # a link missing its colon
    "I reviewed it; see example.com/item for the dataset.",
    "I reviewed it; see www.example.io for the dataset.",
    "Contributed to the analysis (doi pending).",
    "Contributed to the analysis (DOI pending).",
    "Contributed to the analysis, 10.1000/xyz123.",
    "Contributed to the analysis, PMID 1234567.",
    "Contributed to the analysis, PMCID pending.",
    "Contributed to the analysis, PMC1234567.",
    "I drafted it, ISBN 978-0-00-000000-0.",
    "I drafted it for Roe (Ed.) later.",
    "I drafted pp 10-19 of it.",
    "I drafted it. In: Roe K, editor.",
    "I drafted it with Roe et al. later.",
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
