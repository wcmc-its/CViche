"""Regression tests for the code-'A' gap: unconsumed Personal Data entries were
silently deleted, and one class of them was silently rendered.

`mapped_codes` lists 'A' with the comment "unused A entries go to appendix".
They did not: the exclusion covered the whole code, on the stated assumption
that "A entries are all used in Personal Data section". `_fill_personal_data`
reads only phone/address/email, so an entry carrying "Citizenship: US" or
"Fax: ..." is consumed by nothing and was then excluded from the appendix too.
146 such orphans exist across 80 of the 100 corpus CVs.

The opposite failure also exists and is worse: web07's Office address row
renders "Cincinnati, Ohio" today, lifted straight out of
"PLACE OF BIRTH: Cincinnati, Ohio" by the address catch-all.

The two paths need DIFFERENT granularities, which is the whole point of these
tests:

- consumption path -> deny by value PROVENANCE. Dropping the whole entry breaks
  three corpus CVs whose contact block also carries a birth date, costing them
  real office addresses, an office phone and a work email.
- appendix path -> deny the whole ENTRY. It renders nothing, so discarding it
  is free, and fragment-level filtering would keep the birth date and drop only
  its label.

Text is read by walking w:t nodes, NOT Paragraph.text, which is blind to runs
inside <w:ins> tracked changes and under-reports by 11-19% (#461).

    python3 -m pytest src/unified_pipeline/tests/test_stage6_personal_data_recovery.py -p no:cacheprovider
"""

import json
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn

_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from unified_pipeline.stage6.normalization.pii import (  # noqa: E402
    _PII_FIELD_KEY_RE,
    CAT_HOME_CONTACT,
    CAT_PLACE_OF_BIRTH,
    PRE_LLM_PLACEHOLDER,
    SCOPE_ALL_CODES,
)
from unified_pipeline.stage6.pii_pass import (  # noqa: E402
    WITHHELD_COMMENT_AUTHOR,
    WITHHELD_COMMENT_HEADER,
    run_pii_pass,
)
from unified_pipeline.stage_6_word_template import (  # noqa: E402
    PII_REDACTED_NOTICE,
    RENDER_ROUTED_CODES,
    TAXONOMY_TO_SECTION,
    WCMTemplateGenerator,
    _pii_fragments,
)

W_T = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"


def _all_text(docx_path) -> str:
    doc = Document(str(docx_path))
    return "\n".join(n.text or "" for n in doc.element.body.iter(W_T))


def _list_item_texts(docx_path) -> set[str]:
    """Every paragraph's text (raw w:t join, matching `_paragraph_texts`)
    for paragraphs that carry `w:numPr` -- i.e. render as a real Word list
    item rather than a literal bullet glyph. `_add_remaining_to_appendix`
    switched from `f"• {text}"` to `_apply_list_bullet` (#864), so an
    appendix residual's paragraph text no longer starts with the glyph; the
    list membership is asserted through the numbering property instead."""
    doc = Document(str(docx_path))
    out = set()
    for para in doc.paragraphs:
        pPr = para._p.pPr
        numPr = pPr.find(qn("w:numPr")) if pPr is not None else None
        if numPr is not None:
            out.add("".join(n.text or "" for n in para._p.iter(W_T)))
    return out


def _render(tmp_path, entries, cv_owner=None, **generator_kwargs) -> str:
    gen = WCMTemplateGenerator(verbose=False, **generator_kwargs)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    payload = {"document_uid": "TESTPD", "entries": entries}
    if cv_owner:
        payload["cv_owner"] = cv_owner
    ip.write_text(json.dumps(payload))
    gen.generate(str(ip), str(op), research_summary_path=None)
    return _all_text(op)


def _entry(text, code, fields=None, idx=0):
    return {"text": text, "taxonomy_code": code,
            "extracted_fields": fields or {}, "element_idx_start": idx}


def _comments(docx_path) -> list[tuple[str, str]]:
    """(author, text) of every comment in the docx's comments part, text
    lines joined with newlines; [] when the part does not exist."""
    with zipfile.ZipFile(docx_path) as z:
        if "word/comments.xml" not in z.namelist():
            return []
        root = ET.fromstring(z.read("word/comments.xml"))
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    out = []
    for c in root.iter(f"{W}comment"):
        lines = ["".join(t.text or "" for t in p.iter(f"{W}t")) for p in c.iter(f"{W}p")]
        out.append((c.get(f"{W}author"), "\n".join(lines)))
    return out


def _paragraph_texts(docx_path) -> list[str]:
    """Every paragraph's text, read from raw w:t nodes like `_all_text` --
    one string per PARAGRAPH, which `_all_text` cannot give (it joins node
    by node), and which an assertion about what a line renders AS rather
    than what it CONTAINS needs."""
    doc = Document(str(docx_path))
    return ["".join(n.text or "" for n in para._p.iter(W_T))
            for para in doc.paragraphs]


def _a(text, fields=None, idx=0):
    return {"text": text, "taxonomy_code": "A",
            "extracted_fields": fields or {}, "element_idx_start": idx}


# --------------------------------------------------------------------------
# consumption path
# --------------------------------------------------------------------------

def test_birthplace_is_not_rendered_as_an_address(tmp_path):
    """web07's shape: stage 4 extracted the birthplace into `address`, and the
    address catch-all put it in the Office address row."""
    text = _render(tmp_path, [
        _a("PLACE OF BIRTH: Cincinnati, Ohio", {"address": "Cincinnati, Ohio"}),
    ])
    assert "Cincinnati, Ohio" not in text, "birthplace rendered as an address"


def test_real_contact_data_survives_an_entry_that_also_carries_pii(tmp_path):
    """web086's shape, and the reason this denies by value rather than by entry.

    Dropping the whole entry -- the obvious implementation -- costs this CV its
    office address and office phone. This test fails if someone makes that
    change.
    """
    text = _render(tmp_path, [
        _a("Born: December 13, 1965\nOffice: 8200 East Belleview Ave, Greenwood Village, CO\n"
           "Phone: (303) 694-3333",
           {"address": "8200 East Belleview Ave, Greenwood Village, CO",
            "phone": "(303) 694-3333"}),
    ])
    assert "8200 East Belleview Ave" in text, "real office address was dropped with the PII"
    assert "(303) 694-3333" in text, "real office phone was dropped with the PII"
    assert "December 13, 1965" not in text, "birth date reached the document"


def test_email_regex_fallback_does_not_harvest_from_a_pii_fragment(tmp_path):
    text = _render(tmp_path, [
        _a("Spouse's name: Pat Doe (pat.doe@example.com)"),
    ])
    assert "pat.doe@example.com" not in text


def test_personal_data_path_keeps_phone_and_email_beside_a_birth_date(tmp_path: Path) -> None:
    """#735 review item 3: the same entry carries a birth date AND a real
    office phone AND a work email; the consumption path denies by value, so
    both live contact values survive while only the birth date is denied.
    Extends `test_real_contact_data_survives_an_entry_that_also_carries_pii`
    (address + phone) with the one field it does not cover, email.

    The email is deliberately absent from the raw text (unlike address and
    phone, which the entry's raw text also carries): `_fill_personal_data`
    has a second, regex-based email fallback that scans raw text
    independently of `extracted_fields['email']`, and it would mask a
    regression in the field-based classification this test targets if the
    email string were also sitting in the text for it to find."""
    text = _render(tmp_path, [
        _a("Born: April 1, 1958\n"
           "Office: 1300 York Avenue\n"
           "Phone: (212) 555-0100",
           {"address": "1300 York Avenue",
            "phone": "(212) 555-0100",
            "email": "jane.roe@med.example.edu"}),
    ])
    assert "(212) 555-0100" in text, "real office phone was dropped with the PII"
    assert "jane.roe@med.example.edu" in text, "real work email was dropped with the PII"
    assert "April 1, 1958" not in text, "birth date reached the document"


# --------------------------------------------------------------------------
# appendix recovery path
# --------------------------------------------------------------------------

def test_unconsumed_entry_reaches_the_appendix(tmp_path):
    """The bug: an A entry supplying no phone/address/email rendered nowhere."""
    text = _render(tmp_path, [
        _a("Citizenship: United States of America"),
        _a("Foreign Languages: Spanish, Portuguese"),
    ])
    assert "United States of America" in text, "citizenship was silently deleted"
    assert "Spanish, Portuguese" in text, "languages were silently deleted"


def test_consumed_entry_is_not_duplicated_into_the_appendix(tmp_path):
    """An entry that DID fill a slot must not also be appended."""
    text = _render(tmp_path, [
        _a("Office: 1300 York Avenue, New York, NY",
           {"address": "1300 York Avenue, New York, NY"}),
    ])
    assert text.count("1300 York Avenue") == 1, "consumed address duplicated"


def test_name_banner_already_on_the_page_is_not_appended_again(tmp_path):
    """The redundancy filter, and the reason recovery runs post-render.

    The commonest orphan by far is the faculty member's own name/title banner:
    76 of the corpus's 146, of which 75 already render -- from `cv_owner`, not
    from the A entry, so the entry itself looks unconsumed. Without this filter
    every one of them is appended a second time.
    """
    owner = "Jane Q. Public, M.D., Ph.D."
    text = _render(tmp_path, [_a(owner)], cv_owner={"full_name_with_credentials": owner})
    assert text.count(owner) == 1, "name banner duplicated into the appendix"


def test_pii_orphan_is_redacted_with_a_visible_notice(tmp_path):
    """Withheld, but not silently: the reader is told something was removed."""
    text = _render(tmp_path, [
        _a("Date of Birth: 12/13/1947"),
        _a("Marital Status: Married, spouse Jane Roe"),
        _a("Citizenship: Canada"),
    ])
    assert "12/13/1947" not in text, "date of birth reached the document"
    assert "Jane Roe" not in text, "spouse name reached the document"
    assert PII_REDACTED_NOTICE in text, "content was withheld with no indication"
    assert "Canada" in text, "non-PII entry withheld along with the PII"


def test_home_phone_only_orphan_is_withheld_not_appended(tmp_path):
    """#821: the template has no home-phone row, so an entry supplying only
    a home phone was ALREADY unconsumed by `_fill_personal_data` (nothing
    excludes `home_phone` from the appendix-orphan check the way a
    classified value does) -- before the #821 policy row, that raw entry
    text reached the Appendix unfiltered as a safety-net "orphan"
    (test_unconsumed_entry_reaches_the_appendix, above, is exactly that
    mechanism). Now it is withheld with notice like everything else."""
    text = _render(tmp_path, [
        _a("Home phone: 555-111-2222", {"phone": "555-111-2222"}),
    ])
    assert "555-111-2222" not in text, "a home phone reached the document"
    assert PII_REDACTED_NOTICE in text


def test_one_redaction_notice_per_document(tmp_path):
    text = _render(tmp_path, [
        _a("Date of Birth: 12/13/1947"),
        _a("Place of Birth: Rochester, NY"),
        _a("Marital Status: Married"),
    ])
    assert text.count(PII_REDACTED_NOTICE) == 1


def test_pii_named_only_by_field_key_is_caught(tmp_path):
    """6 of the corpus PII entries carry no recognisable text label; stage 4
    names the field instead."""
    text = _render(tmp_path, [
        _a("Additional information", {"marital_status_children": "Ann, Bob"}),
    ])
    assert "Ann, Bob" not in text
    assert PII_REDACTED_NOTICE in text


def test_appendix_removal_catches_raw_text_and_field_key_pii_alike(tmp_path: Path) -> None:
    """#735 review item 1, end-to-end through the real appendix removal site
    (`_unconsumed_personal_data_batch`, `stage_6_word_template.py:2390`): an
    A-coded entry whose RAW TEXT carries a PII label, and a sibling entry
    whose text carries no label but whose `extracted_fields` alone carries a
    PII key, are both absent from the generated document with one shared
    withheld notice -- and a third, non-PII sibling in the same appendix
    batch still renders. `test_pii_orphan_is_redacted_with_a_visible_notice`
    and `test_pii_named_only_by_field_key_is_caught` pin the two halves
    separately; this pins them together in one batch, which is what item 1
    actually asks for.

    #821 R2 F3 (issue #834) narrowed the raw-text-cut half of this to a
    per-VALUE deny (see the test right below) -- this test's middle entry
    stays a whole-ENTRY deny on purpose: its PII lives ONLY in
    `extracted_fields`, so `run_pii_pass` never touches `entry['text']` at
    all ("Additional information" is never cut), and there is no residual
    fragment for the #834 fix to have anything to recover."""
    text = _render(tmp_path, [
        _a("Date of Birth: 04/01/1958"),
        _a("Additional information", {"marital_status_spouse": "Pat Roe"}),
        _a("Foreign Languages: French"),
    ])
    assert "04/01/1958" not in text, "raw-text-labelled PII reached the document"
    assert "Additional information" not in text, (
        "field-key-only PII entry reached the document"
    )
    assert "Pat Roe" not in text, "field-key-only PII value reached the document"
    assert PII_REDACTED_NOTICE in text, "content was withheld with no indication"
    assert "French" in text, "a non-PII sibling in the same batch was dropped too"


def test_appendix_residual_survives_a_fused_withheld_and_kept_fragment(tmp_path: Path) -> None:
    """#821 R2 F3 (issue #834): an A-coded orphan whose raw text FUSES a
    withheld fragment with unrelated, non-PII content used to lose the
    WHOLE entry -- `_unconsumed_personal_data_batch` denied by ENTRY
    (`entry['_pii_withheld']`), the same granularity the appendix path
    deliberately uses for an entry that renders nothing on its own, but
    this entry is not "nothing": `run_pii_pass` (`pii_pass.py`'s
    `_cut_spans`) already cut only the withheld SPAN out of `entry['text']`,
    so the kept fragment survives in the entry's own residual text and
    should have reached the Appendix all along (the corpus shape: a fused
    "Home Phone" + "Citizenship" orphan). The residual renders as an
    ordinary Appendix bullet with its dangling separator punctuation
    trimmed (`_strip_dangling_separators`) and its normal classification
    comment attached, same as any other appendix line."""
    text = _render(tmp_path, [
        _a("Home Phone: 555-123-4567; Citizenship: US"),
    ], emit_comments=True)
    assert "Citizenship: US" in text, (
        "the kept fragment was dropped along with its withheld sibling"
    )
    assert "555-123-4567" not in text, "the withheld home phone reached the document"
    assert PII_REDACTED_NOTICE in text
    comments = _comments(tmp_path / "out.docx")
    assert any("Originally classified" in body for _, body in comments), (
        "the recovered residual line lost its usual classification comment"
    )


def test_withheld_comment_names_appendix_when_the_residual_rendered_there(tmp_path: Path) -> None:
    """#848: the withheld-item Word comment names the section the item's
    entry actually rendered in. A fused orphan whose residual reached the
    Appendix is "Appendix" -- not the A code's nominal "Personal Data" --
    while an item that never had a residual (a bare Date of Birth, nothing
    left to render) keeps its nominal label."""
    _render(tmp_path, [
        _a("Home Phone: 555-123-4567; Citizenship: US"),
        _a("Date of Birth: 04/01/1958"),
    ])
    bodies = [b for _, b in _comments(tmp_path / "out.docx") if " \u2022 " in b]
    assert len(bodies) == 1
    lines = [ln for ln in bodies[0].splitlines() if ln.startswith(" \u2022 ")]
    # Per category, not "any": an off-by-one in the entry index would swap
    # the two labels and still satisfy an any()-shaped check.
    phone = [ln for ln in lines if "home address / phone" in ln]
    dob = [ln for ln in lines if "date of birth" in ln]
    assert len(phone) == 1 and len(dob) == 1, lines
    assert phone[0].endswith("Appendix)"), phone
    assert dob[0].endswith("Personal Data)"), (
        "the bare Date of Birth has no residual and must keep its label")


def test_appendix_residual_is_refused_when_the_value_sits_past_a_hard_delimiter(
        tmp_path: Path) -> None:
    """#821 R2 F3 safety check, corpus-observed: a "Label: |
    value" shape -- a pipe, the pipeline's own inline-cell separator,
    sitting directly after the label's colon. `pii.py`'s label span runs
    "to the next hard delimiter", and `|` IS one, so an UNEXTENDED cut
    would remove only "Home telephone:" and leave the phone number
    completely uncut in `entry['text']` -- indistinguishable, at that
    point, from a safe residual (`_clean_inline_tabs` then drops the
    now-empty label cell entirely, leaving a bare, unlabelled phone
    number). `pii_pass.py`'s `_extend_bare_label_span` closes this at the
    pass itself (the phone number is now PART of the cut fragment, so this
    entry has nothing left at all -- see the sibling test right below for
    the case where a value trails the same shape); `_unconsumed_personal_
    data_batch`'s own `_pii_cut_left_a_bare_label` is the second layer,
    for any shape that extension does not catch."""
    text = _render(tmp_path, [
        _a("Home telephone: | 212 555 1234"),
    ])
    assert "212 555 1234" not in text, (
        "a home phone number separated from its label by a hard delimiter "
        "reached the document unlabelled"
    )
    assert "Home telephone" not in text
    assert PII_REDACTED_NOTICE in text


def test_appendix_residual_recovers_a_sibling_field_past_a_wide_gap(
        tmp_path: Path) -> None:
    """#821 R2 F3 (issue #834), the corpus shape that needed
    `_extend_bare_label_span`: a fused "Home Phone" + "Citizenship"
    A-coded orphan column-aligns its fields with a wide run of spaces
    instead of a colon-adjacent value ("Home Phone:        <phone>
    Citizenship: ..."). 3+ spaces is ALSO one of `pii.py`'s hard
    delimiters, so the UNEXTENDED label match stops at the colon, same as
    the pipe shape above -- but here a sibling field follows, not the end
    of the entry, so simply discarding the whole entry (as F3's original,
    unextended fix did) cost the citizenship line. The extension pulls the
    orphaned phone value into the SAME cut, stopping before the next hard
    delimiter, so the residual is exactly the sibling field with nothing
    of the phone left in it."""
    text = _render(tmp_path, [
        _a("Home Phone:        212 555 1234"
           "                                               Citizenship:  US"),
    ], emit_comments=True)
    assert "Citizenship" in text and "US" in text, (
        "the sibling field past the wide gap was dropped along with the phone"
    )
    assert "212 555 1234" not in text, "the withheld home phone reached the document"
    assert "Home Phone" not in text
    assert PII_REDACTED_NOTICE in text


def test_appendix_residual_renders_exactly_the_kept_fragment(tmp_path: Path) -> None:
    """#821 R3 F-E: the residual is asserted by EQUALITY on the rendered
    paragraph, not by substring. The cut stops at the hard delimiter that
    separated the withheld fragment from its neighbour, so the delimiter
    itself is left dangling on the front of the residual (`"; Citizenship:
    US"`); `_strip_dangling_separators` trims it. A substring assertion
    ("Citizenship: US" in text) passes either way and left that trim
    untested on the wire -- this one fails the moment the residual renders
    with its leading separator. The appendix bullet is a real Word list
    item (#864), not a literal glyph, so the equality check is against
    `_list_item_texts`, not a "\u2022 " prefix."""
    _render(tmp_path, [
        _a("Home Phone: 555-123-4567; Citizenship: US"),
    ])
    list_items = _list_item_texts(tmp_path / "out.docx")
    assert "Citizenship: US" in list_items, (
        "the residual did not render as a clean appendix list item: "
        f"{[x for x in _paragraph_texts(tmp_path / 'out.docx') if 'Citizenship' in x]}"
    )


