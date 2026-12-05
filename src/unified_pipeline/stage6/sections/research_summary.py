"""Section M1: the research summary (#398).

Placed under the RESEARCH ACTIVITIES heading. A CV with its own M1 entries
keeps them: stage 4.5 makes no LLM call and marks the artifact
`generation_method == "existing_content"`, and this writer renders every M1
entry stage 6 was given, verbatim, one paragraph each, in CV order (Paul,
2026-12-04). It renders the entries rather than the artifact's joined text so
the owner's words pass through stage 6's PII deny pass like every other entry,
and so each entry gets its own row receipt (#534). Only a CV with no M1 text
gets a synthesized summary: one paragraph, written as a tracked insertion
attributed to "LLM Research Summary", so nothing generated is ever
indistinguishable from the author's own words. The verbatim case is written as
plain text: labelling the owner's prose as machine-written invites a reviewer to
delete it (#1939).

A paragraph cannot be appended: `add_paragraph` puts it at the end of the
document, so it is created there and then moved into the body element list
after the heading, with a blank paragraph inserted first to keep the spacing the
template uses elsewhere. If the heading is not in the body list -- it can be
inside a table or a content control -- the writer returns rather than guessing a
position.

The RETURN VALUE is load-bearing. Under a 50-character floor (over the whole
text it would write), or with no stage-4.5 output at all, the section renders
nothing; before #317 the M1 entries
that would have fed a summary were dropped on that path, so C0ZGFW lost its
research content entirely. `generate` now uses the False return to route those
entries to the appendix instead. `tests/test_m1_appendix_fallback.py` pins each
of the three False cases, and `tests/test_stage6_import_surface.py` pins the
name on the class surface; the mixin keeps it resolving through the MRO, which
is what that guard checks.

The floor is 50 characters rather than a word count because the failure it
catches is a stub -- an empty string, a header echo, a refusal -- not a short
but real summary.
"""
import logging
from collections.abc import Mapping, Sequence

try:
    from docx.shared import Pt
except ImportError as exc:
    raise ImportError(
        "python-docx is required for stage 6. Install with: pip install python-docx lxml"
    ) from exc

logger = logging.getLogger(__name__)

# Stage 4.5's `generation_method` when its summary IS the CV's own M1 text,
# joined verbatim (stage_4_5_research_summary.py); any other method paraphrases.
# Duplicated rather than imported: stage 6 reads the stage 4.5 artifact as its contract.
# Also read by stage_6_word_template.py's Appendix routing (`_summary_paraphrases_m1`).
_SUMMARY_METHOD_VERBATIM_M1 = "existing_content"

# Under this many characters the text is a stub (an empty string, a header
# echo, a refusal), not a summary, and the section renders nothing.
SUMMARY_MIN_CHARS = 50

# The tracked-change author of a generated summary (#1939).
GENERATED_SUMMARY_AUTHOR = "LLM Research Summary"


def summary_paragraphs(summary_info: Mapping[str, object],
                       m1_entries: Sequence[Mapping[str, object]]) -> list[tuple[str, Mapping[str, object] | None]]:
    """The (text, source entry) paragraphs the section writes: for a verbatim
    summary, each M1 entry with text, in the order given; otherwise the one
    generated summary, with no source entry."""
    if summary_info.get('generation_method') == _SUMMARY_METHOD_VERBATIM_M1:
        return [(text, entry) for entry in m1_entries
                if (text := str(entry.get('text') or '').strip())]
    return [(str(summary_info.get('text') or '').strip(), None)]


class ResearchSummarySection:
    """Section M1 writers, mixed into `WCMTemplateGenerator`."""

    def _fill_research_summary(self, research_summary_data: dict | None,
                               m1_entries: Sequence[Mapping[str, object]] = ()) -> bool:
        """Fill the Research Activities section from Stage 4.5 output.

        Args:
            research_summary_data: Stage 4.5 standalone output containing:
                - research_summary.text: The generated summary
                - research_summary.generation_method: "existing_content" (the CV has M1
                  text: *m1_entries* render verbatim) or "llm_generated";
                  "skipped_empty_context" and "refused_by_model" carry empty text (#1224),
                  and so do "llm_call_failed" (#1174) and "non_prose_reply" (#1582)
                - research_summary.word_count: Word count of summary
            m1_entries: the M1 entries stage 6 was given, after its PII pass and dedup.

        Returns:
            True if a summary paragraph was rendered, False otherwise. Callers use
            this to route M1 entries to the appendix when the summary is absent
            (#317) instead of dropping them.
        """
        if not research_summary_data:
            if self.verbose:
                logger.warning("Skipping Research Summary section (no Stage 4.5 output)")
            return False

        summary_info = research_summary_data.get('research_summary', {})
        paragraphs = summary_paragraphs(summary_info, m1_entries)
        if len('\n'.join(text for text, _entry in paragraphs)) < SUMMARY_MIN_CHARS:
            if self.verbose:
                logger.warning("Skipping Research Summary section (no substantive content)")
            return False

        generation_method = summary_info.get('generation_method', 'unknown')
        if self.verbose:
            word_count = summary_info.get('word_count', len(summary_info.get('text', '').split()))
            logger.info("Filling Research Summary (%s words, %s)...", word_count, generation_method)

        # Find RESEARCH ACTIVITIES section (M1) to insert under. The finder
        # lowercases both sides, so casing of the needle carries no information.
        activities_idx = self._find_header_paragraph("RESEARCH ACTIVITIES")
        if activities_idx is None:
            if self.verbose:
                logger.warning("  Warning: Could not find 'RESEARCH ACTIVITIES' section")
            return False

        body = self.doc.element.body
        try:
            insert_idx = list(body).index(self.doc.paragraphs[activities_idx]._element) + 1  # AFTER header
        except ValueError:
            return False

        # Add blank line after RESEARCH ACTIVITIES header
        blank_para = self.doc.add_paragraph()
        blank_para.paragraph_format.space_after = Pt(6)
        body.insert(insert_idx, blank_para._element)

        # No new header: the paragraphs go under the existing RESEARCH ACTIVITIES, in order.
        for offset, (text, entry) in enumerate(paragraphs, start=1):
            self._write_summary_paragraph(text, entry, insert_idx + offset)
        return True

    def _write_summary_paragraph(self, text: str, entry: Mapping[str, object] | None, body_idx: int) -> None:
        """Write one summary paragraph at *body_idx* of the body element list.
        The owner's own M1 text (*entry* given) is plain text with that entry's
        row receipt; a generated summary is a tracked insertion, since it is not
        from the original CV."""
        para = self.doc.add_paragraph()
        if entry is not None:
            self._add_plain_run(para, text)
            self._row_receipts.wrote(para._p, entry)
        else:
            self._add_track_change_insertion(para, text, author=GENERATED_SUMMARY_AUTHOR)
        para.paragraph_format.space_after = Pt(12)
        self.doc.element.body.insert(body_idx, para._element)
        self.stats['entries_inserted'] += 1
