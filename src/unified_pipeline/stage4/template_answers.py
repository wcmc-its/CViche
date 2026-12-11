"""A blank stage-4 field filled with the answer its wrapped template label holds (#2068).

A CV filled in on the WCM template and saved as a PDF keeps the label
column's line breaks. A long label then reaches stage 4 as two lines with the
answer on the first:

    Award Source: (funding agency, federal, <answer>
    foundation, industry; type of grant)*

The stage-4 LLM read that pair as a field nobody filled in and stored a null
funder (VXTRLC 135: "the template line was unfilled (only showed placeholder
text)"), so the grant rendered with a blank Award Source. The label's own
words say where it ends (`core.template_boilerplate.wrapped_template_label`),
so the answer is read with no model: `fill_wrapped_label_answers` puts it in
the field the label asks for, when stage 4 left that field blank.

Only the labels `WRAPPED_LABEL_FIELDS` names, under the codes it names them
for. A stored value is never replaced: the pass fills a blank and nothing
else, and not with an answer the model filed under another field of the
grant's table (`_filed_under_another_field`). A table row whose label cell
breaks the same way ("Award Source: | <grant number>" over "(funding agency,
type of grant)") reads as a wrapped label too, and there the model had
stored the answer as the grant number, which the Award Source cell prints
already (PBHFSI 206).

Pure and offline: no LLM, no I/O. Imports nothing from the other stage-4
modules (the multi-record key comes in as an argument), and never mutates
its input.
"""

from typing import Any

from unified_pipeline.core.template_boilerplate import (
    WrappedLabel,
    holds_words,
    is_unanswered_prompt,
    wrapped_template_labels,
)

#: Per code, the opening words of a template label and the field its answer
#: belongs in. The research-support table's Award Source row is the one label
#: of that table long enough to wrap whose answer is a single field.
_AWARD_SOURCE_ANSWER = (('award source', 'agency'),)
WRAPPED_LABEL_FIELDS: dict[str, tuple[tuple[str, str], ...]] = {
    'M2A': _AWARD_SOURCE_ANSWER,
    'M2B': _AWARD_SOURCE_ANSWER,
    'M2C': _AWARD_SOURCE_ANSWER,
}

_FILLED_REASON = "Filled from the answer beside a template label the source wrapped over two lines"


#: Stage 2's cell separator in a table row's text: an answer holding one is
#: more than one cell, and which cell answers the label cannot be told.
_CELL_SEPARATOR = '|'


def _lone_answer(labels: list[WrappedLabel], opening: str) -> str | None:
    """The answer of the one wrapped label that opens with `opening`; None
    when no label or more than one does (an entry holding two grants has two
    funders, and which is this record's cannot be told), or when the answer
    is blank, spans cells or says only that there is none ("N/A")."""
    answers = [label.answer for label in labels if label.label.startswith(opening)]
    if len(answers) != 1 or not answers[0] or is_unanswered_prompt(answers[0]):
        return None
    return None if _CELL_SEPARATOR in answers[0] else answers[0]


#: The fields a grant's table prints an identifier from beside the funder
#: (stage 6's Award Source cell carries the grant number), and its title's.
_IDENTIFIER_FIELDS = ('grant_number', 'nct_number')
_TITLE_FIELD = 'title'


def _filed_under_another_field(answer: str, fields: dict[str, Any]) -> bool:
    """Whether the model filed `answer` under another field the grant's table
    prints, so that it is no funder to fill in: it is the record's grant
    number or part of it (PBHFSI 206), or it holds the number or the whole
    title beside other words, and which of its words name the funder cannot
    be told.

    Whole words in order (`holds_words`), and these fields only. Compared as
    characters over every stored value, a role of "PI" was "held" by any
    funder spelled with those letters and a start year by any funder string
    with that year in it, and the fill was refused (the VXTRLC round-2
    regression). A funder the title also names ("NIH" in "NIH study of ...")
    is still the funder.
    """
    numbers = [str(fields.get(name) or '') for name in _IDENTIFIER_FIELDS]
    return (any(holds_words(answer, number) or holds_words(number, answer) for number in numbers)
            or holds_words(answer, str(fields.get(_TITLE_FIELD) or '')))


def _blank_field_answers(entry: dict[str, Any]) -> dict[str, str]:
    """{field: answer} for each field of `entry` that is blank and whose
    wrapped label in the entry's text holds an answer."""
    fields = entry['extracted_fields']
    wanted = WRAPPED_LABEL_FIELDS.get(str(entry.get('taxonomy_code') or ''), ())
    blank = [(opening, field) for opening, field in wanted
             if not str(fields.get(field) or '').strip()]
    if not blank:
        return {}
    labels = wrapped_template_labels(str(entry.get('text') or ''))
    answers = {field: _lone_answer(labels, opening) for opening, field in blank}
    return {field: answer for field, answer in answers.items()
            if answer is not None and not _filed_under_another_field(answer, fields)}


def _with_answers(entry: dict[str, Any], answers: dict[str, str]) -> dict[str, Any]:
    """A copy of `entry` with `answers` in its fields, each reported in
    `reformatted_fields` as stage 4's other repairs report theirs."""
    fields = entry['extracted_fields']
    filled = dict(entry)
    filled['extracted_fields'] = {**fields, **answers}
    filled['reformatted_fields'] = {
        **(entry.get('reformatted_fields') or {}),
        **{name: {'original': fields.get(name), 'reformatted': answer, 'reason': _FILLED_REASON}
           for name, answer in answers.items()}}
    return filled


def fill_wrapped_label_answers(entries: list[dict[str, Any]],
                               records_key: str) -> list[dict[str, Any]]:
    """`entries` with each blank field `WRAPPED_LABEL_FIELDS` names filled by
    the answer its wrapped template label holds (see the module docstring).
    An entry that keeps several records under `records_key` is left alone:
    its text answers for more than one record. Changed entries are copies."""
    out: list[dict[str, Any]] = []
    for entry in entries:
        fields = entry.get('extracted_fields')
        answers = ({} if not isinstance(fields, dict) or fields.get(records_key)
                   else _blank_field_answers(entry))
        out.append(_with_answers(entry, answers) if answers else entry)
    return out