def test_appendix_residual_renders_when_a_bare_label_had_no_value_after_it(
        tmp_path: Path) -> None:
    """#821 R3 F-D: a protected label with NOTHING after it -- a fielded
    template's leftover empty row -- is not a leak. The R2 refusal keyed on
    "the cut fragment ends in a colon", which is equally true of a label
    whose value survived the cut and of one that never had a value at all,
    so this entry lost its citizenship line (a #821 "render" item) to
    protect nothing. `run_pii_pass` now records which of the two happened
    (`_pii_orphaned_value`) and only the first refuses the residual."""
    text = _render(tmp_path, [
        _a("Citizenship: US\nHome Address:"),
    ])
    assert "Citizenship: US" in text, (
        "a bare protected label with no value after it withheld its sibling field"
    )
    assert "Home Address" not in text, "the protected label itself rendered"
    assert PII_REDACTED_NOTICE in text


def test_appendix_residual_is_refused_when_the_value_sits_on_the_next_line(
        tmp_path: Path) -> None:
    """The negative half of the case above, and the reason the refusal
    still exists: the same bare label, but with an unlabelled value on the
    line below it. The pass will not extend a cut across a newline (a
    newline is the source document's own field separator -- extending
    across one swallowed the NEXT field, #821 R3 F-B), so the address is
    still in the residual, unlabelled, indistinguishable from safe content.
    The whole entry is denied instead -- including its other, harmless
    field, which is the price of not leaking the address."""
    text = _render(tmp_path, [
        _a("Citizenship: US\nHome Address:\n12 Example Street"),
    ])
    assert "12 Example Street" not in text, (
        "an unlabelled home address reached the Appendix as a safe residual"
    )
    assert "Citizenship" not in text, (
        "the residual rendered even though the protected value was still in it"
    )
    assert PII_REDACTED_NOTICE in text


def test_personal_data_redacted_counts_every_entry_the_policy_cut(
        tmp_path: Path) -> None:
    """#821 R3 F-H: `stats['personal_data_redacted']` means "A-coded
    orphans the policy removed something from", so it counts the entry
    whose residual rendered as well as the one denied whole -- before the
    #834 residual fix those were the same population and the counter sat on
    the deny branch alone, which silently turned it into "entries dropped".
    `personal_data_recovered` is the count of what actually reached the
    Appendix, so the two still separate the cases: 2 cut, 2 rendered (the
    residual and the clean sibling)."""
    gen = WCMTemplateGenerator(verbose=False)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    ip.write_text(json.dumps({"document_uid": "TESTPD", "entries": [
        _a("Home Phone: 555-123-4567; Citizenship: US"),
        _a("Date of Birth: 04/01/1958", idx=1),
        _a("Foreign Languages: French", idx=2),
    ]}))
    gen.generate(str(ip), str(op), research_summary_path=None)
    assert gen.stats["personal_data_redacted"] == 2
    assert gen.stats["personal_data_recovered"] == 2


def test_pii_in_a_tab_separated_cell_is_still_caught(tmp_path):
    """The scan must read the RAW entry text. _clean_inline_tabs rewrites the
    first '\\t' to ': ' and ' | ' to ' — ', destroying the fragment boundaries
    the scan splits on -- scan the cleaned text instead and the PII cell merges
    into its neighbour, no longer starts a fragment, and renders."""
    text = _render(tmp_path, [
        _a("Office: 1300 York Ave\tDate of Birth: 12/13/1947"),
        _a("Home | Marital Status: Married"),
    ])
    assert "12/13/1947" not in text
    assert "Married" not in text
    assert PII_REDACTED_NOTICE in text


def test_web057_shape_is_withheld_from_a_t_coded_appendix_line(tmp_path):
    """#820's local instance, end to end: a T-coded line with the spouse
    label buried after another label (`Personal Information:: Husband:`)
    -- the unanchored-matching case, through the real Appendix path."""
    text = _render(tmp_path, [
        _entry("Personal Information:: Husband: Pat Example, MD", "T"),
        _entry("Foreign Languages: French", "T"),
    ])
    assert "Pat Example" not in text, "spouse name reached the Appendix"
    assert PII_REDACTED_NOTICE in text
    assert "French" in text


def test_notice_is_keyed_on_something_withheld_not_on_appendix_redaction(tmp_path):
    """M20: the notice used to be keyed on the A-orphan redaction count.
    PII withheld from a RENDERED section (an F1 entry's text) with no
    A-coded orphan at all must still produce the notice."""
    text = _render(tmp_path, [
        _entry("Medical license, Example State; SSN: 123-45-6789", "F1",
               {"license_number": "X1", "state": "Example State"}),
    ])
    assert "123-45-6789" not in text
    assert PII_REDACTED_NOTICE in text


def test_no_notice_when_the_only_label_is_out_of_scope(tmp_path):
    """The round-1 false notice: an ambiguous label on a routed content
    code is not withheld, so nothing is recorded and the document carries
    neither the notice nor a comment (the render gate's CHANGED 0).

    An F1 DEA entry used to ride alongside this as a second "out of scope"
    example; #821 flipped that decision (see
    test_dea_in_licensure_is_withheld_with_notice_and_comment below), so it
    is no longer a valid negative control here and was removed rather than
    updated in place -- the S4 title is this test's whole subject."""
    text = _render(tmp_path, [
        _entry("Children: Research, Practice and Policy. Example Press, 2001.", "S4",
               {"title": "Children: Research, Practice and Policy",
                "authors": "Roe J", "year": "2001", "publisher": "Example Press"}),
    ])
    assert "Children: Research" in text, "a content-code title was withheld"
    assert PII_REDACTED_NOTICE not in text
    assert _comments(tmp_path / "out.docx") == []


def test_dea_in_licensure_is_withheld_with_notice_and_comment(tmp_path):
    """#821: a licensure DEA entry is withheld with notice through the full
    render path -- the slot renders no value, the document-wide notice
    paragraph appears, and the Word comment names "DEA number" under
    "Licensure" (the same vocabulary/mechanism every other withheld
    category uses -- see WITHHELD_COMMENT_HEADER)."""
    text = _render(tmp_path, [
        _entry("DEA registration AB1234567", "F1", {"license_number": "AB1234567"}),
    ])
    assert "AB1234567" not in text
    assert PII_REDACTED_NOTICE in text
    comments = _comments(tmp_path / "out.docx")
    assert len(comments) == 1
    author, comment_text = comments[0]
    assert author == WITHHELD_COMMENT_AUTHOR
    assert comment_text.startswith(WITHHELD_COMMENT_HEADER)
    assert "DEA number" in comment_text
    assert "Licensure" in comment_text


def test_email_field_fallback_does_not_harvest_from_a_pii_fragment_on_any_code(tmp_path):
    """M23: the all-entries email fallback (`personal_data.py`, the
    `_pii_fragments` read at its second site) must consult the pass's
    stored fragments -- a T-coded emergency-contact entry whose
    `extracted_fields['email']` was lifted from the fragment must not
    supply the Work email slot."""
    text = _render(tmp_path, [
        _entry("Emergency Contact: Pat Example, pat.example@example.com", "T",
               {"email": "pat.example@example.com"}),
    ])
    assert "pat.example@example.com" not in text


def test_pass_runs_before_dedup_so_a_dropped_near_duplicate_is_still_scanned(tmp_path):
    """`_recover_unrendered_records` re-scans the PRE-dedup entries, so an
    entry dedup drops can still put a record line on the page. The pass
    therefore runs before the pre-dedup snapshot: the dropped
    near-duplicate's SSN is recorded (notice emitted) rather than skipped.
    With the pass after dedup this document carried no notice."""
    kept = ("2001 - 2002\tExample Award for Distinguished Example Work, Example Society of Examples\n"
            "2003 - 2004\tExample Prize for Outstanding Example Research, Example Foundation of Examples")
    dropped = ("2001 - 2002\tExample Award for Distinguished Example Work, Example Society\n"
               "2003 - 2004\tExample Prize for Outstanding Example Research; SSN: 123-45-6789")
    text = _render(tmp_path, [_entry(kept, "H"), _entry(dropped, "H", idx=1)])
    assert "123-45-6789" not in text
    assert PII_REDACTED_NOTICE in text
    assert "Example Award for Distinguished Example Work" in text


# --------------------------------------------------------------------------
# the Word comment on the notice (A-820 addendum)
# --------------------------------------------------------------------------

def test_withheld_notice_carries_one_word_comment_listing_categories(tmp_path):
    """Round trip: save, reopen the package, read the comment part back.
    Exactly one comment, on the notice, author "CViche", listing both
    categories with counts and sections and NOT the values -- and present
    with `emit_comments=False` (it is not a classification comment, #153)."""
    text = _render(tmp_path, [
        _entry("Date of Birth: 01/02/1970", "A"),
        _entry("Visa Status: O-1", "T"),
    ], emit_comments=False)
    assert "01/02/1970" not in text and "O-1" not in text
    assert PII_REDACTED_NOTICE in text
    comments = _comments(tmp_path / "out.docx")
    assert len(comments) == 1, comments
    author, body = comments[0]
    assert author == WITHHELD_COMMENT_AUTHOR
    lines = body.split("\n")
    assert lines[0] == WITHHELD_COMMENT_HEADER
    assert " • date of birth (1 item, Personal Data)" in lines
    assert " • visa / immigration status (1 item, Appendix)" in lines
    assert "01/02/1970" not in body and "O-1" not in body, "a withheld value re-leaked into the comment"


def test_the_comment_element_splits_one_w_p_per_line(tmp_path):
    """`_create_comments_xml` must emit one <w:p> per line of the comment
    text, not join every line into a single paragraph's <w:t> -- Word
    collapses an embedded newline inside one <w:t> to a space, running the
    header, every bullet and the footer together on one line (#820 R3
    finding 2). The round-trip helper `_comments()` re-groups text by
    whatever <w:p> boundaries already exist, so it reads a single paragraph
    holding embedded '\\n' characters identically to one <w:p> per line and
    cannot tell them apart -- this test reads the raw <w:p> COUNT instead."""
    text = _render(tmp_path, [
        _entry("Date of Birth: 01/02/1970", "A"),
        _entry("Visa Status: O-1", "T"),
    ], emit_comments=False)
    assert PII_REDACTED_NOTICE in text
    with zipfile.ZipFile(tmp_path / "out.docx") as z:
        root = ET.fromstring(z.read("word/comments.xml"))
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    comments = root.findall(f"{W}comment")
    assert len(comments) == 1, comments
    paragraphs = comments[0].findall(f"{W}p")
    # header line + one bullet per category (date of birth, visa) + footer.
    expected = 1 + 2 + 1
    assert len(paragraphs) == expected, [
        "".join(t.text or "" for t in p.iter(f"{W}t")) for p in paragraphs]
    # And every <w:p> holds exactly one line's worth of text -- no line was
    # merged into its neighbor.
    for p in paragraphs:
        line_text = "".join(t.text or "" for t in p.iter(f"{W}t"))
        assert "\n" not in line_text


def test_withheld_comment_is_anchored_on_the_notice_paragraph(tmp_path):
    _render(tmp_path, [_entry("Date of Birth: 01/02/1970", "A")], emit_comments=False)
    doc = Document(str(tmp_path / "out.docx"))
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    anchored = [p for p in doc.paragraphs
                if p._p.find(f"{W}commentRangeStart") is not None]
    assert len(anchored) == 1
    assert PII_REDACTED_NOTICE in anchored[0].text


def test_withheld_comment_is_the_only_comment_even_with_classification_comments_on(tmp_path):
    """With emit_comments=True the Appendix's other bullets get their
    classification comments; the notice paragraph gets ONLY the withheld
    summary, not a second "Originally classified A" comment."""
    _render(tmp_path, [
        _entry("Date of Birth: 01/02/1970", "A"),
        _entry("Foreign Languages: French", "A"),
    ], emit_comments=True)
    comments = _comments(tmp_path / "out.docx")
    assert len([c for c in comments if c[0] == WITHHELD_COMMENT_AUTHOR]) == 1
    assert any("Originally classified" in body for _, body in comments), (
        "the classification comments were not emitted with emit_comments=True")
    doc = Document(str(tmp_path / "out.docx"))
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    notice = [p for p in doc.paragraphs if PII_REDACTED_NOTICE in p.text]
    assert len(notice) == 1
    assert len(notice[0]._p.findall(f"{W}commentRangeStart")) == 1


def test_notice_and_comment_still_emitted_with_recovery_disabled(tmp_path):
    """#820 R3 finding 3: `recover_unrendered_records=False` must disable
    ONLY the #221 record-line recovery -- never the withheld notice and its
    Word comment. The pass has already stripped the PII from the entry text
    either way; before this fix both were built inside
    `_recover_unrendered_records`, gated behind
    `if not self.recover_unrendered_records: return`, so setting the flag
    False silently suppressed the reader's only indication that something
    was withheld -- a second, silent loss stacked on top of the first."""
    text = _render(tmp_path, [
        _entry("SSN: 123-45-6789", "A"),
    ], recover_unrendered_records=False)
    assert "123-45-6789" not in text, "an SSN reached the rendered document"
    assert PII_REDACTED_NOTICE in text, (
        "the withheld notice was suppressed by an unrelated recovery flag")
    comments = _comments(tmp_path / "out.docx")
    assert len(comments) == 1, comments
    author, body = comments[0]
    assert author == WITHHELD_COMMENT_AUTHOR
    assert "social security number" in body.lower()
    assert "123-45-6789" not in body


# --------------------------------------------------------------------------
# the deny predicate itself
# --------------------------------------------------------------------------

def test_deny_predicate_requires_a_colon_terminator():
    """The colon terminator is load-bearing in two separate ways, and each
    relaxation deletes real CV content.

    Allowing '-' or an en-dash as a terminator swallows publication and award
    titles that merely begin with a listed word. Allowing slop before the colon
    ("children" + anything + ':') swallows any title containing one. All of
    these strings, or their shapes, occur in the corpus.
    """
    for keeper in [
        # would match if '-' / en-dash were accepted as a terminator
        "Born - Digital: A Study of Youth Media Practices",
        "Children - Oncology Group Consortium, Emeritus",
        "Spouse – A Documentary Film Review",
        # would match if slop were allowed before the colon
        "Children and Fire: Research on Burn Prevention",
        "Children of the Pandemic: A Longitudinal Cohort",
        "Born in the USA: Birth Cohort Methods",
        # ordinary corpus content that must never match
        "Children's Oncology Group - Emeritus",
        "Children's Hospital Colorado - Pillar Award",
        "Religion and Healing in America",
    ]:
        assert not _pii_fragments(keeper), f"false positive on {keeper!r}"


def test_deny_predicate_catches_the_real_labels():
    for pii in [
        "Date of Birth: 12/13/1947",
        "PLACE OF BIRTH: Cincinnati, Ohio",
        "Born: December 13, 1965",
        "Marital Status: Married",
        "Spouse's name: Jane Roe",
        "Children: Ann, Bob",
        "D.O.B.: 1/1/1970",
    ]:
        assert _pii_fragments(pii), f"missed {pii!r}"


def test_person_field_keys_accept_a_suffix():
    """Stage 4 names these keys freely, so every person stem takes a suffix --
    'wife_name' must be caught wherever 'spouse_name' is. Anchoring is what
    keeps ordinary keys out, so the suffix costs no precision."""
    for key in ["spouse_name", "wife_name", "husband_name", "children_names",
                "dependents_names", "marital_status_children",
                "personal_wife", "birthplace", "dob", "ssn"]:
        assert _PII_FIELD_KEY_RE.match(key), f"missed {key!r}"
    for keeper in ["institutional_email", "office_address", "housewife"]:
        assert not _PII_FIELD_KEY_RE.match(keeper), f"false positive {keeper!r}"


def test_research_vocabulary_still_off_the_list_is_not_denied():
    """sex/race are still deliberately NOT on the list -- ordinary research
    vocabulary that occurs as publication titles, unchanged by #820.

    `gender`/`ethnicity`/`religion` ARE on the list since #820, but only at
    the Personal Data / Appendix scope (`SCOPE_PERSONAL_AND_APPENDIX`): the
    #473 control "Gender: A Review of the Literature" is restored for every
    routed content code, where the ambiguous rows never apply -- see
    `test_protected_class_labels_deny_only_the_colon_form` for the two
    scopes side by side."""
    for keeper in [
        "Sex: differences in galanin expression",
        "Race: reporting practices in clinical trials",
    ]:
        assert not _pii_fragments(keeper), f"false positive on {keeper!r}"
    for content_title in [
        "Gender: A Review of the Literature",
        "Children: Research, Practice and Policy",
        "Health: A Journal Title",
    ]:
        assert not _pii_fragments(content_title, SCOPE_ALL_CODES), (
            f"content-code false positive on {content_title!r}")


def test_protected_class_labels_deny_only_the_colon_form():
    """#820 comment: religion/ethnicity/gender/veteran status/disability/
    health/blood type join the vocabulary as colon-terminated labels --
    every one of these leaked on a real CV before this ticket.

    The colon terminator is the same guard #473 built for
    marital-status/spouse/children, applied to this class for the first
    time: a bare occurrence of the word, with no colon directly after it,
    must still pass through untouched -- these are the ticket's own named
    negative controls (`docs` A-820, MUST NOT list). A *colon-terminated*
    title starting with one of these words ("Gender: A Review of the
    Literature") is denied ONLY where the entry is A-coded or Appendix-bound
    (#820 round 2's scope split); on a routed content code it renders.
    """
    for pii in [
        "Religion: Catholic",
        "Ethnicity: Hispanic",
        "Gender: Female",
        "Veteran Status: Yes",
        "Disability: None",
        "Health: Good",
        "Blood Type: O+",
    ]:
        assert _pii_fragments(pii), f"missed {pii!r}"
    for keeper in [
        "Health Sciences",
        "Public Health",
        "Gender Medicine",
        "Veterans Affairs Medical Center",
        "Age-related macular degeneration",
    ]:
        assert not _pii_fragments(keeper), f"false positive on {keeper!r}"


# --------------------------------------------------------------------------
# #821 R4 F-1: a bare-label cut may stop only at a KNOWN field label
#
# The round-3 stop searched the run for "1-4 word tokens then a colon", a
# WORD SHAPE, and the protected value's own trailing words satisfy it: a
# home address followed on the same run by a sibling field had its
# city/state -- or, for an address with no digits, nearly all of it --
# left in the residual and rendered into the Appendix. The stop is now a
# VOCABULARY (`normalization/pii.py::_KNOWN_FIELD_LABEL_RE`, built from
# `WITHHOLD_POLICY`'s label rows plus `_RENDER_SET_FIELD_LABELS`), so it
# can only stop where a field is actually NAMED, and a run with no known
# label in it is cut whole.
#
# Every case is asserted twice: on the pass's own residual by EQUALITY
# (`run_pii_pass` -- the leak-proof statement: the residual contains no
# token of the value), and on the rendered document (`_render` -- the
# wire: the survivor reached it, every forbidden token did not). All
# values synthetic.
# --------------------------------------------------------------------------

_KNOWN_LABEL_CASES = [
    # (id, text, residual, survives_in_document, forbidden_in_document)
    ("value_tail_is_words_then_a_known_label",
     "Home Address:        12 Elm St New York NY Citizenship: US",
     "Citizenship: US", "• Citizenship: US", ["Elm", "New York"]),
    ("value_is_all_words_then_a_known_label",
     "Home Address:        Elm House Oak Lane Citizenship: US",
     "Citizenship: US", "• Citizenship: US", ["Elm", "Oak Lane", "House"]),
    ("pipe_value_tail_is_words_then_a_known_label",
     "Home Address: | 12 Elm St Apt 4 Anytown Citizenship: US",
     "Citizenship: US", "• Citizenship: US", ["Elm", "Anytown", "Apt"]),
    ("value_carries_its_own_colon",
     # "Apt:" is colon-terminated and would stop a shape-based search
     # dead, leaving "4 Anytown" in the residual. It is not a field this
     # codebase renders, so it is not in the vocabulary and is cut with
     # the rest of the value.
     "Home Address: | 12 Elm St Apt: 4 Anytown Citizenship: US",
     "Citizenship: US", "• Citizenship: US", ["Elm", "Anytown", "Apt"]),
    ("gapped_phone_then_a_known_label",
     # The corpus shape the extension was built for: a column-aligned
     # field pair whose label is padded to a fixed width with spaces, a
     # phone value, then a sibling field one plain space later.
     "Home Phone:        555-0100 Citizenship: US",
     "Citizenship: US", "• Citizenship: US", ["555-0100"]),
    ("gapped_phone_then_a_known_render_set_label",
     # The survivor here is a render-set field rather than a policy
     # "render" default, and it reaches the PERSONAL DATA table's Work
     # email cell rather than the Appendix -- which is why the document
     # assertion is a substring and the residual assertion is equality.
     "Home Phone:        555-0100 Work Email: someone@example.org",
     "Work Email: someone@example.org", "someone@example.org", ["555-0100"]),
    ("no_known_label_in_the_run_cuts_the_whole_run",
     # The stated cost of a vocabulary: "Foo:" names no field this
     # pipeline renders, so the run is cut whole. The sibling is lost;
     # nothing of the address is leaked.
     "Home Address:        12 Elm St Anytown Foo: bar",
     "", None, ["Elm", "Anytown", "Foo", "bar"]),
    ("a_known_label_glued_into_a_word_is_not_a_label",
     # The word-start anchor. Without it the search stops on the
     # "citizenship" INSIDE "Noncitizenship" and everything before it --
     # the whole address -- renders.
     "Home Address: | 12 Elm St Noncitizenship: none",
     "", None, ["Elm", "Noncitizenship", "citizenship"]),
    ("newline_before_a_known_label_is_untouched",
     "Home Address:\nCitizenship: US",
     "Citizenship: US", "• Citizenship: US", ["Home Address"]),
    ("newline_before_a_numbered_known_label_is_untouched",
     "2. Home Address:\n3. Work Email: someone@example.org",
     "2. \n3. Work Email: someone@example.org", "someone@example.org",
     ["Home Address"]),
    ("delimiter_then_newline_refuses_the_residual",
     # #821 R3 F-2 / the verifier's g13b mutant: the `text[value_start]
     # == "\n"` guard in `_extend_bare_label_span`. The delimiter is a
     # pipe, so the extension starts, but the value is on the NEXT line --
     # the one place a cut may not reach. The value stays in the residual
     # uncut, the pass flags the entry (`_pii_orphaned_value`), and the
     # Appendix refuses it whole. Without the guard the address renders.
     "Home Address: | \n12 Elm St",
     "| \n12 Elm St", None, ["Elm"]),
]


@pytest.mark.parametrize(
    "text,residual,survives,forbidden",
    [(text, residual, survives, forbidden)
     for _, text, residual, survives, forbidden in _KNOWN_LABEL_CASES],
    ids=[case_id for case_id, *_ in _KNOWN_LABEL_CASES],
)
def test_a_bare_label_cut_stops_only_at_a_known_field_label(
        tmp_path: Path, text: str, residual: str, survives: str | None,
        forbidden: list[str]) -> None:
    """#821 R4 F-1, both halves in one case list.

    `residual` is `entry['text']` after the real `run_pii_pass`, asserted
    by equality: that is the statement "no token of the protected value is
    left behind", which a substring assertion cannot make. `survives` is
    what must reach the rendered document (None: nothing from this entry
    may), and `forbidden` is every value token that must not, read from
    the whole document rather than from one paragraph. A leading "• "
    on `survives` is a case-list sentinel meaning "must render as the
    appendix's Word list item", not a literal glyph (#864) -- checked via
    `_list_item_texts`, not a text-prefix match."""
    entry = {"text": text, "taxonomy_code": "A", "extracted_fields": {}}
    run_pii_pass({"A": [entry]}, routed_codes=RENDER_ROUTED_CODES,
                 section_names=TAXONOMY_TO_SECTION)
    assert entry["text"] == residual, (
        "the pass's residual is not exactly the sibling field")

    rendered = _render(tmp_path, [_a(text)])
    for token in forbidden:
        assert token not in rendered, f"{token!r} reached the document"
    if survives is None:
        assert "Citizenship: US" not in rendered
    elif survives.startswith("•"):
        expected_item = survives[len("• "):]
        assert expected_item in _list_item_texts(tmp_path / "out.docx"), (
            "the residual did not render as exactly that appendix list item: "
            f"{[p for p in _paragraph_texts(tmp_path / 'out.docx') if p.strip()][-6:]}")
    else:
        assert survives in rendered, "the sibling field did not reach the document"
    assert PII_REDACTED_NOTICE in rendered


def test_redaction_notice_is_not_reported_as_a_recovered_appendix_entry(tmp_path):
    """#531 x #820: `_recover_unrendered_records` reports the code of every
    appendix bullet it recovered so the render_warnings sidecar can name it
    as an `appendix_diversion`. The withheld notice is a bullet in that
    appendix too, but it is a notice, not a recovered entry -- it must not
    show up in the sidecar as an A-coded `recovered_unrendered` diversion."""
    _render(tmp_path, [
        _a("Date of Birth: 12/13/1947"),
        _a("Marital Status: Married, spouse Jane Roe"),
    ])
    sidecar = json.loads((tmp_path / "TESTPD_render_warnings.json").read_text())
    recovered = [w for w in sidecar["warnings"]
                 if w.get("check") == "appendix_diversion"
                 and w.get("reason") == "recovered_unrendered"]
    assert recovered == [], recovered


# --------------------------------------------------------------------------
# the template's own visa rows (#897)
# --------------------------------------------------------------------------

def _personal_data_rows(docx_path) -> dict[str, str]:
    """label -> value for the PERSONAL DATA table, located by its "Work
    email:" cell the way `_write_personal_data_table_cells` locates it."""
    doc = Document(str(docx_path))
    for table in doc.tables:
        cells = {c.text.strip() for r in table.rows for c in r.cells}
        if "Work email:" in cells:
            return {r.cells[0].text.strip(): r.cells[1].text.strip() for r in table.rows}
    raise AssertionError("no PERSONAL DATA table in the render")


def test_the_visa_answers_fill_the_template_slots_not_the_placeholder(tmp_path):
    """A CV already in the WCM template answers the two visa rows as
    label|value entries. Before #897 nothing consumed them: the eligibility
    slot rendered the template's own "Yes/No" placeholder, so the faculty's
    "No" read back as unanswered, and the row was not in the Appendix
    either (stage 2 had dropped it -- the other half of #897)."""
    gen = WCMTemplateGenerator(verbose=False)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    ip.write_text(json.dumps({"document_uid": "TESTPD", "entries": [
        _a("Is your eligibility to work in the U.S. based on an employment visa?: | Yes"),
        _a("If yes, please provide Visa type (Examples: J-1, H-1B, E-3, TN, etc.): | H-1B"),
    ]}))
    gen.generate(str(ip), str(op), research_summary_path=None)

    rows = _personal_data_rows(op)
    assert rows["Is your eligibility to work in the U.S. based on an employment visa?:"] == "Yes"
    assert rows["If yes, please provide Visa type (Examples: J-1, H-1B, E-3, TN, etc.):"] == "H-1B"
    # consumed into the slots, so neither row is appended as an
    # "<label> — <value>" Appendix residual
    text = _all_text(op)
    assert "— Yes" not in text and "— H-1B" not in text


def test_an_unanswered_visa_row_leaves_the_placeholder_alone(tmp_path):
    gen = WCMTemplateGenerator(verbose=False)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    ip.write_text(json.dumps({"document_uid": "TESTPD", "entries": [
        _a("Is your eligibility to work in the U.S. based on an employment visa?: | Yes/No"),
    ]}))
    gen.generate(str(ip), str(op), research_summary_path=None)

    rows = _personal_data_rows(op)
    assert rows["Is your eligibility to work in the U.S. based on an employment visa?:"] == "Yes/No"


# --------------------------------------------------------------------------
# slot ranking and phone-type keywords (#1222)
# --------------------------------------------------------------------------

def _contact_rows(tmp_path, entries, cv_owner=None) -> dict[str, str]:
    """The Personal Data table as {label cell: value cell}, read from raw
    w:t nodes so tracked insertions count."""
    _render(tmp_path, entries, cv_owner)
    rows = {}
    for table in Document(str(tmp_path / "out.docx")).tables:
        for row in table.rows:
            cells = ["".join(n.text or "" for n in c._tc.iter(W_T)).strip()
                     for c in row.cells]
            if len(cells) >= 2 and cells[0].endswith(":"):
                rows.setdefault(cells[0], cells[1])
    return rows


def test_labelled_work_address_outranks_an_earlier_banner_address(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Example University", {"address": "Example University"}, idx=0),
        _a("Business Address: 1 Sample Way, Exampleton, ZZ 00000\nPhone: 555-0100",
           {"address": "1 Sample Way, Exampleton, ZZ 00000",
            "phone": "555-0100"}, idx=1),
    ])
    assert "1 Sample Way" in rows["Office address:"]
    assert "Example University" not in rows["Office address:"]


def test_first_labelled_work_address_is_not_displaced_by_a_later_one(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Office Address: 1 Sample Way, Exampleton, ZZ 00000",
           {"address": "1 Sample Way, Exampleton, ZZ 00000"}, idx=0),
        _a("Work Address: 2 Other Road, Exampleton, ZZ 00000",
           {"address": "2 Other Road, Exampleton, ZZ 00000"}, idx=1),
    ])
    assert "1 Sample Way" in rows["Office address:"]
    assert "2 Other Road" not in rows["Office address:"]


def test_unlabelled_address_still_fills_an_empty_slot(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("3 Plain Street, Exampleton, ZZ 00000",
           {"address": "3 Plain Street, Exampleton, ZZ 00000"}),
    ])
    assert "3 Plain Street" in rows["Office address:"]


def test_labelled_work_address_never_surfaces_a_home_address(tmp_path):
    text = _render(tmp_path, [
        _a("Home Address: 9 Private Lane, Exampleton, ZZ 00000",
           {"address": "9 Private Lane, Exampleton, ZZ 00000"}, idx=0),
        _a("Business Address: 1 Sample Way, Exampleton, ZZ 00000",
           {"address": "1 Sample Way, Exampleton, ZZ 00000"}, idx=1),
    ])
    assert "1 Sample Way" in text
    assert "9 Private Lane" not in text


def test_cellular_in_a_department_name_does_not_make_the_phone_a_cell(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Department of Cellular Example Studies\nTel: 555-0100",
           {"phone": "555-0100"}),
    ])
    assert rows["Office telephone:"] == "555-0100"
    assert rows["Cell phone:"] == ""


def test_a_cell_label_still_routes_to_cell_phone(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Cell: 555-0100", {"phone": "555-0100"}),
    ])
    assert rows["Cell phone:"] == "555-0100"


@pytest.mark.parametrize("text", [
    "Mobile telephone: 555-0100",
    "Mobile Phone Number: 555-0100",
    "555-0100 cell\tdoe@example.com",
    "Cellphone: 555-0100",
    "Cell - 555-0100",
    "Cell/Text: 555-0100",
    "Mobile Ph: 555-0100",
    "Cell (preferred): 555-0100",
    "Cell phone 555-0100",
    "Name (cell) 555-0100",
])
def test_every_written_cell_label_shape_still_routes_to_cell_phone(tmp_path, text):
    rows = _contact_rows(tmp_path, [_a(text, {"phone": "555-0100"})])
    assert rows["Cell phone:"] == "555-0100"
    assert rows["Office telephone:"] == ""


def test_labelled_work_phone_outranks_an_earlier_unlabelled_phone(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Dr Example Doe\n1 Plain Street, Exampleton, ZZ 00000\n555-0101",
           {"phone": "555-0101"}, idx=0),
        _a("Primary Work Address:\t1 Sample Way\tExampleton, ZZ 00000\tPhone 555-0102",
           {"phone": "555-0102", "address": "1 Sample Way, Exampleton, ZZ 00000"}, idx=1),
    ])
    assert rows["Office telephone:"] == "555-0102"
    assert "1 Sample Way" in rows["Office address:"]


def test_labelled_home_phone_never_fills_the_office_row(tmp_path):
    text = _render(tmp_path, [
        _a("Home Phone: 555-0199", {"phone": "555-0199"}, idx=0),
        _a("Office Phone: 555-0102", {"phone": "555-0102"}, idx=1),
    ])
    assert "555-0102" in text
    assert "555-0199" not in text


def test_cell_as_the_first_word_of_a_program_name_is_not_a_label(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Cell Biology Program, Tel. 555-0100", {"phone": "555-0100"}),
    ])
    assert rows["Office telephone:"] == "555-0100"
    assert rows["Cell phone:"] == ""


def test_a_number_followed_by_a_cell_subject_is_not_a_cell_label(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Tel 555-0100 cell biology laboratory", {"phone": "555-0100"}),
    ])
    assert rows["Office telephone:"] == "555-0100"
    assert rows["Cell phone:"] == ""


@pytest.mark.parametrize("label", [
    "Office Phone", "Work Telephone", "Work Tel",
])
def test_every_work_phone_noun_outranks_a_banner_phone(tmp_path, label):
    rows = _contact_rows(tmp_path, [
        _a("Dr Example Doe\n555-0101", {"phone": "555-0101"}, idx=0),
        _a(f"{label}: 555-0102", {"phone": "555-0102"}, idx=1),
    ])
    assert rows["Office telephone:"] == "555-0102"


def test_a_residence_line_does_not_rank_an_address_for_the_office_slot(tmp_path):
    text = _render(tmp_path, [
        _a("1 Banner Street, Exampleton, ZZ 00000",
           {"address": "1 Banner Street, Exampleton, ZZ 00000"}, idx=0),
        _a("Residence: 9 Private Lane, Exampleton, ZZ 00000; Office phone: 555-0102",
           {"address": "9 Private Lane, Exampleton, ZZ 00000",
            "phone": "555-0102"}, idx=1),
    ])
    assert "1 Banner Street" in text
    assert "9 Private Lane" not in text


def test_a_school_name_before_tel_does_not_displace_a_street_address(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("1 Banner Street, Exampleton, ZZ 00000",
           {"address": "1 Banner Street, Exampleton, ZZ 00000"}, idx=0),
        _a("Example Business School, Tel. 555-0102",
           {"address": "Example Business School", "phone": "555-0102"}, idx=1),
    ])
    assert "1 Banner Street" in rows["Office address:"]


def test_a_fax_number_does_not_displace_an_office_phone(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Tel: 555-0101", {"phone": "555-0101"}, idx=0),
        _a("Office Fax Number: 555-0199", {"phone": "555-0199"}, idx=1),
    ])
    assert rows["Office telephone:"] == "555-0101"


def test_a_displaced_banner_address_is_recovered_not_lost(tmp_path):
    text = _render(tmp_path, [
        _a("Example Center for Sample Research",
           {"address": "Example Center for Sample Research"}, idx=0),
        _a("Business Address: 1 Sample Way, Exampleton, ZZ 00000",
           {"address": "1 Sample Way, Exampleton, ZZ 00000"}, idx=1),
    ])
    assert "1 Sample Way" in text
    assert "Example Center for Sample Research" in text


def test_a_value_from_a_structured_address_is_not_displaced(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Contact", {"address": {"office_address": "5 Dict Street, Exampleton",
                                   "home_address": "6 Hidden Lane, Exampleton"}}, idx=0),
        _a("Business Address: 1 Sample Way, Exampleton, ZZ 00000",
           {"address": "1 Sample Way, Exampleton, ZZ 00000"}, idx=1),
    ])
    assert "5 Dict Street" in rows["Office address:"]


@pytest.mark.parametrize("home_line", ["(h) 555-0199", "H: 555-0199"])
def test_a_displaced_banner_entry_never_surfaces_a_home_lettered_number(
        tmp_path, home_line):
    """The pii pass cuts only home WORDS; a displaced entry recovered whole
    must not print a number labelled "(h)" or "H:" (#1222). The banner names
    its workplace ("Office:"): a banner that gives a home number beside an
    unlabelled address gives the home address, which is withheld and never
    displaced (#1223, the test below)."""
    text = _render(tmp_path, [
        _a(f"Office: 1 Banner Street, Exampleton, ZZ 00000\n{home_line}",
           {"address": "1 Banner Street, Exampleton, ZZ 00000",
            "phone": "555-0199"}, idx=0),
        _a("Business Address: 1 Sample Way, Exampleton, ZZ 00000",
           {"address": "1 Sample Way, Exampleton, ZZ 00000"}, idx=1),
    ])
    assert "1 Sample Way" in text
    assert "1 Banner Street" in text, "the displaced address was lost"
    assert "555-0199" not in text, "a home-lettered number was rendered"


def _withheld_comment(tmp_path) -> str:
    """The withheld notice's Word comment text, or "" when none was written."""
    return "\n".join(text for author, text in _comments(tmp_path / "out.docx")
                     if author == WITHHELD_COMMENT_AUTHOR)


@pytest.mark.parametrize("text, phone", [
    # the corpus shape: the labels in the text and in the stage-4 value
    ("Example Doe 1 Plain Street Exampleton, ZZ 00000 Ph (h): 555-0198 "
     "Ph (w): 555-0102 Email: doe@example.org", "555-0198 (h); 555-0102 (w)"),
    # the labels in the stage-4 value only (a trailing label in the text)
    ("Example Doe\t1 Plain Street, Exampleton, ZZ 00000\tTel: 555-0198 (h); 555-0102 (w)",
     "555-0198 (h); 555-0102 (w)"),
    # the labels in the text only: stage 4 kept the bare numbers
    ("Example Doe     1 Plain Street, Exampleton, ZZ 00000     Ph (h): 555-0198     "
     "Ph (w): 555-0102", "555-0198; 555-0102"),
])
def test_a_home_labelled_number_and_its_banner_address_never_fill_the_office_rows(
        tmp_path, text, phone):
    """#1223 (EBYSBC MRJDWE-01): a banner whose phone value holds a home-labelled
    number and a work-labelled one, beside an unlabelled street address. The
    whole value used to fill Office telephone, home number and "(h)" label
    included, and the address filled Office address. The home number is
    withheld, the work number fills Office telephone, and the address goes to
    the (withheld) home slot."""
    rows = _contact_rows(tmp_path, [
        _a(text, {"name": "Example Doe", "phone": phone,
                  "address": "1 Plain Street, Exampleton, ZZ 00000",
                  "email": "doe@example.org"}),
    ])
    text = _all_text(tmp_path / "out.docx")
    assert "555-0102" in rows["Office telephone:"]
    assert "555-0198" not in text
    assert "1 Plain Street" not in text
    assert rows["Office address:"] == ""
    assert CAT_HOME_CONTACT in _withheld_comment(tmp_path)


def test_a_banner_that_names_its_workplace_keeps_its_address_beside_a_home_number(tmp_path):
    """The negative control: a workplace word in the entry ("Office") keeps an
    unlabelled address in Office address even beside a home-labelled number;
    only the home number is withheld."""
    rows = _contact_rows(tmp_path, [
        _a("Office: 1 Sample Way, Exampleton, ZZ 00000\tPh (h): 555-0198\tPh (w): 555-0102",
           {"phone": "555-0198 (h); 555-0102 (w)",
            "address": "1 Sample Way, Exampleton, ZZ 00000"}),
    ])
    assert "1 Sample Way" in rows["Office address:"]
    assert "555-0102" in rows["Office telephone:"]
    assert "555-0198" not in _all_text(tmp_path / "out.docx")


def test_1426_a_current_address_naming_no_workplace_is_withheld_as_home(tmp_path):
    """#1426 (NDMRSO MQJAVH 8): "Current Address" with a street and no
    institution, department or building word is the owner's home address. The
    Office catch-all rendered it as the Office address; it now goes to the
    (withheld) home slot, with the notice."""
    rows = _contact_rows(tmp_path, [
        _a("Current Address\t12 Sample Lane\tExampleton, ZZ  00000",
           {"address": "12 Sample Lane, Exampleton, ZZ 00000"}),
    ])
    assert "12 Sample Lane" not in _all_text(tmp_path / "out.docx")
    assert rows["Office address:"] == ""
    assert CAT_HOME_CONTACT in _withheld_comment(tmp_path)


def test_1426_a_current_address_naming_its_department_stays_the_office_address(tmp_path):
    """The negative control: a department word keeps a "Current Address" in
    Office address."""
    rows = _contact_rows(tmp_path, [
        _a("Current Address\tDepartment of Example\t12 Sample Lane\tExampleton, ZZ 00000",
           {"address": "Department of Example, 12 Sample Lane, Exampleton, ZZ 00000"}),
    ])
    assert "12 Sample Lane" in rows["Office address:"]


def _under(entry, *hierarchy):
    return {**entry, "hierarchy": list(hierarchy)}


_TOWN_AND_PHONE = ("Exampleton, ZZ  00000\t(555) 555-0198",
                   {"address": "Exampleton, ZZ 00000", "phone": "(555) 555-0198"})


@pytest.mark.parametrize("hierarchy", [
    ("Home Address",),
    ("HOME",),
    ("Residence",),
    ("Personal Data", "Home Address"),
])
def test_1222_an_entry_under_a_home_heading_never_fills_the_office_rows(tmp_path, hierarchy):
    """#1222 (NECRGC WYNUCX-01): stage 1b made the "Home Address:" label a
    heading, so the entry's own text held only a town, ZIP and phone. Read
    as unlabelled, they filled Office address and Office telephone. The
    nearest heading is now a label: both values go to the withheld home
    slots, with the notice."""
    rows = _contact_rows(tmp_path, [_under(_a(*_TOWN_AND_PHONE), *hierarchy)])
    text = _all_text(tmp_path / "out.docx")
    assert rows["Office address:"] == ""
    assert rows["Office telephone:"] == ""
    assert "555-0198" not in text
    assert "00000" not in text
    assert CAT_HOME_CONTACT in _withheld_comment(tmp_path)


@pytest.mark.parametrize("hierarchy, text", [
    pytest.param(("Personal Data",), _TOWN_AND_PHONE[0], id="no-home-heading"),
    pytest.param(("Homepage",), _TOWN_AND_PHONE[0], id="home-not-a-whole-word"),
    pytest.param(("Home Address", "Office"), _TOWN_AND_PHONE[0], id="nearer-heading-is-office"),
    pytest.param(("Home Address",), "Office: " + _TOWN_AND_PHONE[0], id="own-office-label"),
    pytest.param(("Home Address",), "Work\t" + _TOWN_AND_PHONE[0], id="own-work-label"),
    pytest.param(("Home Address",), "Business\t" + _TOWN_AND_PHONE[0], id="own-business-label"),
])
def test_1222_a_home_heading_yields_to_a_nearer_or_own_workplace_label(tmp_path, hierarchy, text):
    """The negative controls: a heading that names no home, a nearer
    heading naming the office, or a workplace word in the entry's own text
    keeps the values in the Office rows, as before."""
    rows = _contact_rows(tmp_path, [_under(_a(text, _TOWN_AND_PHONE[1]), *hierarchy)])
    assert "00000" in rows["Office address:"]
    assert "555-0198" in rows["Office telephone:"]


def test_1222_a_cell_number_under_a_home_heading_still_fills_the_cell_row(tmp_path):
    """A cell label in the entry's own text outranks the home heading: the
    owner's cell number keeps its row."""
    rows = _contact_rows(tmp_path, [
        _under(_a("Cell: 555-0100", {"phone": "555-0100"}), "Home Address")])
    assert rows["Cell phone:"] == "555-0100"


# #1222 (GFIDGK 0 / 11.0): an unlabelled banner address that the CV's contact
# table repeats under "Home address:" (here with a different ZIP), beside a
# labelled office address in the same table entry.
_BANNER_HOME = "12 Example Lane, Apt 4, Exampleton, ZZ 00001"
_LABELLED_HOME = "12 Example Lane, Apt 4, Exampleton, ZZ 00002"
_OFFICE = "1 Sample Way, Box 9, Exampleton, ZZ 00000"


def _banner(address=_BANNER_HOME):
    return _a(f"Example Doe, MD\t{address}\tdoe@example.com", {"address": address}, idx=0)


def _contact_table(*lines, address=_OFFICE, idx=11):
    return _a("\n".join(lines), {"address": address}, idx=idx)


def test_1222_a_banner_address_the_cv_labels_home_never_fills_the_office_row(tmp_path):
    rows = _contact_rows(tmp_path, [
        _banner(),
        _contact_table(f"Office address: | {_OFFICE}", f"Home address: | {_LABELLED_HOME}",
                       "Cell phone: | 555-0100"),
    ])
    text = _all_text(tmp_path / "out.docx")
    assert "1 Sample Way" in rows["Office address:"]
    assert "12 Example Lane" not in text
    assert CAT_HOME_CONTACT in _withheld_comment(tmp_path)


@pytest.mark.parametrize("code", ["A", "T"])
def test_1222_a_banner_home_address_is_withheld_with_no_office_address_given(tmp_path, code):
    """Rule 1 alone: the home-labelled entry has no office part, so the
    Office address row stays empty rather than print the home address. The
    home label counts wherever the CV gives it, an Appendix-bound (T) line
    included."""
    rows = _contact_rows(tmp_path, [
        _banner(),
        _entry(f"Home address: | {_LABELLED_HOME}", code, idx=11),
    ])
    assert rows["Office address:"] == ""
    assert "12 Example Lane" not in _all_text(tmp_path / "out.docx")


def test_1222_a_withheld_banner_home_address_is_not_recovered_to_the_appendix(tmp_path):
    """A banner holding only the home address, after the home slot is
    already filled, counts as consumed: handed to the Appendix recovery,
    its unlabelled address would print."""
    _contact_rows(tmp_path, [
        _a(f"Home address: | {_LABELLED_HOME}", idx=0),
        _a("Home: 12 Example Lane, Exampleton", {"address": "12 Example Lane, Exampleton"}, idx=1),
        _a(_BANNER_HOME, {"address": _BANNER_HOME}, idx=2),
    ])
    assert "12 Example Lane" not in _all_text(tmp_path / "out.docx")


def test_1222_a_labelled_office_address_fills_its_row_beside_a_home_part(tmp_path):
    """Rule 2 alone: one contact entry with an "Office address:" line and a
    "Home address:" line. The pii pass cuts the home line; its fragment no
    longer sends the office address to the withheld home slot."""
    rows = _contact_rows(tmp_path, [
        _contact_table(f"Office address: | {_OFFICE}", "Home address: | 9 Private Lane, Exampleton",
                       idx=0),
    ])
    text = _all_text(tmp_path / "out.docx")
    assert "1 Sample Way" in rows["Office address:"]
    assert "9 Private Lane" not in text


def test_1222_a_labelled_office_address_fills_its_row_when_its_tail_was_re_read(tmp_path):
    """Rule 2 reads only the street line: stage 4 can give the office value
    another ZIP or city part than its "Office address:" line, and the
    home part beside it, sharing nothing, still does not take it."""
    rows = _contact_rows(tmp_path, [
        _contact_table(f"Office address: | {_OFFICE}", "Home address: | 9 Private Lane, Exampleton",
                       address="1 Sample Way, Otherton ZZ", idx=0),
    ])
    assert "1 Sample Way" in rows["Office address:"]
    assert "9 Private Lane" not in _all_text(tmp_path / "out.docx")


def test_1222_a_labelled_office_address_fills_its_row_beside_an_uncut_home_line(tmp_path):
    """The home word on another line, which the pii pass leaves in the text
    ("Home:" is not one of its labels), does not reach the office line."""
    rows = _contact_rows(tmp_path, [
        _contact_table(f"Work address: {_OFFICE}", "Home: 9 Private Lane, Exampleton", idx=0),
    ])
    assert "1 Sample Way" in rows["Office address:"]
    assert "9 Private Lane" not in _all_text(tmp_path / "out.docx")


@pytest.mark.parametrize("lines, address", [
    pytest.param((f"Office address: | {_OFFICE}", "Home: 9 Private Lane, Exampleton"),
                 "9 Private Lane, Exampleton", id="home-value-off-the-office-line"),
    pytest.param(("Home/Office Address: | 9 Private Lane, Exampleton",),
                 "9 Private Lane, Exampleton", id="home-word-on-the-office-line"),
    pytest.param(("Home address: | 7 Other Road, Exampleton", "9 Private Lane, Exampleton"),
                 "9 Private Lane, Exampleton", id="unlabelled-line-in-a-home-entry"),
])
def test_1222_only_an_address_on_its_own_office_line_escapes_a_home_label(tmp_path, lines, address):
    """The negative controls for rule 2: an address that is not on an
    Office-address line, or whose line also says home, stays home."""
    rows = _contact_rows(tmp_path, [_contact_table(*lines, address=address, idx=0)])
    assert rows["Office address:"] == ""
    assert "9 Private Lane" not in _all_text(tmp_path / "out.docx")


@pytest.mark.parametrize("banner_address", [
    pytest.param("3 Plain Street, Exampleton, ZZ 00000", id="different-street"),
    pytest.param("Exampleton, ZZ 00000", id="shared-town-only"),
])
def test_1222_a_banner_address_the_cv_never_labels_home_still_fills_office(tmp_path, banner_address):
    """The negative controls for rule 1: a home label elsewhere withholds
    only its own street line, not a different street or a shared town."""
    rows = _contact_rows(tmp_path, [
        _banner(banner_address),
        _a(f"Home address: | {_LABELLED_HOME}", idx=11),
    ])
    assert banner_address.split(",")[0] in rows["Office address:"]


def test_1222_home_labelled_fragments_keep_only_home_ones():
    from unified_pipeline.stage6.sections import personal_data
    entries = [{"_pii_fragments": ["Place of birth: 1 Sample Way, Exampleton",
                                   "Home address: | 9 Private Lane"]}, {"text": "x"}]
    assert personal_data._home_labelled_fragments(entries) == ("Home address: | 9 Private Lane",)


@pytest.mark.parametrize("label", [
    pytest.param("Home Address:\n{}", id="value-on-the-next-line"),
    pytest.param("Residence:\n{}", id="uncut-label-value-on-the-next-line"),
    pytest.param("HOME ADDRESS\t{}", id="tab"),
    pytest.param("Residence: {}", id="residence"),
    pytest.param("Home: {}", id="home-colon"),
    pytest.param("Permanent address: {}", id="permanent-address"),
    pytest.param("Address (home): {}", id="home-in-brackets"),
    pytest.param("Current Home Address: {}", id="qualified-home-address"),
    pytest.param("Home address - {}", id="dash"),
    pytest.param("Home | {}", id="table-cell"),
    pytest.param("Residence\n{}", id="label-only-line"),
    pytest.param("Primary home address: {}", id="primary-qualifier"),
    pytest.param("Mailing/home address: {}", id="slash-qualifier"),
    pytest.param("Home (mailing): {}", id="bracketed-note"),
    pytest.param("Family residence: {}", id="family-qualifier"),
    pytest.param("\u2022 Home: {}", id="bullet-before-the-label"),
    pytest.param("| Residence | {}", id="pipe-before-the-label"),
    pytest.param("Home - {}", id="dash-before-a-space"),
    pytest.param("Residential address: {}", id="residential-address"),
    pytest.param("Permanent Home Address: {}", id="permanent-home-address"),
])
def test_1222_a_banner_address_under_any_home_label_shape_never_fills_office(tmp_path, label):
    """Rule 1 reads the home label from each entry's own text too, not
    only from what the pii pass cut: most of these labels it never cuts,
    and a bare "Home Address:" it cuts leaves its next-line value behind."""
    rows = _contact_rows(tmp_path, [
        _banner(),
        _a(label.format("12 Example Lane, Exampleton"), idx=11),
    ])
    assert rows["Office address:"] == ""


@pytest.mark.parametrize("office_lines", [
    pytest.param(("Office address: 100 Main Street, Suite 5, Exampleton",), id="same-line"),
    pytest.param(("Office address:", "100 Main Street, Suite 5, Exampleton"), id="next-line"),
])
def test_1222_a_labelled_office_address_sharing_a_home_street_line_still_fills_office(
        tmp_path, office_lines):
    """The negative control for rule 1: it is for an unlabelled address.
    An address on its own Office-address line keeps the Office row though
    a home address elsewhere shares its street line (another unit)."""
    rows = _contact_rows(tmp_path, [
        _contact_table(*office_lines, address="100 Main Street, Suite 5, Exampleton", idx=0),
        _a("Home address: | 100 Main Street, Apt 3, Exampleton", idx=11),
    ])
    assert "100 Main Street" in rows["Office address:"]


@pytest.mark.parametrize("other", [
    pytest.param("Home Institution: Example University, 3 Plain Street, Exampleton",
                 id="workplace-word-in-the-label"),
    pytest.param("Office address:\n3 Plain Street, Exampleton\nHome Address:\n9 Private Lane",
                 id="value-of-an-office-label-line"),
    pytest.param("Mailing address: 3 Plain Street, Home Valley",
                 id="home-word-in-the-value-not-the-label"),
    pytest.param("Residence:\nMailing address: 3 Plain Street, Exampleton",
                 id="label-line-before-a-labelled-line"),
    pytest.param("Residence: 9 Private Lane\n3 Plain Street, Exampleton",
                 id="line-after-a-label-with-its-value"),
    pytest.param("3 Plain Street, Exampleton\nHome Address:",
                 id="bare-home-label-with-no-value-after-it"),
    pytest.param("Home Address: 9 Private Lane\nDate of Birth:\n01/01/1970\n3 Plain Street, Exampleton",
                 id="orphan-of-another-label-beside-a-cut-home-address"),
    pytest.param("Home Address:\n9 Private Lane\nMailing address: 3 Plain Street, Exampleton",
                 id="labelled-line-in-an-orphaned-home-entry"),
    pytest.param("Permanent position: 3 Plain Street, Exampleton",
                 id="permanent-label-without-address"),
    pytest.param("Permanent Business Address: 3 Plain Street, Exampleton",
                 id="permanent-office-address"),
    pytest.param("Home: Example University, 3 Plain Street, Exampleton",
                 id="home-label-on-a-workplace-value"),
    pytest.param("Permanent address (hospital): 3 Plain Street, Exampleton",
                 id="workplace-note-in-a-home-label"),
])
def test_1222_a_banner_address_a_home_label_does_not_name_still_fills_office(tmp_path, other):
    """Negative controls for the text-read home labels. A home word beside
    a workplace word labels a workplace; a home word after the street is
    not a label; a label-only line takes the next line only when that line
    is a bare value, and a line with its value takes none. A bare "Home
    Address:" the pii pass cut orphans a value only when it had one, and
    only its own: not another label's orphan, not a labelled line, not
    the street after an "Office address:" line."""
    rows = _contact_rows(tmp_path, [
        _banner("3 Plain Street, Exampleton, ZZ 00000"),
        _a(other, idx=11),
    ])
    assert "3 Plain Street" in rows["Office address:"]


@pytest.mark.parametrize("text, code", [
    pytest.param("Coming home talk, 3 Plain Street, Exampleton", "M1", id="coming-home"),
    pytest.param("Nursing home rounds, 3 Plain Street, Exampleton", "D2", id="nursing-home"),
    pytest.param("Welcome home reception, 3 Plain Street, Exampleton", "M1", id="welcome-home"),
    pytest.param("Home visits, 3 Plain Street, Exampleton", "D2", id="home-visits"),
    pytest.param("Nursing home\n3 Plain Street, Exampleton", "D2", id="nursing-home-label-line"),
    pytest.param("Nursing home: 3 Plain Street, Exampleton", "D2", id="nursing-home-colon"),
    pytest.param("Outreach for people without a permanent address, 3 Plain Street, Exampleton",
                 "D2", id="permanent-address-in-prose"),
    pytest.param("Home-Care Services, 3 Plain Street, Exampleton, Medical Director, 2010-2015",
                 "D2", id="hyphenated-home-compound"),
    pytest.param("Home-Stretch Partners, 3 Plain Street", "D2", id="hyphenated-home-name"),
    pytest.param("Home-Care at 3 Plain Street, Exampleton", "D2", id="hyphenated-home-before-the-street"),
    pytest.param("Homestead: 3 Plain Street, Exampleton", "D2", id="home-word-run-on"),
    pytest.param("Residential: 3 Plain Street cohort study of older adults", "M1",
                 id="residential-colon-prose"),
    pytest.param("Residence: 2010-2013, Example Clinic, 3 Plain Street, Exampleton", "D1",
                 id="street-later-on-a-residence-line"),
    pytest.param("Home | Visits | 3 Plain Street, Exampleton", "D2", id="home-column-of-a-table-row"),
])
def test_1222_a_home_word_in_prose_before_the_office_street_labels_nothing(tmp_path, text, code):
    """Negative controls for the text-read home labels: a home word in a
    line's prose is not a home label, so the banner office address keeps
    the Office row and no home-contact notice is added."""
    rows = _contact_rows(tmp_path, [
        _banner("3 Plain Street, Exampleton, ZZ 00000"),
        _entry(text, code, idx=11),
    ])
    assert "3 Plain Street" in rows["Office address:"]
    assert CAT_HOME_CONTACT not in _withheld_comment(tmp_path)


@pytest.mark.parametrize("label, code", [
    pytest.param("Residence: {}", "D1", id="residence"),
    pytest.param("HOME: {}", "A", id="home-colon"),
])
def test_1222_a_banner_address_under_an_uncut_home_label_is_withheld(tmp_path, label, code):
    """The SET_ASIDE path fills the home slot itself: when the only home
    signal is a label the pii pass does not cut, the banner address is
    still recorded in the home-contact withheld notice."""
    rows = _contact_rows(tmp_path, [
        _banner(),
        _entry(label.format("12 Example Lane, Exampleton"), code, idx=11),
    ])
    assert rows["Office address:"] == ""
    assert CAT_HOME_CONTACT in _withheld_comment(tmp_path)


@pytest.mark.parametrize("banner_address", [
    pytest.param("12 Example Lane\tExampleton ZZ 00001", id="tab"),
    pytest.param("12 Example Lane; Exampleton ZZ 00001", id="semicolon"),
    pytest.param("12 Example Lane\nExampleton ZZ 00001", id="newline"),
])
def test_1222_a_banner_home_address_split_off_its_street_line_never_fills_office(
        tmp_path, banner_address):
    """The street line ends at a tab, semicolon or newline as well as a
    comma, so the banner's street matches the home-labelled one."""
    rows = _contact_rows(tmp_path, [
        _banner(banner_address),
        _a("HOME: 12 Example Lane, Exampleton", idx=11),
    ])
    assert rows["Office address:"] == ""


_HOME_THEN_OFFICE = "Home: 9 Private Lane, Exampleton   Office: 1 Sample Way, Exampleton"


@pytest.mark.parametrize("entry", [
    pytest.param(_a(_HOME_THEN_OFFICE, {"address": "9 Private Lane, Exampleton"}, idx=11),
                 id="home-value-extracted"),
    pytest.param(_a(_HOME_THEN_OFFICE, idx=11), id="no-fields"),
    pytest.param(_entry(_HOME_THEN_OFFICE, "T", idx=11), id="appendix-line"),
    pytest.param(_a("Home | 9 Private Lane, Exampleton | Office | 1 Sample Way, Exampleton", idx=11),
                 id="table-row"),
])
def test_1222_an_office_address_after_a_home_value_on_one_line_still_fills_office(tmp_path, entry):
    """A keep-old control for rule 1: a home-labelled line labels home only
    up to the office label after its value, so the banner's office street,
    given again after "Office:" on that line, keeps the Office row. (Where
    the pii pass leaves the "Home:" line uncut, the Appendix prints it on
    origin/dev too; that is not this rule's to change.)"""
    rows = _contact_rows(tmp_path, [_banner("1 Sample Way, Exampleton"), entry])
    assert "1 Sample Way" in rows["Office address:"]


@pytest.mark.parametrize("fragment, home", [
    pytest.param(_HOME_THEN_OFFICE, "Home: 9 Private Lane, Exampleton   ", id="office-colon"),
    pytest.param("Home address: 9 Private Lane; Work address 1 Sample Way",
                 "Home address: 9 Private Lane; ", id="work-address"),
    pytest.param("Home/Office Address: 9 Private Lane", "Home/Office Address: 9 Private Lane",
                 id="office-word-in-the-label"),
    pytest.param("Home: 9 Work Street", "Home: 9 Work Street", id="office-word-in-the-street"),
])
def test_1222_home_part_ends_at_an_office_label_after_the_value(fragment, home):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._home_part(fragment) == home


def test_an_address_beside_an_unlabelled_or_work_number_still_fills_the_office_row(tmp_path):
    """Only a HOME label moves the address: a banner with a plain or a
    work-labelled number keeps its address in Office address, as before."""
    rows = _contact_rows(tmp_path, [
        _a("Example Doe 1 Plain Street Exampleton, ZZ 00000 Ph (w): 555-0102",
           {"phone": "555-0102 (w)", "address": "1 Plain Street, Exampleton, ZZ 00000"}),
    ])
    assert "1 Plain Street" in rows["Office address:"]
    assert "555-0102" in rows["Office telephone:"]


@pytest.mark.parametrize("text", [
    f"Born: {PRE_LLM_PLACEHOLDER}; Exampleville, Examplestan",
    f"Born: {PRE_LLM_PLACEHOLDER}     Exampleville, Examplestan",
])
def test_a_place_of_birth_after_a_born_label_never_fills_office_address(tmp_path, text):
    """#1223 (EBYSBC EQADVR-02): stage 4 lifted the place of birth after
    "Born: [withheld];" into `address`; the birth fragment stopped at the
    semicolon (or the column gap), so the Office address catch-all took it."""
    rows = _contact_rows(tmp_path, [
        _a(text, {"address": "Exampleville, Examplestan"}),
    ])
    assert rows["Office address:"] == ""
    assert "Exampleville" not in _all_text(tmp_path / "out.docx")


@pytest.mark.parametrize("text", [
    # the continuation stops at a line break by design
    f"Born: {PRE_LLM_PLACEHOLDER}\nExampleville, Examplestan",
    # no colon after the birth word
    f"Born {PRE_LLM_PLACEHOLDER}; Exampleville, Examplestan",
    f"Place of birth\tExampleville, Examplestan",
])
def test_an_address_on_a_birth_line_never_fills_office_address(tmp_path, text):
    """#1223 (EBYSBC EQADVR-02, the issue's "never fill office_address from a
    born/birth line"): a birth word in the entry and no address or workplace
    word, so stage 4's `address` is the place of birth. It fills no Office
    cell, is withheld, and the entry's residual is not recovered either."""
    rows = _contact_rows(tmp_path, [
        _a(text, {"address": "Exampleville, Examplestan"}),
    ])
    assert rows["Office address:"] == ""
    assert "Exampleville" not in _all_text(tmp_path / "out.docx")
    assert "birth" in _withheld_comment(tmp_path)


@pytest.mark.parametrize("text", [
    f"Born: {PRE_LLM_PLACEHOLDER}\nOffice: 1 Sample Way, Exampleton, ZZ 00000",
    f"Born {PRE_LLM_PLACEHOLDER}; Address: 1 Sample Way, Exampleton, ZZ 00000",
])
def test_a_labelled_address_beside_a_birth_line_still_fills_office_address(tmp_path, text):
    """The negative control: an address or workplace word says the value is
    a contact address, so the birth guard leaves it in Office address."""
    rows = _contact_rows(tmp_path, [
        _a(text, {"address": "1 Sample Way, Exampleton, ZZ 00000"}),
    ])
    assert "1 Sample Way" in rows["Office address:"]


def test_married_and_grandchildren_lines_never_reach_the_appendix(tmp_path):
    """#1223 (EBYSBC EQADVR-01): two A-coded family lines the Personal Data
    block does not consume were recovered into the Appendix whole."""
    text = _render(tmp_path, [
        _a("Example Doe", {"name": "Example Doe"}, idx=0),
        _a("Married: Pat Example, Ed.D.", idx=1),
        _a("Grandchildren \u2013 Kim Example, Lee, Bob, Cy", idx=2),
    ])
    assert "Pat Example" not in text
    assert "Kim Example" not in text and "Lee, Bob" not in text
    assert PII_REDACTED_NOTICE in text


def test_a_displaced_phone_entry_never_surfaces_a_home_lettered_number(tmp_path):
    text = _render(tmp_path, [
        _a("Tel: 555-0101\n(h) 555-0199",
           {"phone": "555-0101, 555-0199"}, idx=0),
        _a("Office Phone: 555-0102", {"phone": "555-0102"}, idx=1),
    ])
    assert "555-0102" in text
    assert "555-0199" not in text, "a home-lettered number was rendered"


def test_a_cell_label_written_straight_before_a_number_without_punctuation(tmp_path):
    """The label-end alternative `Cell 555-...` with no colon or dash; the two
    numbers do not pair with the extracted value, so only the block-level
    regex can route it."""
    rows = _contact_rows(tmp_path, [
        _a("Cell 555-0100, Office 555-0101",
           {"phone": "555-0100, 555-0101"}),
    ])
    assert rows["Cell phone:"] != ""


# --------------------------------------------------------------------------
# #1221 (EBYSBC E24): the owner's own banner is not a recovered orphan
# --------------------------------------------------------------------------

_SAMPLE_OWNER = {"first_name": "Jane", "middle_name": "Q.", "last_name": "Sample",
                 "full_name_with_credentials": "Jane Q. Sample, MD"}
_BANNER_ORPHANS = (
    "Name Jane Q. Sample, MD",  # a label the cover writes with a colon
    "SEQ CHAPTER \\h \\r 1: JANE Q SAMPLE, M.D.",  # a Word field code before the name
    "Jane Q. Sample, MD 1",  # a running header with its page number
    "Curriculum Vitae: Jane Q. Sample, MD",
)


def _list_item_texts_after(tmp_path, entries, cv_owner) -> set[str]:
    """The Appendix bullets of a real render with recovery on."""
    gen = WCMTemplateGenerator(verbose=False)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    payload = {"document_uid": "TESTPD", "entries": entries}
    if cv_owner:
        payload["cv_owner"] = cv_owner
    ip.write_text(json.dumps(payload))
    gen.generate(str(ip), str(op), research_summary_path=None)
    return _list_item_texts(op)


def test_owner_banner_and_running_header_are_not_recovered(tmp_path):
    entries = [_a(text, idx=i) for i, text in enumerate(_BANNER_ORPHANS)]
    entries.append(_a("Foreign Languages: Spanish, French", idx=9))
    items = _list_item_texts_after(tmp_path, entries, _SAMPLE_OWNER)
    assert "Foreign Languages: Spanish, French" in items
    assert not set(_BANNER_ORPHANS) & items


def test_owner_banner_needs_the_cv_owner_to_be_recognised(tmp_path):
    # Without the owner's name the banner is ordinary text and still recovered,
    # so the recovery pass is reading the render's own cv_owner.
    items = _list_item_texts_after(tmp_path, [_a("Name Jane Q. Sample, MD")], None)
    assert "Name Jane Q. Sample, MD" in items


# --------------------------------------------------------------------------
# #1222 (EBYSBC E25, E10, E14): contact values that reached the wrong slot or
# none -- a Home/Office line, a department as an address, labels after the
# numbers, off-schema keys, a contact block coded as a position, an ORCID iD
# --------------------------------------------------------------------------

def test_a_home_and_office_line_routes_each_half_by_its_own_label(tmp_path):
    """EQADVR-03: the word 'home' on the line sent the office address and
    the office phone to the withheld home slots."""
    entry = _a("Addresses: Home: 9 Private Lane, Exampleton, ZZ 00000\t"
               "Office: Department of Examples, Example University\t"
               "Example Bldg, Room 12, 555-0100\tjdoe@example.edu",
               {"address": "Home: 9 Private Lane, Exampleton, ZZ 00000; Office: Department "
                           "of Examples, Example University, Example Bldg, Room 12",
                "phone": "555-0100", "email": "jdoe@example.edu"})
    rows = _contact_rows(tmp_path, [entry])
    assert "Example Bldg, Room 12" in rows["Office address:"]
    assert rows["Office telephone:"] == "555-0100"
    assert "Private Lane" not in _all_text(tmp_path / "out.docx")


def test_a_home_and_office_line_keeps_a_home_number_withheld(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Home: 9 Private Lane, Exampleton\t555-0199\tOffice: 1 Sample Way, Exampleton",
           {"phone": "555-0199"}),
    ])
    assert rows["Office telephone:"] == ""
    assert rows["Cell phone:"] == ""


def test_a_department_name_is_not_an_office_address(tmp_path):
    """RVROVQ-04: a 'Department:' line filled Office address; neither it
    nor the school line is an address."""
    rows = _contact_rows(tmp_path, [
        _a("Department: Department of Example Studies",
           {"address": "Department of Example Studies"}, idx=0),
        _a("School: Example University School of Medicine",
           {"address": "Example University School of Medicine"}, idx=1),
    ])
    assert rows["Office address:"] == ""
    # Not lost: the lines are recovered into the Appendix, as a displaced
    # banner address is.
    assert {"Department: Department of Example Studies",
            "School: Example University School of Medicine"} <= _list_item_texts(tmp_path / "out.docx")


def test_a_school_name_another_record_carries_stays_out_of_the_appendix(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("School: Example University School of Medicine",
           {"address": "Example University School of Medicine"}, idx=1),
        _entry("2001-Present Professor, Example University School of Medicine", "D1",
               {"title": "Professor", "institution": "Example University School of Medicine",
                "start_date": "2001", "end_date": "Present"}, idx=20),
    ])
    assert rows["Office address:"] == ""
    assert "School: Example University School of Medicine" not in _list_item_texts(tmp_path / "out.docx")


def test_a_department_name_does_not_block_a_later_street_address(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Example University School of Medicine",
           {"address": "Example University School of Medicine"}, idx=0),
        _a("1 Sample Way, Exampleton", {"address": "1 Sample Way, Exampleton"}, idx=1),
    ])
    assert rows["Office address:"] == "1 Sample Way, Exampleton"


@pytest.mark.parametrize("address, expected", [
    ("Department of Example Studies", False),
    ("Example University School of Medicine", False),
    ("1 Sample Way, Exampleton", True),
    ("Example Hall, Example University", True),
    ("Example University, Exampleton, ZZ", True),
    ("Room B-12, Example Building", True),
    ("Unit 4B, Example Institute", True),
])
def test_names_a_street_or_number(address, expected):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._names_a_street_or_number(address) is expected


def test_numbers_labelled_after_them_take_their_own_rows(tmp_path):
    """EQGGRB-04: '<n> (cell) <n> (office)' put the office number in the
    Cell phone row and left Office telephone empty."""
    rows = _contact_rows(tmp_path, [
        _a("1 Sample Way, Exampleton\tTelephone: (555) 555-0101 (cell)\t(555) 555-0102 (office)",
           {"phone": "(555) 555-0101 (cell); (555) 555-0102 (office)",
            "address": "1 Sample Way, Exampleton"}),
    ])
    assert rows["Cell phone:"] == "(555) 555-0101"
    assert rows["Office telephone:"] == "(555) 555-0102"


def test_each_part_of_a_joined_phone_value_keeps_its_own_label(tmp_path):
    """The labels ride on the parts of the stage-4 value, not beside the
    numbers in the text; a fax part is no office number."""
    rows = _contact_rows(tmp_path, [
        _a("1 Sample Way, Exampleton\tPhone numbers (cell), (fax) and (office)\t"
           "(555) 555-0101\t(555) 555-0103\t(555) 555-0102",
           {"phone": "(555) 555-0101 (cell); (555) 555-0103 (fax); (555) 555-0102 (office)",
            "address": "1 Sample Way, Exampleton"}),
    ])
    assert rows["Cell phone:"] == "(555) 555-0101"
    assert rows["Office telephone:"] == "(555) 555-0102"


def test_a_cell_label_at_another_number_does_not_make_this_one_a_cell(tmp_path):
    """ZCTARO-06: 'Tel: <n> Cell: <n>' with the Tel number as `phone` and the
    cell number under `cell_phone`; the Tel number took the Cell phone row."""
    rows = _contact_rows(tmp_path, [
        _a("Research Address\t1 Sample Way, Exampleton, ZZ 00000\t"
           "Tel: 555-555-0101 Cell: 555-555-0102\tFax: 555-555-0103",
           {"phone": "555-555-0101", "cell_phone": "555-555-0102", "fax_research": "555-555-0103",
            "research_address": "1 Sample Way, Exampleton, ZZ 00000"}),
    ])
    assert rows["Office telephone:"] == "555-555-0101"
    assert rows["Cell phone:"] == "555-555-0102"
    assert rows["Office address:"] == "1 Sample Way, Exampleton, ZZ 00000"


@pytest.mark.parametrize("line, phone, home_number", [
    ("555-555-0100 (work); 555-555-0101 (fax); 555-555-0102 (home)", None, "555-555-0102"),
    ("555-555-0100 (work); 555-555-0101 (fax); 555-555-0102(home)", None, "555-555-0102"),
    # the home number shares only its last digits with the work number
    ("555-555-0100 (work); 555-123-0100 (home)", "555-555-0100", "555-123-0100"),
    # "(home)" need not end the line
    ("555-555-0100 (work); 555-555-0102 (home); email a@example.org", "555-555-0100",
     "555-555-0102"),
    # every home label is dropped, not just the first
    ("555-555-0100 (work); 555-555-0101 (home); 555-555-0102 (home)", "555-555-0100",
     "555-555-0101"),
    # more than one blank before the label
    ("555-555-0100 (work); 555-555-0102  (home)", "555-555-0100", "555-555-0102"),
    # a line break before the label
    ("555-555-0100 (work); 555-555-0102\n(home)", "555-555-0100", "555-555-0102"),
    # the home number shares six final digits with the work number, not seven
    ("555-555-0100 (work); 555-655-0100 (home)", "555-555-0100", "555-655-0100"),
    # an area code in parentheses starts the home number, not the work one
    ("555-555-0100 (555) 555-0102 (home)", "555-555-0100", "(555) 555-0102"),
])
def test_a_home_label_trailing_another_number_leaves_the_work_number_in_office(
        tmp_path, line, phone, home_number):
    """YOXXOH-05: every label trails its number, and the "(home)" after the
    last one sent the work number to the withheld home slot as well, so
    Office telephone was empty and the whole line, home number included,
    went to the Appendix."""
    entries = [_a(f"TELEPHONE\t{line}", {"phone": phone or line})]

    rows = _contact_rows(tmp_path, entries)

    assert rows["Office telephone:"].startswith("555-555-0100")
    assert home_number not in _render(tmp_path, entries)


@pytest.mark.parametrize("text, phone", [
    # the home label is this number's own
    ("Phone: 555-555-0102 (home)", "555-555-0102"),
    # the value still holds the home number beside the work one
    ("555-555-0100 (work); 555-555-0102 (home)", "555-555-0100; 555-555-0102"),
    # a number straight after "(home)" may be the one it labels
    ("555-555-0101 (home) 555-555-0102", "555-555-0102"),
    # only a bare "(home)" is that number's label alone
    ("555-555-0101 (home office); 555-555-0102", "555-555-0102"),
    ("555-555-0101 (homephone); 555-555-0102", "555-555-0102"),
    # a "(home):" labels the number after it, the one the value holds
    ("555-555-0101 (home): 555-555-0102", "555-555-0102"),
    # the work label belongs to the number before it, not the home number
    ("555-555-0100 (work) 555-555-0102 (home)", "555-555-0102"),
    # two numbers read as one: the value holds the home one (#1823 review)
    ("TELEPHONE: 555-555-0100 555-555-0102 (home)", "555-555-0102"),
    # ...and with a country code or an extension on the value (#1823 review 2)
    ("TELEPHONE: 555-555-0100 555-555-0102 (home)", "+1 555-555-0102"),
    ("TELEPHONE: 555-555-0100 555-555-0102 (home)", "1-555-555-0102"),
    ("TELEPHONE: 555-555-0100 555-555-0102 (home)", "555-555-0102 ext 7"),
    # the line drops the home number's area code, the value keeps it
    ("555-0100 555-0102 (home)", "+1 212-555-0102"),
    # the value joins the home number before the work one with a space (#1823 review 3)
    ("TELEPHONE: 555-555-0100 (work); 555-555-0102 (home)", "555-555-0102 555-555-0100"),
    ("TELEPHONE: 555-555-0100 (work); 555-555-0102 (home)", "555.555.0102 555.555.0100"),
    # the joined span's first number is the value's
    ("TELEPHONE: 555-555-0102 555-555-0100 (home)", "555-555-0102"),
    # one side drops an area code inside a joined pair
    ("555-555-0100 (work); 555-555-0102 (home)", "555-0102 555-555-0100"),
    ("TELEPHONE: 555-0102 555-555-0100 (home)", "+1 212-555-0102"),
    # a value listing the joined span's first number beside another one
    ("TELEPHONE: 555-555-0102 555-555-0100 (home)", "555-555-0102; 555-555-0199"),
    # the text writes the home number shorter than the value
    ("212-555-0100 (work); 55-0102 (home)", "212-555-0102"),
    # a value with no digits keeps every home label
    ("555-555-0100 (work); 555-555-0102 (home)", "see cv"),
    # the value spells the home number without its area code
    ("555-555-0100 (work); 555-555-0102 (home)", "555-0102"),
    # the value lists the home number first
    ("555-555-0100 (work); 555-555-0102 (home)", "555-555-0102; 555-555-0100"),
])
def test_a_home_label_the_value_may_own_still_withholds_it(tmp_path, text, phone):
    rows = _contact_rows(tmp_path, [_a(text, {"phone": phone})])
    assert rows["Office telephone:"] == ""


def test_off_schema_street_and_phone_keys_fill_the_office_rows(tmp_path):
    """YYVHNN-02: stage 4 left `address` and `phone` null and set the parts
    under keys of their own."""
    rows = _contact_rows(tmp_path, [
        _a("Example University\t1 Sample Way\tExampleton, ZZ 00000\t"
           "(office): 555-555-0101\t(cell): 555-555-0102",
           {"street_address": "1 Sample Way", "city": "Exampleton", "state": "ZZ",
            "zip_code": "00000", "office_phone": "555-555-0101",
            "cell_phone": "555-555-0102"}),
    ])
    assert rows["Office address:"] == "1 Sample Way, Exampleton, ZZ 00000"
    assert rows["Office telephone:"] == "555-555-0101"
    assert rows["Cell phone:"] == "555-555-0102"


def test_an_off_schema_office_address_beside_a_home_line_fills_the_office_rows(tmp_path):
    entry = _a("Home: 9 Private Lane, Exampleton, ZZ 00000\tOffice: Department of "
               "Examples, Slot #5, Example University, Exampleton\tPhone: (555) 555-0101",
               {"home_address": "9 Private Lane, Exampleton, ZZ 00000",
                "office_address": "Department of Examples, Slot #5, Example University",
                "phone": "(555) 555-0101"})
    rows = _contact_rows(tmp_path, [entry])
    assert "Slot #5" in rows["Office address:"]
    assert rows["Office telephone:"] == "(555) 555-0101"
    assert "Private Lane" not in _all_text(tmp_path / "out.docx")


@pytest.mark.parametrize("fields, phone, address", [
    ({"research_phone": "555-555-0101", "cell_phone": "555-555-0102"},
     {"office": "555-555-0101", "cell": "555-555-0102"}, None),
    ({"work_phone": "555-555-0101", "clinic_address": "2 Clinic Road, Exampleton"},
     {"office": "555-555-0101"}, {"office_address": "2 Clinic Road, Exampleton"}),
    # `address` set: an office-named key is still read; the caller routes it
    # after `address`, so it fills only an empty Office address (#1222)
    ({"address": "1 Sample Way", "research_address": "2 Clinic Road"}, None,
     {"office_address": "2 Clinic Road"}),
    # ... but not when it repeats `address`, which may be a withheld home value
    ({"address": "9 Private Lane", "work_address": " 9 private lane. "}, None, None),
    # street parts are read only when `address` is empty: they may be `address`
    ({"address": "1 Sample Way", "street": "1 Sample Way", "city": "Exampleton"}, None, None),
    ({"street": "1 Sample Way", "city": "Exampleton"}, None,
     {"office_address": "1 Sample Way, Exampleton"}),
    # a city and state with no street are not an address
    ({"city": "Exampleton", "state": "ZZ"}, None, None),
    # a home key is never read
    ({"home_address": "9 Private Lane", "home_phone": "555-555-0199"}, None, None),
])
def test_offschema_contact_maps_slot_named_keys(fields, phone, address):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._offschema_contact(fields, []) == (phone, address)


def test_an_off_schema_office_address_fills_the_row_when_address_is_home(tmp_path):
    """RCBKFG CAOACN 3 (WJMJXF-R7): stage 4 put the home address in
    `address` and the office address in `work_address`. The home value is
    withheld, and the office key was never read because `address` was set,
    so Office address rendered empty."""
    entry = _a("Home: 9 Private Lane, Exampleton, ZZ 00000\tPhone: (555) 555-0199\t"
               "Department of Examples, 1 Sample Way, Exampleton, ZZ 00000",
               {"address": "9 Private Lane, Exampleton, ZZ 00000",
                "work_address": "Department of Examples, 1 Sample Way, Exampleton, ZZ 00000"})
    rows = _contact_rows(tmp_path, [entry])
    assert rows["Office address:"] == "Department of Examples, 1 Sample Way, Exampleton, ZZ 00000"
    assert "Private Lane" not in _all_text(tmp_path / "out.docx")


def test_an_off_schema_office_address_does_not_displace_an_office_address(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Office: 1 Sample Way, Exampleton, ZZ 00000",
           {"address": "1 Sample Way, Exampleton, ZZ 00000",
            "clinic_address": "2 Clinic Road, Exampleton, ZZ 00000"}),
    ])
    assert rows["Office address:"] == "1 Sample Way, Exampleton, ZZ 00000"


def test_an_off_schema_value_from_a_protected_fragment_is_not_taken(tmp_path):
    entry = _a("Contact", {"office_phone": "555-555-0101"})
    entry["_pii_fragments"] = ["Home phone: 555-555-0101"]
    rows = _contact_rows(tmp_path, [entry])
    assert rows["Office telephone:"] == ""


def _position_with_contact_block(email="jdoe@example.edu", extra=""):
    return _entry(f"Current Position: Professor\tExample Hospital\t{extra}"
                  "Example Bldg, Room 4\t100 Sample Avenue, Box 2\tExampleton, Examplestate\t"
                  f"Phone: (555) 555-0103\tFax: (555) 555-0104\tEmail: {email}",
                  "D1", {"title": "Professor", "institution": "Example Hospital"}, idx=7)


def test_a_contact_block_coded_as_a_position_fills_the_office_rows(tmp_path):
    """E10 (BZZNRL 7, HZGJFM 729, MUHLLD 10, GJXIWD 2): the block holding
    the owner's work email was coded D1, so its phone and street address
    reached no Personal Data row."""
    rows = _contact_rows(tmp_path, [_a("Jane Doe", {"name": "Jane Doe"}, idx=0),
                                    _position_with_contact_block()])
    assert rows["Work email:"] == "jdoe@example.edu"
    assert rows["Office telephone:"] == "(555) 555-0103"
    # The cell's lines are joined without a separator by this reader.
    assert rows["Office address:"] == "Example Bldg, Room 4100 Sample Avenue, Box 2Exampleton, Examplestate"
    assert "555-0104" not in " ".join(rows.values())


def test_a_street_line_that_holds_its_city_takes_no_later_line(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Jane Doe", {"name": "Jane Doe"}, idx=0),
        _entry("Current Position: Professor\t10000 Sample Avenue, Exampleton, ZZ 00000\t"
               "Example Clinic, Otherton, ZZ 00001\tPhone: (555) 555-0103\tjdoe@example.edu",
               "D1", {"title": "Professor"}, idx=7),
    ])
    assert rows["Office address:"] == "10000 Sample Avenue, Exampleton, ZZ 00000"


@pytest.mark.parametrize("entry", [
    pytest.param(_position_with_contact_block(email="referee@example.org"), id="not-the-owner-email"),
    pytest.param(_position_with_contact_block(extra="Born 1960, Exampleton\t"), id="birth-line"),
    pytest.param(_position_with_contact_block(extra="Home\t"), id="home-label"),
])
def test_a_contact_block_is_read_only_when_it_holds_the_owner_work_email(tmp_path, entry):
    rows = _contact_rows(tmp_path, [
        _a("Jane Doe\tjdoe@example.edu", {"name": "Jane Doe", "email": "jdoe@example.edu"}, idx=0),
        entry,
    ])
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == ""


def test_an_orcid_on_a_contact_line_renders_as_a_researcher_profile(tmp_path):
    """SJWASY-05: the A entry's ORCID iD rendered nowhere."""
    text = _render(tmp_path, [
        _a("Phone: 555-555-0101\tORCID: https://orcid.org/0000-0002-1825-0097",
           {"phone": "555-555-0101", "orcid": "0000-0002-1825-0097"}),
    ])
    assert text.count("0000-0002-1825-0097") == 1
    assert "ORCID: 0000-0002-1825-0097" in _paragraph_texts(tmp_path / "out.docx")


def test_an_orcid_already_in_an_s0_entry_renders_once(tmp_path):
    text = _render(tmp_path, [
        _a("ORCID: 0000-0002-1825-0097", {"orcid": "0000-0002-1825-0097"}),
        _entry("ORCID iD: https://orcid.org/0000-0002-1825-0097", "S0", idx=40),
    ])
    assert text.count("0000-0002-1825-0097") == 1


def test_an_off_schema_address_from_a_protected_fragment_is_not_taken(tmp_path):
    entry = _a("Contact", {"research_address": "9 Private Lane, Exampleton, ZZ 00000"})
    entry["_pii_fragments"] = ["Spouse: 9 Private Lane, Exampleton, ZZ 00000"]
    rows = _contact_rows(tmp_path, [entry])
    assert rows["Office address:"] == ""


def test_an_orcid_from_a_protected_fragment_does_not_render(tmp_path):
    entry = _a("Contact", {"orcid": "0000-0002-1825-0097"})
    entry["_pii_fragments"] = ["Spouse ORCID: 0000-0002-1825-0097"]
    text = _render(tmp_path, [entry])
    assert "0000-0002-1825-0097" not in text


def _owner_and_block(block_text, fields=None, owner_fields=None):
    return [_a("Jane Doe\tjdoe@example.edu",
               {"name": "Jane Doe", "email": "jdoe@example.edu", **(owner_fields or {})}, idx=0),
            _entry(f"Current Position: Professor\tExample Hospital\t{block_text}\tjdoe@example.edu",
                   "D1", {"title": "Professor", "institution": "Example Hospital", **(fields or {})},
                   idx=7)]


@pytest.mark.parametrize("fragment, row", [
    ("Spouse phone: (555) 555-0103", "Office telephone:"),
    ("Spouse: 100 Sample Avenue\nExampleton, ZZ 00000", "Office address:"),
])
def test_a_contact_block_value_from_a_protected_fragment_is_not_taken(tmp_path, fragment, row):
    entries = _owner_and_block("100 Sample Avenue\tExampleton, ZZ 00000\tPhone: (555) 555-0103")
    entries[1]["_pii_fragments"] = [fragment]
    rows = _contact_rows(tmp_path, entries)
    assert rows[row] == ""
    # The value the fragment does not hold is still taken.
    other = {"Office telephone:", "Office address:"} - {row}
    assert rows[other.pop()] != ""


@pytest.mark.parametrize("block", [
    pytest.param("Fax Phone: (555) 555-0104", id="fax-phone"),
    pytest.param("Home Tel: (555) 555-0199", id="home-tel"),
    pytest.param("Mobile Phone: (555) 555-0102", id="mobile-phone"),
    pytest.param("Office 10-120", id="room-number-not-a-phone"),
])
def test_a_contact_block_takes_no_other_kind_of_number_for_office(tmp_path, block):
    rows = _contact_rows(tmp_path, _owner_and_block(block))
    assert rows["Office telephone:"] == ""


def test_a_contact_block_never_displaces_an_a_entry_phone(tmp_path):
    rows = _contact_rows(tmp_path, _owner_and_block(
        "100 Sample Avenue\tExampleton, ZZ 00000\tPhone: (555) 555-0103",
        owner_fields={"phone": "(555) 555-0101"}))
    assert rows["Office telephone:"] == "(555) 555-0101"
    # The cell's lines are joined without a separator by this reader.
    assert rows["Office address:"] == "100 Sample AvenueExampleton, ZZ 00000"


def test_the_contact_block_net_reads_no_a_entry_text(tmp_path):
    """A entries are routed by their stage-4 fields; the net reads only
    blocks coded elsewhere."""
    rows = _contact_rows(tmp_path, [
        _a("Jane Doe\tjdoe@example.edu\tPhone: (555) 555-0101",
           {"name": "Jane Doe", "email": "jdoe@example.edu"}, idx=0),
    ])
    assert rows["Office telephone:"] == ""


# #1222 (NECRGC EYTHNB 10, WYNUCX 5-17): an office block stage 3b coded O or
# D1 lists its number with no label, and in EYTHNB it holds no email either,
# so the contact-block net above took neither its phone nor its address. The
# two new paths, the preamble anchor and the unlabelled-number scan, act only
# on positive evidence that the block is the owner's office.

def _preamble_office_block(extra="", hierarchy=("Personal Data",), code="O"):
    entry = _entry(f"Director of Examples\tExample Center\tExample Medical Center\t{extra}"
                   "100 Sample Avenue, Mail code 1\tExampleton, ZZ 00000\t"
                   "555-555-0103\tFax: 555-555-0104",
                   code, {"leadership_role": "Director of Examples",
                          "institution": "Example Medical Center"}, idx=10)
    entry["hierarchy"] = list(hierarchy)
    return entry


def _preamble(text, code="O"):
    entry = _entry(text, code, idx=10)
    entry["hierarchy"] = ["Personal Data"]
    return entry


_OWNER_NO_EMAIL = _a("Jane Doe", {"name": "Jane Doe"}, idx=4)


@pytest.mark.parametrize("owner", [
    pytest.param(_a("Jane Doe\tEmail: jdoe@example.org",
                    {"name": "Jane Doe", "institutional_email": "jdoe@example.org"}, idx=4),
                 id="email-on-another-entry"),
    pytest.param(_OWNER_NO_EMAIL, id="no-email-at-all"),
])
@pytest.mark.parametrize("code", ["O", "D1"])
def test_1222_an_office_block_in_the_preamble_fills_the_office_rows(tmp_path, owner, code):
    rows = _contact_rows(tmp_path, [owner, _preamble_office_block(code=code)])
    assert rows["Office telephone:"] == "555-555-0103"
    # The cell's lines are joined without a separator by this reader.
    assert rows["Office address:"] == "100 Sample Avenue, Mail code 1Exampleton, ZZ 00000"
    assert "555-0104" not in " ".join(rows.values())


@pytest.mark.parametrize("entry", [
    pytest.param(_preamble_office_block(hierarchy=("Professional Experience",)),
                 id="not-in-personal-data"),
    pytest.param(_preamble_office_block(hierarchy=("Personal Data", "Contact")),
                 id="nested-heading"),
    pytest.param(_preamble_office_block(extra="Administrative Assistant: Pat Roe\t"),
                 id="staff-contact"),
    pytest.param(_preamble_office_block(extra="Home\t"), id="home-label"),
    pytest.param(_preamble("100 Sample Avenue\tExampleton, ZZ 00000\t555-555-0103"),
                 id="no-office-evidence"),
])
def test_1222_a_preamble_block_is_read_only_when_it_is_the_owner_office(tmp_path, entry):
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, entry])
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == ""


def test_1222_a_preamble_block_needs_both_a_street_and_a_number(tmp_path):
    no_phone = _preamble("Office\tExample Center\t100 Sample Avenue\tExampleton, ZZ 00000")
    no_street = _preamble("Office\tExample Medical Center\tPhone: 555-555-0103")
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, no_phone, no_street])
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == ""


def test_1222_an_owner_block_takes_its_sole_unlabelled_office_number(tmp_path):
    rows = _contact_rows(tmp_path, _owner_and_block(
        "100 Sample Avenue\tExampleton, ZZ 00000\t(555) 555-0103\tFax: (555) 555-0104"))
    assert rows["Office telephone:"] == "(555) 555-0103"
    assert rows["Office address:"] == "100 Sample AvenueExampleton, ZZ 00000"


def test_1222_an_owner_block_with_two_unlabelled_numbers_takes_neither(tmp_path):
    """WYNUCX 5-17: nothing says which of two unlabelled numbers is the
    office line, so neither is taken; the address is dev's."""
    rows = _contact_rows(tmp_path, _owner_and_block(
        "100 Sample Avenue\tExampleton, ZZ 00000\t(555) 555-0103\t"
        "(555) 555-0105 (clinical)\tFax: (555) 555-0104"))
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == "100 Sample AvenueExampleton, ZZ 00000"


def test_1222_an_owner_block_naming_no_workplace_takes_no_unlabelled_number(tmp_path):
    block = _entry("jdoe@example.edu\t100 Sample Avenue\tExampleton, ZZ 00000\t(555) 555-0103",
                   "D1", idx=7)
    rows = _contact_rows(tmp_path, [_a("Jane Doe\tjdoe@example.edu",
                                       {"name": "Jane Doe", "email": "jdoe@example.edu"}), block])
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == "100 Sample AvenueExampleton, ZZ 00000"


def test_1222_a_labelled_work_number_outranks_the_unlabelled_one(tmp_path):
    rows = _contact_rows(tmp_path, _owner_and_block(
        "100 Sample Avenue\tExampleton, ZZ 00000\t(555) 555-0105\tPhone: (555) 555-0103"))
    assert rows["Office telephone:"] == "(555) 555-0103"


_AFTER_ADDRESS = "100 Sample Avenue\tExampleton, ZZ 00000\t"


@pytest.mark.parametrize("tail, expected", [
    pytest.param("(555) 555-0103", "(555) 555-0103", id="bare"),
    pytest.param("\t(555) 555-0103", "(555) 555-0103", id="blank-line-before"),
    pytest.param("+44 20 7946 0958", "+44 20 7946 0958", id="international"),
    pytest.param("(555) 555-0103 (clinical)", "(555) 555-0103 (clinical)", id="qualified"),
    pytest.param("(555) 555-0103\tFax: (555) 555-0104", "(555) 555-0103", id="fax-after"),
    pytest.param("Fax: (555) 555-0104\t(555) 555-0103", "(555) 555-0103", id="fax-before"),
    pytest.param("Fax:\t(555) 555-0104\t(555) 555-0103", "(555) 555-0103",
                 id="fax-label-on-the-line-before"),
    pytest.param("(555) 555-0104 (f)\t(555) 555-0103", "(555) 555-0103", id="fax-qualifier"),
    pytest.param("(555) 555-0103\t(555) 555-0105", None, id="two-numbers"),
    pytest.param("(555) 555-0103\tRef 9555-555-0104", "(555) 555-0103",
                 id="digits-before-a-shape-are-not-a-number"),
    pytest.param("(555) 555-0103\tRef 555-555-01049", "(555) 555-0103",
                 id="digits-after-a-shape-are-not-a-number"),
    pytest.param("(555) 555-0103\tPhone: (555) 555-0105", None, id="a-labelled-number-counts"),
    pytest.param("Cell:\t(555) 555-0103", None, id="label-before-is-not-an-address"),
    pytest.param("Phone (555) 555-0103", None, id="not-alone-on-its-line"),
    pytest.param("(555) 555-0103 ext 5", None, id="extension"),
    pytest.param("NY 10021 212-555-0102", None, id="inside-a-city-line"),
    pytest.param("1999-2004", None, id="year-range"),
    pytest.param("2019 1234 5678", None, id="identifier-not-phone-shaped"),
    pytest.param("555-010", None, id="too-few-digits"),
    pytest.param("+44 20 1", None, id="international-too-few-digits"),
    pytest.param("ZZ\t00000-1234", None, id="zip-plus-four"),
])
def test_1222_sole_bare_number_in_takes_only_a_lone_number_after_the_address(tail, expected):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._sole_bare_number_in(_AFTER_ADDRESS + tail) == expected


def test_1222_a_lone_number_must_follow_a_line_with_a_digit():
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._sole_bare_number_in("Example Center\t(555) 555-0103") is None
    assert personal_data._sole_bare_number_in("(555) 555-0103") is None


_WORKPLACE = "Example Hospital\t100 Sample Avenue\tExampleton, ZZ 00000\t"


@pytest.mark.parametrize("text, fragments, expected", [
    pytest.param("Office\t100 Sample Avenue", [], 2, id="office-label"),
    pytest.param("Work:\t100 Sample Avenue", [], 2, id="work-label"),
    pytest.param("Business Address\t100 Sample Avenue", [], 2, id="business-label"),
    pytest.param("Department of Medicine\t100 Sample Avenue", [], 2, id="department-label"),
    pytest.param(_WORKPLACE + "(555) 555-0101", [], 1, id="workplace-word"),
    pytest.param("100 Sample Avenue\tExampleton, ZZ 00000\t(555) 555-0101", [], 0,
                 id="no-evidence"),
    pytest.param(_WORKPLACE + "(555) 555-0101 (O)", [], 1, id="o-qualifier"),
    pytest.param(_WORKPLACE + "(555) 555-0101 (office)", [], 2, id="office-qualifier"),
    pytest.param(_WORKPLACE + "(555) 555-0101 (555) 555-0102", [], 1,
                 id="an-area-code-is-no-qualifier"),
    pytest.param(_WORKPLACE + "(555) 555-0101\t(Main Campus)", [], 1,
                 id="a-qualifier-is-on-the-number-line"),
    pytest.param(_WORKPLACE + "(555) 555-0101 (clinical)", [], 1, id="clinical-qualifier"),
    pytest.param(_WORKPLACE + "(555) 555-0109 (f)", [], 1, id="fax-qualifier"),
    pytest.param("National Reference Center\t100 Sample Avenue", [], 1,
                 id="reference-in-a-name"),
    pytest.param("Assistant Professor\t" + _WORKPLACE, [], 1, id="owner-faculty-title"),
    pytest.param("Example Hospital\t100 Sample Dr. Suite 5\tExampleton, ZZ 00000", [], 1,
                 id="dr-in-a-street-name"),
    pytest.param("Example Hospital\tRm: 501\t(555) 555-0101", [], 1,
                 id="letter-ending-a-word-is-not-a-label"),
    pytest.param("Office of the Assistant Dean\t100 Sample Avenue", [], 2,
                 id="assistant-dean-office"),
    *[pytest.param(_WORKPLACE + tail, [], 0, id=tail.split("\t")[0].strip(":"))
      for tail in ("(555) 555-0102 (R)", "(555) 555-0102 (evenings)", "(555) 555-0102 (h)",
                   "H:\t(555) 555-0102", "Cell:\t(555) 555-0102", "Mob Tel: (555) 555-0102",
                   "Home\t(555) 555-0102", "Pager\t(555) 555-0102",
                   "Res.:\t(555) 555-0102", "Cel:\t(555) 555-0102", "Cellphone: (555) 555-0102",
                   "Cellular\t(555) 555-0102", "Mobile\t(555) 555-0102", "Beeper\t(555) 555-0102",
                   "Personal:\t(555) 555-0102", "Private line\t(555) 555-0102",
                   "(555) 555-0102 (c)", "(555) 555-0102 (m)", "C:\t(555) 555-0102",
                   "M:\t(555) 555-0102",
                   "Mentor: Dr. Jane Roe\t(555) 555-0199",
                   "Dr. Jane Doe\t(555) 555-0199", "Mr Pat Roe\t(555) 555-0199",
                   "Parents' Address:\t(555) 555-0199", "Wife: Jane Doe\t(555) 555-0199",
                   "Husband: Pat Roe", "Guardian: Pat Roe",
                   "Spouse: Pat Roe", "Emergency Contact: Pat Roe", "Next of kin: Pat Roe",
                   "Assistant: Pat Roe", "Referee: Pat Roe", "Reference: Pat Roe",
                   "References Dr. Pat Roe",
                   "NPI\t212-555-0102", "License No.:\t212 555 0102", "DEA\tAB1234567",
                   "UPIN\tA12345", "SSN\t000-00-0000", "Social Security\t000-00-0000",
                   "Passport\tX1234567", "Licence\t12345", "ECFMG\t0-000-000-0",
                   "Born 1970", "Permanent Address:")],
    pytest.param(_WORKPLACE + "(555) 555-0102", ["Spouse: Pat Roe"], 0, id="cut-role-fragment"),
    pytest.param(_WORKPLACE + "(555) 555-0102", ["Marital status: married"], 1,
                 id="cut-fragment-naming-no-one"),
])
def test_1222_office_evidence_of_a_block(text, fragments, expected):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._office_evidence_of(text, fragments) == expected


_ADDR = "100 Sample Avenue\tExampleton, ZZ 00000"
_ADDR_VALUE = "100 Sample Avenue\nExampleton, ZZ 00000"
_EMAIL = "jdoe@example.edu"


#: The second review's probes of round 3 (verify2), each with the result
#: origin/dev a58f81f0 gives for it, which this change must also give.
@pytest.mark.parametrize("text, hierarchy, email, expected", [
    pytest.param(f"{_ADDR}\t(555) 555-0102 (R)", "Personal Data", None, (None, None), id="R-qualifier"),
    pytest.param(f"{_ADDR}\t(555) 555-0101 (O)\t(555) 555-0102 (R)", "Personal Data", None,
                 (None, None), id="O-and-R"),
    pytest.param(f"{_ADDR}\tTel (R):\t(555) 555-0102", "Personal Data", None, (None, None),
                 id="Tel-(R)"),
    pytest.param(f"{_ADDR}\tR:\t(555) 555-0102", "Personal Data", None, (None, None), id="R:"),
    pytest.param(f"{_ADDR}\tWhatsApp:\t+1 555 555 0102", "Personal Data", None, (None, None),
                 id="whatsapp"),
    pytest.param(f"{_ADDR}\tEmergency Phone: (555) 555-0102", "Personal Data", None,
                 (None, None), id="emergency-phone"),
    pytest.param(f"{_ADDR}\tEmergency:\t(555) 555-0102", "Personal Data", None, (None, None),
                 id="emergency"),
    pytest.param(f"{_ADDR}\tEvenings:\t(555) 555-0102", "Personal Data", None, (None, None),
                 id="evenings"),
    pytest.param(f"{_ADDR}\tAfter hours:\t(555) 555-0102", "Personal Data", None, (None, None),
                 id="after-hours"),
    pytest.param(f"{_ADDR}\tLandline:\t(555) 555-0102", "Personal Data", None, (None, None),
                 id="landline"),
    pytest.param(f"{_ADDR}\t(555) 555-0102\tHome", "Personal Data", None, (None, None),
                 id="kind-after-the-number"),
    *[pytest.param(f"{_ADDR}\t{label}: Dr. Jane Roe\t(555) 555-0199", "Personal Data", None,
                   (None, None), id=label) for label in ("Mentor", "Supervisor", "Department Chair")],
    pytest.param(f"{_ADDR}\tWife: Jane Doe\t(555) 555-0199", "Personal Data", None, (None, None),
                 id="wife"),
    pytest.param(f"Parents' Address:\t{_ADDR}\t(555) 555-0102", "Personal Data", None,
                 (None, None), id="parents-address"),
    *[pytest.param(f"{label}\t{_ADDR}\t(555) 555-0102", "Personal Data", None, (None, None),
                   id=label) for label in ("Residential Address:", "Contact Address:", "Address")],
    pytest.param(f"{_ADDR}\t1-800-555-0102", "Personal Data", None, (None, None), id="toll-free"),
    pytest.param(f"{_ADDR}\t555-55-0102", "Personal Data", None, (None, None), id="ssn-shape"),
    pytest.param(f"{_ADDR}\tNPI\t212-555-0102", "Personal Data", None, (None, None), id="npi"),
    pytest.param(f"{_ADDR}\tNY 10021 212-555-0102", "Personal Data", None, (None, None),
                 id="number-on-a-zip-line"),
    pytest.param(f"{_ADDR}\tLicense No.:\t212 555 0102", "Personal Data", None, (None, None),
                 id="license-number"),
    pytest.param(f"{_ADDR}\t(555) 555-0102\tBorn 1970", "Personal Data", None, (None, None),
                 id="birth-line"),
    pytest.param(f"Dr. John Doe\t{_ADDR}\t(555) 555-0101\tDr. Jane Doe\t200 Other Street\t"
                 "Elsewhere, ZZ 00000\t(555) 555-0199", "Personal Data", None, (None, None),
                 id="two-people-no-role"),
    pytest.param(f"References available on request\t{_ADDR}\t(555) 555-0101", "Personal Data",
                 None, (None, None), id="references-line"),
    pytest.param(f"{_ADDR}\tTel: (555) 555-0101 (O), (555) 555-0102 (R)", "Personal Data", None,
                 (None, None), id="labelled-O-and-R"),
    pytest.param(f"{_EMAIL}\tClinical Reference Laboratory\t{_ADDR}\tPhone: (555) 555-0101", "X",
                 _EMAIL, ("(555) 555-0101", _ADDR_VALUE), id="email-reference-laboratory"),
    pytest.param(f"{_EMAIL}\tNational Reference Center for Prions\t{_ADDR}\tPhone: (555) 555-0101",
                 "X", _EMAIL, ("(555) 555-0101", _ADDR_VALUE), id="email-reference-center"),
    pytest.param(f"{_EMAIL}\tOffice of the Assistant Dean\t{_ADDR}\tPhone: (555) 555-0101", "X",
                 _EMAIL, ("(555) 555-0101", _ADDR_VALUE), id="email-assistant-dean-office"),
    pytest.param(f"{_EMAIL}\t{_ADDR}\t(555) 555-0102 (R)", "X", _EMAIL, (None, _ADDR_VALUE),
                 id="email-R-qualifier"),
    pytest.param(f"{_EMAIL}\t{_ADDR}\tTel (R):\t(555) 555-0102", "X", _EMAIL, (None, _ADDR_VALUE),
                 id="email-Tel-(R)"),
    pytest.param(f"{_EMAIL}\t{_ADDR}\tTel: (555) 555-0101 (O)\t(555) 555-0102 (R)", "X", _EMAIL,
                 ("(555) 555-0101", _ADDR_VALUE), id="email-O-and-R"),
    pytest.param(f"{_EMAIL}\t{_ADDR}\t(555) 555-0101", "X", _EMAIL, (None, _ADDR_VALUE),
                 id="email-bare-number-no-workplace"),
])
def test_1222_the_review_probes_give_dev_result(text, hierarchy, email, expected):
    from unified_pipeline.stage6.sections import personal_data
    entry = {"text": text, "taxonomy_code": "O" if email is None else "D1",
             "hierarchy": [hierarchy]}
    assert personal_data._work_contact_in_entries([entry], email) == expected


@pytest.mark.parametrize("earlier", [
    pytest.param("12 Elm Street\tExampleton, ZZ 00000\t(555) 555-0102", id="unlabelled"),
    pytest.param("Example Hospital\t12 Elm Street\tExampleton, ZZ 00000\t(555) 555-0102",
                 id="workplace-word-only"),
])
def test_1222_an_office_labelled_block_beats_an_earlier_one(tmp_path, earlier):
    """The review's ordering probe: the explicitly Office-labelled block
    wins, and nothing of the earlier block is taken."""
    office = _preamble("Office\t100 Sample Avenue\tExampleton, ZZ 00000\t(555) 555-0101")
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, _preamble(earlier), office])
    assert rows["Office telephone:"] == "(555) 555-0101"
    assert rows["Office address:"] == "100 Sample AvenueExampleton, ZZ 00000"


def test_1222_the_first_of_equal_preamble_blocks_wins(tmp_path):
    first, second = (_preamble(f"Example Center\t{n} Sample Avenue\tExampleton, ZZ 00000\t"
                               f"(555) 555-010{n}") for n in (1, 2))
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, first, second])
    assert rows["Office telephone:"] == "(555) 555-0101"


@pytest.mark.parametrize("text, expected", [
    pytest.param("Example Center\t100 Sample Avenue\nExampleton, ZZ 00000\nPhone: (555) 555-0101",
                 "(555) 555-0101", id="newline-separated-label"),
    pytest.param("Example Center\tPhone: 020 7946 0958 (R)", None, id="other-qualifier"),
    pytest.param("Example Center\tPhone: 020 7946 0958 (office)", "020 7946 0958",
                 id="office-qualifier"),
    pytest.param("Example Center\tEmergency Phone: (555) 555-0102", None, id="other-word-first"),
    pytest.param("Example Center\tOffice: 12 34", None, id="too-few-digits"),
])
def test_1222_work_labelled_number_in(text, expected):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._work_labelled_number_in(text) == expected


def test_1222_a_preamble_block_takes_only_a_work_labelled_number(tmp_path):
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, _preamble(
        f"Example Center\t{_ADDR}\tEmergency Phone: (555) 555-0102")])
    assert rows["Office telephone:"] == ""
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, _preamble(
        f"Example Center\t{_ADDR}\tOffice Phone: (555) 555-0101")])
    assert rows["Office telephone:"] == "(555) 555-0101"


@pytest.mark.parametrize("number_lines", [
    pytest.param("(555) 555-0102 (h)", id="(h)"),
    pytest.param("H:\t(555) 555-0102", id="H:"),
    pytest.param("Cell Phone:\t(555) 555-0102", id="cell-phone-label"),
    pytest.param("Fax Number:\t(555) 555-0102", id="fax-number-label"),
    pytest.param("2019 1234 5678", id="identifier"),
])
def test_1222_a_preamble_block_takes_no_other_kind_of_number(tmp_path, number_lines):
    """The first review's shapes: a home, cell or fax number, or an
    identifier, is no office number, and without one the preamble block is
    not read at all."""
    entry = _preamble(f"Example Center\t{_ADDR}\t{number_lines}")
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, entry])
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == ""


def test_1222_an_owner_block_takes_no_number_under_a_two_word_kind_label(tmp_path):
    rows = _contact_rows(tmp_path, _owner_and_block(
        "100 Sample Avenue\tExampleton, ZZ 00000\tMobile Phone\t(555) 555-0102"))
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == "100 Sample AvenueExampleton, ZZ 00000"


@pytest.mark.parametrize("label, withheld", [
    pytest.param("Current Address", True, id="current-address"),
    pytest.param("Permanent Address:", True, id="permanent-address"),
    pytest.param("Permanent Office Address:", False, id="permanent-office-address"),
    pytest.param("Permanent Address: Office Park", True, id="office-word-after-the-label"),
    pytest.param("Permanent resident", True, id="no-office-evidence"),
    pytest.param("Present Address:", True, id="present-address"),
    pytest.param("Mailing Address", True, id="mailing-address"),
    pytest.param("Address:", True, id="bare-address"),
    pytest.param("Mailing Address: Example Hospital", False, id="mailing-address-at-a-workplace"),
    pytest.param("Office Address:", False, id="office-address"),
])
def test_1222_a_current_or_permanent_address_block_is_withheld(tmp_path, label, withheld):
    """#1426's unlabelled home address and the permanent-address qualifier
    hold on the preamble anchor too, and a block saying nothing of an
    office gives nothing."""
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, _preamble(
        f"{label}\t12 Elm Street\tExampleton, ZZ 00000\t(555) 555-0102", code="D1")])
    assert (rows["Office telephone:"] == "") is withheld
    assert (rows["Office address:"] == "") is withheld


def test_1222_the_email_block_outranks_an_earlier_preamble_block(tmp_path):
    """dev's precedence holds: the block with the owner's work email wins
    over a preamble block that comes before it."""
    board = _preamble("Board member\tExample Society Office\t9 Other Road\tOthertown, ZZ 00000\t"
                      "(555) 555-0109", code="D1")
    owner, block = _owner_and_block("100 Sample Avenue\tExampleton, ZZ 00000")
    rows = _contact_rows(tmp_path, [owner, board, block])
    assert rows["Office address:"] == "100 Sample AvenueExampleton, ZZ 00000"
    assert rows["Office telephone:"] == ""


_THIRD_PARTY_LABELS = ("Administrative Assistant: Pat Roe", "Coordinator: Pat Roe",
                       "Emergency Contact: Pat Roe", "Spouse: Pat Roe", "Next of Kin: Pat Roe",
                       "Reference: Dr. Pat Roe", "Referee: Dr. Pat Roe")


@pytest.mark.parametrize("label", _THIRD_PARTY_LABELS)
def test_1222_an_owner_block_naming_another_person_takes_no_unlabelled_number(tmp_path, label):
    """The email anchor: no unlabelled number is taken from a block naming
    another person (the address is read as dev reads it)."""
    rows = _contact_rows(tmp_path, _owner_and_block(
        f"{_ADDR}\t{label}\t12 Elm Street\tExampleton, ZZ 00000\t(555) 555-0199"))
    assert rows["Office telephone:"] == ""


@pytest.mark.parametrize("label", _THIRD_PARTY_LABELS)
def test_1222_a_preamble_block_naming_another_person_is_not_read(tmp_path, label):
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, _preamble_office_block(extra=f"{label}\t")])
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == ""


@pytest.mark.parametrize("tail, fragments", [
    pytest.param("(555) 555-0103\tAssistant: Pat Roe\t(555) 555-0199", [],
                 id="role-after-the-owner-lines"),
    pytest.param("Phone: (555) 555-0199", ["Spouse: Pat Roe"], id="labelled-number-after-a-cut-role"),
])
def test_1222_a_preamble_block_naming_another_person_anywhere_is_not_read(tmp_path, tail, fragments):
    """The preamble anchor has no email to say the block is the owner's, so
    another person's role anywhere in it, or in a fragment the pii pass cut,
    keeps the whole block out (#1578)."""
    entry = _preamble(f"Example Center\t{_ADDR}\t{tail}")
    entry["_pii_fragments"] = fragments
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, entry])
    assert rows["Office telephone:"] == ""
    assert rows["Office address:"] == ""


@pytest.mark.parametrize("hierarchy, email", [
    pytest.param(["Personal Data"], "", id="preamble"),
    pytest.param(["Present Position"], "\tjdoe@example.edu", id="email"),
])
def test_1222_no_unlabelled_number_is_taken_after_a_cut_role_label(tmp_path, hierarchy, email):
    """The pii pass cuts "Spouse: Pat Roe" out of the text before the net
    runs, so the spouse's number would read as a bare office line."""
    entry = _entry(f"Example Center\t{_ADDR}\t(555) 555-0199{email}", "D1", idx=10)
    entry["hierarchy"] = hierarchy
    entry["_pii_fragments"] = ["Spouse: Pat Roe"]
    rows = _contact_rows(tmp_path, [_a("Jane Doe\tjdoe@example.edu",
                                       {"name": "Jane Doe", "email": "jdoe@example.edu"}, idx=4),
                                    entry])
    assert rows["Office telephone:"] == ""


def test_1222_a_cut_fragment_naming_no_one_leaves_the_bare_number(tmp_path):
    entry = _preamble(f"Example Center\t{_ADDR}\t(555) 555-0103", code="D1")
    entry["_pii_fragments"] = ["Marital status: married"]
    rows = _contact_rows(tmp_path, [_OWNER_NO_EMAIL, entry])
    assert rows["Office telephone:"] == "(555) 555-0103"


def test_1222_an_owner_faculty_title_is_not_another_person_role(tmp_path):
    rows = _contact_rows(tmp_path, _owner_and_block(
        f"Assistant Professor of Medicine\t{_ADDR}\t(555) 555-0103"))
    assert rows["Office telephone:"] == "(555) 555-0103"
    assert rows["Office address:"] == "100 Sample AvenueExampleton, ZZ 00000"


@pytest.mark.parametrize("lines, address", [
    ("100 Sample Avenue\tExample Bldg\tExampleton, ZZ 00000",
     "100 Sample Avenue\nExample Bldg\nExampleton, ZZ 00000"),
    ("100 Sample Avenue\tExample Bldg\tRoom 4\tExampleton, ZZ 00000", "100 Sample Avenue"),
])
def test_street_address_in_reads_at_most_two_lines_past_the_street(lines, address):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._street_address_in(lines) == address


def test_a_cell_label_after_another_number_does_not_make_this_one_a_cell(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Tel: 555-555-0101\t555-555-0102 (cell)", {"phone": "555-555-0101"}),
    ])
    assert rows["Office telephone:"] == "555-555-0101"
    assert rows["Cell phone:"] == ""


@pytest.mark.parametrize("text", [
    "Home: 9 Private Lane\tHome address: 10 Private Lane",
    "Home Office: 1 Sample Way",
    "Office: 1 Sample Way",
])
def test_home_and_office_parts_needs_a_home_and_a_work_label(text):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._home_and_office_parts(text) == []


def test_a_department_line_with_more_than_a_label_is_not_set_aside(tmp_path):
    """CTXOTY's shape: a department line that also holds URLs went
    nowhere when a record carried the department name."""
    rows = _contact_rows(tmp_path, [
        _a("WEBPAGES Department of Example Studies: https://example.edu/a https://example.edu/b",
           {"address": "Department of Example Studies"}, idx=1),
        _entry("2001-Present Professor, Department of Example Studies", "D1",
               {"title": "Professor", "department": "Department of Example Studies",
                "start_date": "2001", "end_date": "Present"}, idx=20),
    ])
    assert rows["Office address:"] == ""
    assert "https://example.edu/a" in _all_text(tmp_path / "out.docx")


def test_a_home_word_in_a_protected_fragment_does_not_route_an_office_part_number(tmp_path):
    """The fragments hold the whole entry's original text; once the number
    is routed by its own Office part, a 'home' in them is another part's."""
    entry = _a("Home: 9 Private Lane, Exampleton\tOffice: 1 Sample Way, Exampleton, 555-555-0101",
               {"phone": "555-555-0101"})
    entry["_pii_fragments"] = ["Home phone: 555-555-0199"]
    rows = _contact_rows(tmp_path, [entry])
    assert rows["Office telephone:"] == "555-555-0101"


@pytest.mark.parametrize("place", [
    "Example Hospital, Exampleton, New York",
    "Example Medical Center, Exampleton, Examplestan",
])
def test_an_address_set_aside_beside_a_phone_still_reaches_the_document(tmp_path, place):
    """A no-street address set aside as a department is left to the
    Appendix recovery; the phone on the same entry filling its row must not
    make the entry count as consumed, or the address renders nowhere."""
    rows = _contact_rows(tmp_path, [
        _a(f"{place}\tPhone: 212-555-0100", {"address": place, "phone": "212-555-0100"}),
    ])
    assert rows["Office telephone:"] == "212-555-0100"
    text = _all_text(tmp_path / "out.docx")
    assert text.count(place) == 1
    assert text.count("212-555-0100") == 1


@pytest.mark.parametrize("lines, address", [
    ("100 Sample Avenue\tExample Bldg\tExampleton 00000",
     "100 Sample Avenue\nExample Bldg\nExampleton 00000"),
    ("100 Sample Avenue\tExampleton\tExample Bldg 00000-1234",
     "100 Sample Avenue\nExampleton\nExample Bldg 00000-1234"),
])
def test_street_address_in_takes_a_city_line_known_only_by_its_zip(lines, address):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._street_address_in(lines) == address


@pytest.mark.parametrize("text, expected", [
    ("primary department: department of example studies", True),
    ("department: department of example studies", True),
    ("our primary department: department of example studies", False),
])
def test_holds_only_a_label_and_allows_a_label_of_at_most_two_words(text, expected):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._holds_only_a_label_and("department of example studies", text) is expected


def test_an_address_left_for_recovery_beside_an_orcid_still_reaches_the_document(tmp_path):
    rows = _contact_rows(tmp_path, [
        _a("Example Institute, Exampleton, Examplestan\tORCID: 0000-0002-1825-0097",
           {"address": "Example Institute, Exampleton, Examplestan", "orcid": "0000-0002-1825-0097"}),
    ])
    assert rows["Office address:"] == ""
    assert "Example Institute, Exampleton, Examplestan" in _all_text(tmp_path / "out.docx")


@pytest.mark.parametrize("text, names, expected", [
    ("Example Institute\tPhone: 555-0100\tExample Unit", ["EXAMPLE INSTITUTE"], "Example Institute"),
    ("Example Institute\tExample Unit", ["Example Institute", "Example Unit"],
     "Example Institute\nExample Unit"),
    ("Phone: 555-0100", ["Example Institute"], "Example Institute"),
])
def test_lines_naming_keeps_only_the_lines_that_hold_a_name(text, names, expected):
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._lines_naming(text, names) == expected


def test_two_a_entries_with_the_same_orcid_make_one_profile(tmp_path):
    """The second A entry's iD is matched against the first one's profile,
    not only against S0 entries; a later stage-6 dedup would otherwise be
    the only thing keeping it off the page twice."""
    gen = WCMTemplateGenerator(verbose=False)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    ip.write_text(json.dumps({"document_uid": "TESTPD", "entries": [
        _a("Phone: 555-555-0101\tID 0000-0002-1825-0097",
           {"phone": "555-555-0101", "orcid": "0000-0002-1825-0097"}, idx=0),
        _a("Email: jdoe@example.edu\tID 0000-0002-1825-0097",
           {"email": "jdoe@example.edu", "orcid": "https://orcid.org/0000-0002-1825-0097"}, idx=1),
    ]}))
    gen.generate(str(ip), str(op), research_summary_path=None)
    assert len(gen._a_researcher_profiles) == 1


def test_street_address_in_stops_at_the_first_city_line():
    from unified_pipeline.stage6.sections import personal_data
    assert personal_data._street_address_in(
        "100 Sample Avenue\tExampleton, ZZ 00000\tOtherton, ZZ 00001") == "100 Sample Avenue\nExampleton, ZZ 00000"


def test_a_number_too_short_to_pair_routes_by_the_whole_text():
    from unified_pipeline.stage6.sections import personal_data
    text = "home: 9 private lane 555-0112\toffice: 1 sample way"
    assert personal_data._phone_text_for_routing("12", text) is text


# --------------------------------------------------------------------------
# #1431 (NDMRSO ZEIGYO 1, REOYVH 0): a running title in cells, and the CV's
# own date that stage 3b moved from T to A, are not recovered orphans
# --------------------------------------------------------------------------

_CV_DATE_REASONING = ("[T-validation reclassified from T] Dated fragment likely "
                      "corresponds to CV date/preparation date.")


def test_running_title_and_cv_date_are_not_recovered(tmp_path):
    title = "Example School of Medicine\tStandardized Curriculum Vitae\tJane Q. Sample, MD"
    cv_date = dict(_a("April 2020", idx=1), classification_reasoning=_CV_DATE_REASONING)
    keeper = _a("Foreign Languages: Spanish, French", idx=2)
    items = _list_item_texts_after(tmp_path, [_a(title, idx=0), cv_date, keeper], _SAMPLE_OWNER)
    assert "Foreign Languages: Spanish, French" in items
    assert not any("Curriculum Vitae" in item or item == "April 2020" for item in items)


def test_month_year_a_orphan_without_the_cv_date_verdict_is_recovered(tmp_path):
    plain = dict(_a("April 2020"), classification_reasoning="[T-validation reclassified from T] Date stamp.")
    assert "April 2020" in _list_item_texts_after(tmp_path, [plain], _SAMPLE_OWNER)


def test_date_of_preparation_line_is_answered_by_the_form_field(tmp_path):
    """#2194 item 45: stage 6 fills the form's "Date of preparation" with the
    render date, so the source's own line is not a recovered orphan. Stage 3b's
    wording does not name a date stamp here, so the text alone decides."""
    line = dict(_a("Date of Preparation: May 3rd, 2031", idx=0), classification_reasoning=(
        "[T-validation reclassified from T] Date of preparation is administrative personal data."))
    keeper = _a("Foreign Languages: Spanish, French", idx=1)
    items = _list_item_texts_after(tmp_path, [line, keeper], _SAMPLE_OWNER)
    assert "Foreign Languages: Spanish, French" in items
    assert line["text"] not in items


def test_date_of_preparation_line_with_other_content_is_recovered(tmp_path):
    fused = "Date of Preparation: May 3rd, 2031 Citizenship: Examplia"
    assert fused in _list_item_texts_after(tmp_path, [_a(fused)], _SAMPLE_OWNER)


def test_labelled_email_already_in_personal_data_is_not_recovered(tmp_path):
    """X6 UXBHHF 47: a running footer repeats the work email that Personal Data
    already renders in its own cell, so the whole line is never on the page."""
    contact = _a("Jane Sample 1 Example Way Exampleton, ZZ 00000 Ph (w): 555-0100 jsample@example.edu",
                 {"name": "Jane Sample", "email": "jsample@example.edu", "phone_work": "555-0100"}, idx=0)
    footer = _a("Email: jsample@example.edu",
                {"email": "jsample@example.edu", "institutional_email": "jsample@example.edu"}, idx=47)
    items = _list_item_texts_after(tmp_path, [contact, footer], _SAMPLE_OWNER)
    assert "Email: jsample@example.edu" not in items


def test_labelled_email_the_page_does_not_show_is_still_recovered(tmp_path):
    contact = _a("Jane Sample 1 Example Way Exampleton, ZZ 00000 Ph (w): 555-0100 jsample@example.edu",
                 {"name": "Jane Sample", "email": "jsample@example.edu", "phone_work": "555-0100"}, idx=0)
    footer = _a("Email: jq.other@example.org",
                {"email": "jq.other@example.org", "institutional_email": "jq.other@example.org"}, idx=47)
    items = _list_item_texts_after(tmp_path, [contact, footer], _SAMPLE_OWNER)
    assert "Email: jq.other@example.org" in items


# --------------------------------------------------------------------------
# #1556 b: every record of a multi-record contact entry
# --------------------------------------------------------------------------

_RECORDS_KEY = "stage4_records"


def _multi_record_a(text, records, idx=0):
    """An A entry as stage 4 writes one with several records: every record
    under `_RECORDS_KEY`, the last one also the entry's own fields."""
    return _a(text, {**records[-1], _RECORDS_KEY: records}, idx=idx)


_TWO_LINE_CONTACT = _multi_record_a(
    "Tel: 555-0101 Cell: 555-0102\tFax: 555-0103\t"
    "E-mail: alpha@example.edu Email: beta@example.org",
    [{"phone": "555-0101", "email": "alpha@example.edu"},
     {"phone": "555-0102", "email": "beta@example.org"}])


def test_1556b_every_record_of_a_contact_entry_fills_its_row(tmp_path):
    """OIEPQD TVQZIP 22: the entry's own fields are its LAST record, so the
    office number and the first email rendered nowhere."""
    rows = _contact_rows(tmp_path, [_TWO_LINE_CONTACT])
    assert rows["Office telephone:"] == "555-0101"
    assert rows["Cell phone:"] == "555-0102"
    assert rows["Work email:"] == "alpha@example.edu"


def test_1556b_a_record_value_no_row_takes_reaches_the_appendix_once(tmp_path):
    """The second email has no row left, and no row takes a fax: both go to
    the Appendix, and nothing a row already shows is printed again."""
    text = _render(tmp_path, [_TWO_LINE_CONTACT])
    assert text.count("beta@example.org") == 1
    assert text.count("Fax: 555-0103") == 1
    assert text.count("555-0101") == 1
    assert text.count("alpha@example.edu") == 1


def test_1556b_a_value_two_records_share_is_recovered_once(tmp_path):
    entry = _multi_record_a(
        "Email: alpha@example.edu\tEmail: beta@example.org\tEmail: beta@example.org",
        [{"email": "alpha@example.edu"}, {"email": "beta@example.org"},
         {"email": "beta@example.org"}])
    text = _render(tmp_path, [entry])
    assert text.count("beta@example.org") == 1


def test_1556b_every_address_record_is_placed(tmp_path):
    """OIEPQD TVQZIP 17: two addresses, one Office address row. The first
    record's address fills it and the other reaches the Appendix."""
    entry = _multi_record_a(
        "Lab Address Clinic Address\t1 Sample Way, Exampleton, ZZ 00000\t"
        "2 Other Road, Exampleton, ZZ 00000",
        [{"address": "1 Sample Way, Exampleton, ZZ 00000"},
         {"address": "2 Other Road, Exampleton, ZZ 00000"}])
    rows = _contact_rows(tmp_path, [entry])
    assert "1 Sample Way" in rows["Office address:"]
    assert _all_text(tmp_path / "out.docx").count("2 Other Road") == 1


@pytest.mark.parametrize("text, records, home_value", [
    ("Home: 9 Hidden Lane, Exampleton, ZZ 00000\tOffice: 1 Sample Way, Exampleton, ZZ 00000",
     [{"address": "9 Hidden Lane, Exampleton, ZZ 00000"},
      {"address": "1 Sample Way, Exampleton, ZZ 00000"}], "9 Hidden Lane"),
    ("Home phone: 555-0199\tOffice phone: 555-0100",
     [{"phone": "555-0199"}, {"phone": "555-0100"}], "555-0199"),
    ("Tel: 555-0100\tFax (h): 555-0198",
     [{"phone": "555-0100"}, {"phone": "555-0100"}], "555-0198"),
    ("Tel: 555-0100\tResidence fax: 555-0197",
     [{"phone": "555-0100"}, {"phone": "555-0100"}], "555-0197"),
])
def test_1556b_a_home_record_is_still_withheld(tmp_path, text, records, home_value):
    """#821: routing every record must not surface a home address or
    number, in a row or in the Appendix."""
    _render(tmp_path, [_multi_record_a(text, records)])
    assert home_value not in _all_text(tmp_path / "out.docx")


def _withheld_after(tmp_path, entries) -> list:
    """The withheld list a render of `entries` leaves on its generator."""
    gen = WCMTemplateGenerator(verbose=False)
    gen._reconsider_appendix_entries = lambda: None
    ip, op = tmp_path / "in.json", tmp_path / "out.docx"
    ip.write_text(json.dumps({"document_uid": "TESTPD", "entries": entries}))
    gen.generate(str(ip), str(op), research_summary_path=None)
    return gen._pii_result.withheld


def test_1556b_a_birthplace_record_is_recorded_withheld_once(tmp_path):
    """Finding the values no row takes routes each record a second time; that
    pass must not record the birthplace on the withheld list again."""
    entry = _multi_record_a(
        "Born 1970\tSampleville, QQ\tE-mail: alpha@example.edu",
        [{"address": "Sampleville, QQ"}, {"email": "alpha@example.edu"}])
    withheld = _withheld_after(tmp_path, [entry])
    assert [item.category for item in withheld].count(CAT_PLACE_OF_BIRTH) == 1


def test_1556b_a_record_value_cut_from_a_protected_fragment_fills_no_row(tmp_path):
    """Only the entry's own fields pass through the pii pass's field checks;
    an earlier record's value is held back by its provenance alone."""
    entry = _multi_record_a(
        "Place of Birth: Sampleville, QQ 11111\tOffice: 1 Sample Way, Exampleton, ZZ 00000",
        [{"address": "Sampleville, QQ 11111"},
         {"address": "1 Sample Way, Exampleton, ZZ 00000"}])
    rows = _contact_rows(tmp_path, [entry])
    assert "1 Sample Way" in rows["Office address:"]
    assert "Sampleville" not in _all_text(tmp_path / "out.docx")


def test_1556b_the_entry_own_fields_stand_for_its_last_record(tmp_path):
    """A value written to the entry's own fields after stage 4 kept its
    records is read: those fields are the last record."""
    entry = _a("Tel: 555-0101\tMobile: 555-0102",
               {"phone": "555-0101", "cell_phone": "555-0102",
                _RECORDS_KEY: [{"phone": "555-0101"}, {"phone": "555-0101"}]})
    rows = _contact_rows(tmp_path, [entry])
    assert rows["Cell phone:"] == "555-0102"


def test_1556b_a_single_record_entry_keeps_its_fax_out_of_the_appendix(tmp_path):
    """The Appendix takes a fax only from a multi-record entry; a one-record
    entry renders as it did before #1556 b."""
    text = _render(tmp_path, [_a("Tel: 555-0101\tFax: 555-0103", {"phone": "555-0101"})])
    assert "555-0103" not in text


# --------------------------------------------------------------------------
# #1578: a third party's contact block never fills the owner's rows
# --------------------------------------------------------------------------

_STAFF_BLOCK = _a("Division Executive Assistant\tRiley Example-Other\tFax: 555-0177\t"
                  "Email: rother@example.edu",
                  {"name": "Riley Example-Other", "email": "rother@example.edu",
                   "phone": "555-0177 (Fax)"}, idx=17)
_OWNER_EMAIL = _a("jsample@example.edu", {"email": "jsample@example.edu"}, idx=25)


def test_1578_a_staff_contact_block_does_not_fill_the_owner_work_email(tmp_path):
    """YUYVIG DYLJXC 17/25: an assistant's block ahead of the owner's own
    unnamed email line filled Work email, first-wins. The owner's email
    fills it now, and the assistant's block goes to the Appendix."""
    rows = _contact_rows(tmp_path, [_STAFF_BLOCK, _OWNER_EMAIL], _SAMPLE_OWNER)
    assert rows["Work email:"] == "jsample@example.edu"
    assert not any("rother@example.edu" in value or "555-0177" in value
                   for value in rows.values())
    assert _all_text(tmp_path / "out.docx").count("rother@example.edu") == 1


def test_1578_a_staff_block_is_not_the_owner_email_when_the_owner_gives_none(tmp_path):
    """Neither the entry-text fallback nor the all-entries scan may take the
    third party's address when no other email exists."""
    rows = _contact_rows(tmp_path, [_STAFF_BLOCK], _SAMPLE_OWNER)
    assert rows["Work email:"] == ""


def test_1578_a_staff_record_of_a_multi_record_entry_reaches_the_appendix(tmp_path):
    entry = _multi_record_a(
        "Program Assistant: Riley Other, rother@example.edu\tEmail: jsample@example.edu",
        [{"name": "Riley Other", "email": "rother@example.edu"},
         {"name": None, "email": "jsample@example.edu"}])
    rows = _contact_rows(tmp_path, [entry], _SAMPLE_OWNER)
    assert rows["Work email:"] == "jsample@example.edu"
    assert _all_text(tmp_path / "out.docx").count("rother@example.edu") == 1


@pytest.mark.parametrize("entry, cv_owner", [
    # The owner's own block, named for an endowed chair (QZWBKQ's shape):
    # another person's name and no staff label. This is why a stage-4 name
    # alone does not make a block a third party's, and why no doctor lint
    # keys on the name alone (#1578).
    (_a("Riley Other Professor, Division of Examples\tEmail: jsample@example.edu",
        {"name": "Riley Other", "email": "jsample@example.edu"}), _SAMPLE_OWNER),
    # A faculty rank that starts with a staff word is the owner's own title.
    (_a("Assistant Professor of Examples\tRiley Other Scholar\tEmail: jsample@example.edu",
        {"name": "Riley Other Scholar", "email": "jsample@example.edu"}), _SAMPLE_OWNER),
    # The block names the owner.
    (_a("Jane Sample, Program Coordinator\tEmail: jsample@example.edu",
        {"name": "Jane Sample", "email": "jsample@example.edu"}), _SAMPLE_OWNER),
    # The block names the owner by a compound surname's other word, which
    # stage 4's last_name lacks.
    (_a("Program Coordinator\tJ. Roe\tEmail: jsample@example.edu",
        {"name": "J. Roe", "email": "jsample@example.edu"}),
     {"first_name": "Jane", "last_name": "Sample", "full_name": "Jane Roe Sample"}),
    # No owner name known: nothing is judged a third party's.
    (_a("Program Assistant\tRiley Other\tEmail: jsample@example.edu",
        {"name": "Riley Other", "email": "jsample@example.edu"}), None),
])
def test_1578_an_owner_block_still_fills_work_email(tmp_path, entry, cv_owner):
    rows = _contact_rows(tmp_path, [entry], cv_owner)
    assert rows["Work email:"] == "jsample@example.edu"
