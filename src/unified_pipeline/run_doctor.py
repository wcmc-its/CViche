"""Cross-stage run doctor: offline lints over one run's stage artifacts.

Each lint encodes an observed production failure class (run 89HQVQ lost 7 of
8 grants across several of them at once). The doctor reads the artifacts a
run leaves in the standard outputs layout (stage_*/<uid>*_*.json plus the
source and stage-6 WCM docx), applies pure structural checks — no LLM calls,
no network — and reports findings ranked ERROR/WARN/INFO.

Lints, ranked by the severity of the failure class they catch:

1. segmentation           coverage / lost lines / mega-entries / dups via the
                          segmentation_regression metrics (8 grants fused
                          into one table-cell entry); its sibling
                          `table_lost` scopes the same coverage to each
                          source table (web207's lost personal-data table)
                          and each body content control (RSFOYB's lost
                          889-paragraph control, #1656)
2. missed_headers         ALL-CAPS header-like source lines (bold, or styled
                          as a Heading) absent from the 1a hierarchy AND
                          every entry hierarchy path ('PROFESSIONAL
                          EXPERIENCE' demoted to content); a Heading-styled
                          line that is not ALL-CAPS is not a candidate; a
                          line of the Personal Data block (CV title,
                          employer) is not a header
3. bucket_status          grant status vs the funding subsection the grant
                          actually rendered under in the stage-6 document
                          (the #214 rebucketing rules)
4. under_extraction       big multi-record entries with very low stage-4
                          extraction coverage (14.9%-coverage mega-entry);
                          lines a tracked-deleted sub-point offers are not
                          counted (#1205)
5. classified_unrendered  3b taxonomy codes none of whose entries surface in
                          the stage-6 output document (text or tables)
5a. stage3b_fallback_ratio a hard-fail gate (see the bottom of this list): a
                          large share of stage 3b's classification batches
                          failed, or entries fell back to a default code --
                          recorded as NUMBERS in meta.stats, invisible to
                          pipeline_errors_present's error-string scan (#810:
                          a partial Bedrock outage defaulted 510 of 1019
                          entries and scored 91 GREEN, doctor WARN only)
6. output_hygiene         bracketed taxonomy-code leaks ('• [M2A]'), appendix
                          size (moved to the `metrics` block, #816),
                          boilerplate rendered in the appendix
7. dead_sections          substantive source sections whose name-matched WCM
                          output section is empty
8. unrendered_records     record lines of a fused multi-record stage-4 entry
                          definitively absent from the stage-6 output — the
                          structured-fields-only render paths drop the
                          unextracted remainder with no bullet fallback (#221);
                          a line a tracked-deleted sub-point offers is
                          delivered for review, not absent (#1205)
9. enrichment_failures    stage-5 PubMed enrichment lookups that failed, so
                          those citations degrade to CV-extracted fields (#222)
10. stage6_render_warnings stage 6's own post-generation self-check findings,
                          re-emitted from the render-warnings sidecar — they
                          used to die in the pod log (#228)
11. dedup_drops           stage-6 dedup decisions whose dropped text is not
                          near-fully contained in the kept entry — at loose
                          thresholds these are distinct records lost, not
                          duplicates (#227: 7 of 8 drops on 2Q1_ZQ were real);
                          or that names a month, day, part or numeral the
                          kept entry lacks (#666, EBYSBC E4); plus an INFO
                          finding for a fully-covered drop whose extracted
                          name differs from the kept entry's by a rank word
                          or is on the page as no cell of its own (#666)
12. pipe_leaks            raw ' | '-delimited source lines rendered as output
                          paragraphs — verbatim-fallback formatting reaching
                          the faculty-facing document (#208 costs) — and
                          numbered items fusing two citations, not one
                          abstract listing the meetings it was presented at
13. table_shape           honors-table rows that are mis-shaped: citation
                          blobs in the name cell, empty date column with a
                          year in the name, state-abbrev organizations,
                          an organization cut out of the name (#229) --
                          the malformed-row count moved to the `metrics`
                          block (#816); that finding stays INFO. With stage
                          4, also one award rendered as several rows: WARN
14. duplicate_passages    stretches of 3+ CONSECUTIVE rendered blocks that
                          appear twice in the output document — one record
                          reaching the faculty-facing docx more than once
                          (#439: C0ZGFW rendered whole teaching records twice)
14a. duplicate_records     a single enumerated paragraph block whose
                          normalized body repeats at a different list
                          position within the same output section — the
                          ONE-block shape duplicate_passages cannot see by
                          construction (#446); with stage 5d, also two
                          entries naming one article (title, PMID, DOI) or
                          one grant across M2A/M2B/M2C, rendered twice at
                          any distance (EBYSBC E16/E28). Two source entries
                          that each state the record are the CV listing it
                          twice: INFO, not WARN (#1585)
14b. invented_records     a rendered stage-4 record built entirely from the
                          WCM template's own field labels rather than real
                          content (the F2 board-certification header row
                          rendered as a certification), plus an F1 entry
                          whose source text is a known template instruction
                          rather than a real licence — the failure class
                          #959 fixed one instance of, generalized to every
                          taxonomy code (A5IZ6Q, #829)
14c. wrong_start_date     a stage-4 entry whose schema declares both dates,
                          `end_date` empty, and whose text carries exactly one
                          closed year range -- it renders "<start>-Present"
                          (FSMB "2025-2026" extracted as start_date=2026);
                          report-only, the value is not repaired (#729)

14d. date_only_lines      body paragraphs (outside the Appendix, never table
                          cells) whose whole text is a date -- a record's date
                          column split from its payload and rendered as its
                          own bullet (#259: ZXVGAC, 28 under EDUCATIONAL
                          CONTRIBUTIONS); WARN at a corpus-derived count

14e. stage3b_second_pass_error a stage-3b second pass (t_validation,
                          fragment_reconnection) recorded `error` in
                          meta.stats: it failed and left its entries
                          unchanged; WARN, the run completes (#818), and
                          never also pipeline_errors_present (#745)

14f. offschema_fields     a stage-4 value under a key that is in neither
                          field schema, not rendered for its code, not
                          stage-4 bookkeeping, and not a record list fan-out
                          splits -- no renderer reads it, so it never reaches
                          the document (TXTATQ's `organization_2`: 6
                          memberships). With the docx, a fact its record's
                          own line shows is dropped, and dates on single-date
                          codes (H, R) and Personal Data values are judged
                          too; WARN for whole records (counted per list item)
                          and for a fact the document lost, INFO otherwise
                          -- a fact a tracked-deleted sub-point offers is
                          INFO with that note (#817, #1245, #1205)

14g. implausible_year     a stage-4 date-named field whose year is below
                          1930 (or 10 years before the owner's earliest
                          degree) and that the entry's text never writes --
                          a two-digit year given the wrong century (YOXXOH's
                          talks from the 2000s rendered in the 1900s); WARN.
                          Also a year after 2100: INFO when the source has
                          the typo, WARN when it does not. A year a stage-5
                          formatter replaced (stage 5d) is not judged, nor
                          one the rendered docx never prints (an mm/yy
                          duration hides the century, #1585)

14h. stage4_group_failures a stage-4 taxonomy group's extraction call failed
                          (invalid reply, timeout, provider error such as a
                          content filter): its entries were written empty and
                          the recovery pass retried them, so the failure hides
                          in the artifact -- `extraction_error` on the entries
                          and `stats.failed_batches`, never an `error` key.
                          WARN: it caps the quality score at 84, one point
                          under GREEN, not into the RED band (#1174)

14i. python_repr_in_output a Python dict or list repr rendered as document text
                          (`<year>-{'start_date': ..., 'end_date': ...}`):
                          a structured field was `str()`-ed into a cell
                          instead of formatted (#1233); WARN on any hit

14j. llm_refusal_in_output language-model refusal or request-for-input text
                          rendered as document text ("I don't have access to
                          specific CV details ..."): stage 4.5 summarised an
                          empty CV context and the reply was delivered (#1224);
                          WARN on any hit

14l. llm_fallback_served  a call the content filter blocked on the primary
                          model and the fallback model answered (#1207): it
                          succeeded, so nothing records an error; stage 4
                          stamps the entries of the taxonomy group and stage
                          4.5 lists the calls, and each finding names the
                          section; with --prompt-logs, the other stages'
                          calls are counted per stage from the prompt logs. WARN; it does not cap the quality score,
                          since the call succeeded (#1174, 2026-10-05)

14m. stage_failure_recorded a stage the driver recorded as failed in
                          `stage_errors/<uid>_stage_errors.json` (#745), such
                          as stage 4.5 raising so the research summary is
                          missing: the quality score reads that record for its
                          cap-40 gate and the doctor never did. ERROR for a
                          fatal record, WARN for a non-fatal one, which the
                          web driver writes when stage 4.5 raises (#1174)

14n. owner_missing_from_citation a publication whose source credits the CV
                          owner (stage 4's authors, the source text, or a
                          co-presented talk) and whose own rendered
                          bibliography line does not name them: stage 5d's
                          "first 6 authors, et al." cut where the #1292
                          restore declined, a PubMed author list that stops
                          short, a dropped consortium credit. WARN, one per
                          citation. Its sibling `etal_added` reports, at
                          WARN, a line whose author list ends in "et al."
                          where the source elides no author: co-authors cut
                          (#1259; INFO until #1404 took the cut out of the
                          5d prompt)
14o. multi_record_coverage a stage-4 entry whose text holds several records
                          -- two or more dated clauses, or undated parts that
                          each name a title and an institution -- while stage
                          4 returned one record and no `stage4_records`; or
                          one record holding several mentees, degree years or
                          licence/patent numbers (#1243: TAUBPU's concurrent
                          faculty rank, VNUAHA's paragraphs of 2-3 roles).
                          On an entry stage 4 did split, a clause whose words
                          the records hold but whose year no record's span
                          covers (X6: a membership span kept only as its
                          offices). WARN when a left-out clause, mentee,
                          degree year or number is on no rendered line, INFO
                          otherwise
14q. year_not_in_source   a stage-4 date-named field whose year, inside
                          implausible_year's band, the entry's text states in
                          no form -- four digits, a two-digit year, a range
                          shorthand -- so stage 4 took it from elsewhere
                          (VVRTUC: two appointments given the start year of
                          the entry before them; HFAJCC: an mm/dd/yy start
                          read as a year the text lacks); WARN. Publication
                          codes are not judged. Since #1348 stage 4 re-derives
                          a dated year from a same-month source date (both
                          examples above), so this catches what that repair
                          cannot: bare years, M-YY-MM-YY runs, and a month the
                          text gives no date for
14p. date_cell_shape      a rendered date that reads wrong, in a table's date
                          cell or at the start of a body paragraph, tied back
                          to the stage-4 entry it renders: "<start>-Present"
                          when the entry's text has no open marker (WARN; I
                          memberships and the CV's latest D1 rank keep it by
                          decision, #1342 2026-10-02; a visiting title is
                          no rank and does not), a raw
                          stored value "2003-04-2005-09" or "2009-Summer", or
                          a range whose ends are equal "2013-2013" (both
                          INFO). Before it, the 24 verified findings of
                          EBYSBC classes E9 and E21 had no doctor finding.
                          A row stage 6 filled from a sub-heading (#985) is
                          tied by that heading's name too
14r. junk_or_header_row   a stage-4 entry that is no record of its own,
                          rendered as one: a group header (an institution or
                          organization alone, dated only under teaching), a
                          lead-in label ending in ':', a date fragment with
                          no words ('47.', '1997-'), page furniture, a note
                          or a column-header row printed as a row of exactly
                          its own words (section_consistency's
                          non_record_line_as_record, once it renders), or an
                          undated D1 above
                          or below the dated appointments repeating one of
                          their titles (EBYSBC E8, E10, E29); WARN. Not a
                          sub-heading stage 6 moved into its rows (#985)
14r. teaching_postcheck   a teaching line stage 5c wrote, and stage 6
                          renders, that misstates its stage-4 record: 5c's
                          own post-check (#1349) re-applied -- a date apart
                          from its title, a year dropped or not in the
                          source, an echoed 'Original:' line, a role nothing
                          names -- plus a record of a multi-record entry
                          left out, an id tag left in (EBYSBC E20), and a
                          record printed twice: one line again under another
                          record's id, or a line holding the titles other
                          records have lines for (VXTRLC, HHXCUI). WARN;
                          INFO when the only reasons are a role or a repeat,
                          and INFO for each line 5c's post-check rejected
14s. contact_slot_lost    an office phone or office address stage 4
                          extracted for Personal Data (off-schema contact
                          keys included) that the rendered Office telephone
                          or Office address row does not show: routed to
                          another row, withheld as home, or read by nothing
                          (EBYSBC E25, #1222); WARN
14r. pubmed_title_truncated a PubMed title stage 5 accepted that ends with no
                          terminal punctuation: read with `.text` before
                          #1358, it stopped at the first inline element (an
                          italic gene name, a superscript), where stage 6
                          renders it, i.e. the CV's title is broken (Unit E;
                          EBYSBC E19: QNZADH-02, AKPQEB-01). WARN, one per
                          citation
14s. enrichment_pubtype_mismatch an accepted PubMed record that is a notice
                          about a paper (Published Erratum, a retraction, an
                          expression of concern, or a title opening
                          "Correction:") where the CV lists the paper itself,
                          so the citation renders the notice's authors and venue (EBYSBC E19:
                          QNZADH-01). WARN, one per citation
14r. section_consistency  a stage-3b code that contradicts the entry's own
                          heading, text or siblings: intern and resident rows
                          as appointments or degrees (RCBKFG, #1415), an ABIM
                          line as a membership, BLS/ACLS as a licence, grant
                          reviews as committees,
                          courses attended as teaching, courses and meetings
                          attended as continuing education taught or as
                          abstracts (NECRGC, #1691), a thesis-committee
                          block as institutional committees, a 'see section'
                          line or bare URL as a record, a group lead-in,
                          continuation heading, column-header row or
                          footnote as a record (INFO), a journal article
                          with volume and pages as a non-peer-reviewed report
                          among peer-reviewed siblings (EBYSBC E11/E30); WARN
14s. segmentation_collapse stage 1b placed under half of stage 1a's headings,
                          or the synthetic preamble section holds most of
                          stage 2's entries, so stage 3b classified the CV
                          without its sections (EBYSBC E17: DPEHSZ placed 0
                          of 24 headings and scored 99); WARN
14t. grant_boundary       a grant list stage 2 cut one line or row off
                          (#1226, EBYSBC E5): two neighbours splitting one
                          record (sponsor or number in one, title in the
                          other), an entry whose first line is a PI or effort
                          line, an entry opening with a label its siblings
                          carry mid-record, a run of entries opening with a
                          title then a sponsor line after a titleless one
                          (X6 RVTAQT), or a stray tail or title. WARN.
                          Reads stage 4 only
14u. grant_bucket         a grant rendered in a funding subsection its own
                          record contradicts (#1343, EBYSBC E7): Current or
                          Past under a heading that files applications
                          (ZDCXIV), or Current with an end date before this
                          year, a truncated end year read against the start
                          year (KYOPUV 589). WARN
14v. research_summary_call_failed a stage-4.5 LLM call that raised on every
                          model tried (#1174), recorded in the stage-4.5
                          artifact's `llm_call_failures`: the Research
                          Activities section has no summary (generation), or
                          its own text went unscored and a summary was
                          generated instead (M1 relevance). WARN, no score cap
14w. span_count           a record whose source lists separate years or
                          terms ('2003, 2013') while its row shows one range
                          over them, their min-max (#1245, batch RCBKFG:
                          UYFRTL 33/34/48/49). WARN
14x. role_consistency     a grant table that misstates who led the grant
                          (#1403): the text names the CV owner under a PI
                          label while pi_role says co-I, or the reverse
                          (RCBKFG KUUKNJ 243/247), or a rendered table whose
                          role says PI and whose PI cell is empty (EOAHMI
                          JIJRSN 516), both WARN; pi_name also listed as a
                          co-I, a "with Dr. X" collaborator as pi_name, or the
                          owner first on an unlabelled grant shown only as a
                          co-I (JIJRSN 150-156, QTATUP 529-537), INFO; the
                          owner listed as a co-I beside a lead role (X6
                          IEUPKK 257-342, RVTAQT 223), a PI cell naming the
                          owner beside an empty role (RVTAQT 260/273) or
                          beside a co-/site-PI or co-I role (KJJVVO
                          168-178), WARN; the owner's role inside the title
                          (RINASX 405) or a title run in the PI cell (RINASX
                          396), INFO. Reads stage 4, and the docx when
                          present
14y. fanout_cell_residue  a record stage 6 fanned out of a multi-record
                          entry (#1406) whose table row prints the parent's
                          leftover text in a name, organization or committee
                          cell: another record's years or value, a cut year
                          ('93'), a range word 'to', or a built line (#1445,
                          EOAHMI DUTAVD-01, WYMVGU-01, BRUSUZ-01). WARN. Reads
                          stage 4 and the docx's tables
14z. identical_rendered_rows rows of one rendered table a reader cannot
                          tell apart: identical rows standing for stage-4
                          records that differ in a field (a talk given on
                          seven dates rendered as seven year-only rows,
                          EOAHMI QTATUP 980), or a multi-record entry's whole
                          text rendered as one row beside one of its records'
                          own row (BRUSUZ 228/249/265). WARN, no score cap.
                          Reads stage 4 and the docx's table rows
14aa. split_child_unsourced a record stage 4 split out of an entry
                          (stage4_records, #1406) that shows a place or a
                          date range from outside its own text: a record with
                          no institution, beside siblings that have one,
                          rendered with a place its entry does not name
                          (EOAHMI DUTAVD-03), or two or more records carrying
                          one range the entry writes fewer times, beside a
                          record with its own range (WYMVGU-02). INFO. Reads stage 4,
                          and the docx when present
14ab. record_boundary     a non-grant list stage 2 cut one line off (X6
                          class E5): an entry after the first that opens with
                          a labelled line its siblings carry mid-record, a
                          mentee's 'Current position:' opening the next
                          mentee's entry (IEUPKK 438/444/466/467). WARN.
                          Reads stage 4 only
14az. record_cut_in_two   one record of a list stage 2 cut into two
                          neighbouring entries with no label to read
                          (#1226), each rendered as a partial record: two
                          neighbours of one code family that between them
                          fill the fields the list's other records carry
                          and share at most one (IZABPD 832, WWSEWY 193), or
                          a sentence after a whole record filed as a record
                          of its own (XYXIQJ 193, 246). WARN, one per
                          fragment entry; entries grant_boundary or
                          record_boundary report are left to them. Reads
                          stage 4 only
14ac. citation_field_dropped a publication whose rendered bibliography
                          line leaves out a stage-4 field that identifies it:
                          its title, on no bibliography line at all (an
                          untitled item rendered as venue, date and pages,
                          X6 KJJVVO-10; WARN), or its link, where the line
                          gives no DOI, PMID or volume and pages either (a
                          webinar, UXBHHF-20; INFO), or the source's author
                          elision ("...", "[...]" before the title), on a
                          line that is no PubMed or Crossref rebuild and
                          shows none, so a cut list reads as complete
                          (VPMMFM-08; INFO). No score cap
14ad. group_header_context a group header whose context never reached the
                          rows of the lines under it (X6 E8, E11): a society
                          or employer line coded as a record, whose lines
                          render without its name (KJJVVO-01), and a bare
                          role line ('Chair 2010-2011') rendered as the role
                          alone (RINASX-06), both WARN; an undated lead line
                          coded unlike the dated list under it (IEUPKK-18,
                          RINASX-14) and an undated role under a dated block
                          rendered with no dates (IEUPKK-14/-17), both INFO.
                          Reads stage 4 and the docx's rows. A bare role
                          stage 6 filled from a sub-heading (#985) whose row
                          prints the name is skipped
14ae. orphaned_fragments  a stage-3b fragment whose text is not in the entry
                          it belongs to, so no record holds it (#1256:
                          JNATFN's title tail, MQJAVH's examiner sessions).
                          WARN; INFO for a header, column label or
                          organisation sub-heading stage 3b leaves out on
                          purpose. Reads stage 3b only
14af. stage4_unplaced_items a stage-4 batch reply item numbered past its
                          taxonomy group's entries (a group of 2+), which
                          stage 4 gave to no entry and stamped on the group
                          (#1243, #1417): the record it holds is in no part
                          of the output. WARN, one per run, naming each code
                          and its entries. Reads stage 4 only; no score cap
14ag. summary_unsupported_claim a sentence of the research summary stage 4.5
                          generated that claims something of a kind the CV
                          has none of (#1554, OIEPQD): a pending application
                          with no pending grant, funding with no grant,
                          mentoring with no mentoring, or a funder (NIH, NSF,
                          DoD, ...) no entry or source line names. WARN, one
                          per kind. And at INFO, one per kind, a sentence
                          its named record's own words contradict (#1554,
                          YUYVIG/NECRGC): a status against the grant's end
                          date, heading or stated status (or "earlier" for
                          a paper in press), a declined award counted, a
                          funder the grant's line does not name or names
                          only as a collaborator, a lead role the grant or
                          a named entry does not give, a PI role dated
                          before any grant gives it, another grant's agent
                          in a grant's design. No score cap. Reads stage
                          4.5 and 4, and the source when present
14ah. owner_attribution   other people's content rendered as the CV owner's
                          (#1573, YUYVIG): mentee entries (N3, N3A, N3B)
                          under a heading or lead line naming reviewers or
                          staff -- a grant-review panel's applicants (ECXGAT
                          1293-1299), a lab's technical staff (IZIXVF
                          284-298) -- WARN; a run of bibliography
                          publications whose author list and source never
                          name the owner, WARN under an acknowledgements
                          heading or lead line (ECXGAT 2156-2204) and INFO
                          elsewhere, where most hits are the owner's own
                          group-authored papers or the owner under another
                          surname; and H, I or D entries, or K under an
                          accomplishments heading, beneath a heading naming
                          students or mentees in the plural or holding a
                          mentoring-coded entry (#1251, JFBPNC 569-582),
                          WARN, with the count per code. Reads stage 4 and
                          the docx
14ai. citation_grounding  a citation stage 5d wrote that names an author,
                          an initial or an ordinal its source line lacks
                          (#1570, YUYVIG): a bare initials token joined to
                          the next surname (FLBFRK 25), a CV list number
                          printed as a meeting ordinal (SIJYJZ 732). INFO:
                          about half the hits are inventions, the rest
                          mostly spelling fixes or split source lines, so
                          it is no run-page row, only a review-copy
                          comment on the citation. Reads stage 5d
14aj. shattered_prose     one source paragraph rendered one bullet per
                          printed line, broken mid-sentence (#1583, YUYVIG:
                          IZABPD L2/L3, RLADNC L3): a stage-4 entry whose
                          '\\t' parts break mid-sentence and at least three
                          of which are whole rendered paragraphs, or that
                          stage 6 folded back (same test) into a paragraph
                          while a line carries a neighbouring column's
                          dates, so the columns are still interleaved. WARN,
                          one per entry. Reads stage 4 and the docx
14ak. source_line_coverage a judged source line (six words or more, as
                          before) that is not found in its own place in the
                          output, Appendix and tracked deletions included,
                          a deletion only for its own entry, and a
                          sub-point cut of its line's restatement read
                          with that line (#1588, #1205):
                          aligned one-to-one to a rendered line, a
                          table's rows, two paragraphs, or one row per
                          period when it lists several, it holds under
                          half of its rarity-weighted facts and words, or
                          misses a year it states. One rendered token
                          serves one record, so a lost near-duplicate of a
                          rendered record is reported. A rendered leading
                          author list, links, month words, a column-header
                          row, a withheld DEA number, headings and, but for
                          research activities, the model-written research
                          summary are left out; a wrapped line is judged
                          with the one before it. INFO, one per stage-3b
                          entry, and a review-copy note only, never a
                          run-page row (SLC-A3 and YUY-SLCO in
                          doctor/PRECISION.md).
                          Reads the source docx and the docx; stage 1a, 3b
                          and 4.5 and the render sidecar when present
14al. appointment_title_overlong a D1-D3 title role (one ';'-separated
                          part) over 150 characters: duty prose stage 4
                          packed into the role (#1205, YUYVIG DYLJXC
                          661/668). WARN, one per entry; says whether stage 6
                          moved the duties under the row. Reads stage 4
14am. licensure_fallback_truncated an F1 entry with no jurisdiction and no
                          number whose Licensure State cell shows only the
                          start of its raw text (#1576, YUYVIG HXBPCT
                          145-155, cut at 100 characters before #1605). WARN,
                          one per entry; a regression guard. Reads stage 4
                          and the docx's table rows
14an. footer_in_record    a running page footer kept as a stage-4 entry's
                          '\\t' part: a bare month-year that 5 or more
                          entries carry, and a bare page number beside it
                          (#1584, RLADNC-01). WARN when a date field holds
                          the footer's year and the rest of the text does
                          not (the record is misdated), else INFO; one per
                          entry. Reads stage 4
14ao. glyph_field         a rendered table cell that is only one or two
                          list glyphs ("o", "◦", "•", "-"): a source bullet
                          read as a field value (#1584, SXPHOG-02). WARN,
                          one finding for the run; INFO for a stage-4 field
                          of that shape no cell shows. Reads the docx's
                          table rows; stage 4 when present
14ap. stage2_unaccounted  source elements stage 2's own coverage block lists
                          in `unaccounted_indices`: in no entry, header or
                          break, so never classified (#1693, NECRGC
                          TGSQIR-01: a section body of 50 elements). WARN,
                          one per run. Reads stage 2 only, so it holds
                          without the source docx `segmentation` needs. A
                          break counts as accounted, whatever text it holds:
                          14as reads those
14aq. record_date_shift   a list stage 2 grouped one record off (#1226): a
                          date-only or dateless entry whose two neighbours
                          before it carry their date in one place (first
                          field, last field, inside) and the two after it in
                          another (NECRGC GNONHA 505, SPIHVQ 137). WARN, one
                          per such entry. Reads stage 2 only
14ar. header_consumed_record a stage-2 header entry whose text is its own
                          heading followed by a record ("LABEL: first
                          record"), which is then never classified (#1254,
                          #1252; NECRGC WBBUHK 29/32/36/49, MFJRKW 52). WARN,
                          one per entry; with the docx, only when the record
                          renders nowhere. Reads stage 2; the docx when
                          present
14as. stage2_text_break   a stage-2 break holding a line source_line_coverage
                          would judge (six or more words, not boilerplate, a
                          heading or a name list) that no other entry covers:
                          the model's reply claimed it for no entry, so it is
                          never classified (#1226 forensics G4). INFO, one per
                          section; with the docx, only lines that render
                          nowhere. Reads stage 2; stage 1a and the docx when
                          present
14at. stage2_span_overlap a stage-2 record entry that shares source
                          elements (paragraphs or table rows) with an entry
                          before it, one element emitted twice excepted, so
                          the shared lines render twice, often under the
                          wrong section (#1433; ATUVAL 863-867/867-869,
                          web172 112.x). WARN, one per pair of sections.
                          Reads stage 2 only
14au. cross_entry_value   a stage-4 value (a date's year, an amount, an
                          effort, a grant number, the owner's grant role or
                          a person's name) that its own entry's text lacks
                          and another entry of the same stage-4 call states
                          (#1575; YUYVIG UVZNIC 592 held 603's dates, amount,
                          effort and role, 559 held 573's mentee). INFO, one
                          per entry. Reads stage 4; stage 3b for the order
                          stage 4 cut its batches in
14av. session_title_missing a talk or session stage 4 found no title for
                          (#1346): a Q2 entry whose committee_name is empty
                          while its source line quotes a title no field
                          holds and the docx does not show (EBYSBC KYOPUV
                          450/451), and an R Title cell that holds a year
                          and is the entry's whole source line or opens with
                          the year (RNKYST 259). INFO, one per entry or
                          cell. Reads stage 4; the docx when present
14aw. journal_name_joined a Q4C/Q4D journal_name holding a tab, a role or
                          section word ("Editorial Board", "Ad hoc") or two
                          journals joined by a semicolon, a double space or
                          a comma between two title-cased runs, so they
                          render as one journal row (#1414; IEUPKK 190,
                          RINASX 438). WARN, one per entry. Reads stage 4
                          only
14ax. group_credit_dropped a publication whose source byline credits a
                          group, consortium or study team ("...; HVTN 505
                          Protocol Team.") and whose rendered bibliography
                          line holds no such credit, or garbles it into
                          initials ("Group TS.") (#1661; NECRGC AOJEQD-01,
                          QVAQGQ-10). WARN when the source names the CV
                          owner nowhere else, so nothing in the line credits
                          them; INFO otherwise. Reads stage 4 and the docx
14ay. institution_cleaned_name an institution name stage 5b's lookup gave
                          that loses the CV's own text in the document
                          (#1257): it drops a department, platform, parent
                          institution, second hospital or the CV's own city
                          that no row showing the name prints, it is a
                          placeholder ("Unknown", UYQRUN 600) a row prints,
                          or the row prints a street address the name
                          dropped (SXPHOG 56). WARN, one per entry. Reads
                          stage 5b and the docx's table rows; its paragraphs
                          when present
14ba. mentee_field_incomplete a mentee table field the WCM template asks
                          for (all but Project/Accomplishments; Current
                          Position under Past Mentees only) left blank or
                          "N/A" (#1941; XAXVYB, every past mentee's Current
                          Position). A request to the submitter, not a
                          CViche defect: INFO, review copy only, one per
                          heading and field. Reads the docx's table rows;
                          its paragraphs, for the heading, when present
14bb. pinned_heading_empty a heading stage 3a mapped to a code at the
                          header-pin floor (0.95) whose records stage 3b
                          coded outside that code's family, while no entry in
                          the CV has the code, so its template slot renders
                          empty (XAXVYB's N1 heading, #1938/#1949). INFO, one
                          per heading. Reads stage 3b and stage 3a
14bc. open_end_unsupported a record the document shows open-ended
                          ("2031-Present", "03/31-Present") whose own source
                          line states a closed span or a one-year cohort
                          ("Class of 2031") and no open marker (#1342; MIX11
                          MOCDRL-01, RSRRUF-04). Reads each record of a split
                          entry against its own line, so a sibling's
                          "-present" does not spare it; leaves to 14p what
                          date_cell_shape already judges. WARN, one per
                          record. Reads stage 4 and the docx's blocks
14bd. cross_section_duplicate one fact the CV states under two of its own
                          top-level headings, rendered twice (#1435; MIX11
                          MJQYFH-04/05, MOCDRL-07/08, OXCCQM-16, KGXMLK-17,
                          ZDKMKD-12): two stage-4 records of different
                          headings with the same years, sharing most of each
                          one's rare words and a role, whose shared words
                          render in two rows outside the Appendix. One per
                          rendered pair. Reads stage 4 and the docx's table
                          rows; its paragraphs, for sections and paragraph
                          records, when present
14be. degree_row_not_degree a row of the Academic Degree(s) table (Bachelor's
                          and higher) whose degree cell names no academic
                          degree: a high-school diploma, a minor, a
                          certificate, a training post or a school's name
                          (#1415; MIX11 HTGWYH-06, KGXMLK-09, LPPQAJ-16).
14bf. licensure_row_not_licence a rendered row holding a credential its
                          table is not for (#1577 shape 3): a Licensure row
                          that states a certificate, a course or a
                          certification and names no licence (MIX11
                          HTGWYH-05, RUISZG-02), a Board Certification row
                          the shared credential predicate homes in Other
                          Educational Experiences, an Honors row that names
                          a certification the owner earned (KGXMLK-05).
                          WARN, one per row. Reads the docx's table rows
14bg. dedup_merged        a stage-6 dedup drop lint 11 gives no finding,
                          worded differently from its kept entry (#666:
                          an "ATLS" card dropped beside "ATLS Instructor",
                          REIUOE-01). Most are one record the CV wrote
                          twice, so INFO and review-copy only: the notes
                          list what went and what stayed. Every drop
                          listed. Reads the stage-6 report
14bh. stage3b_duplicate_drops an entry stage 3b marked `is_duplicate`, which
                          stage 4 skips, so lints 11 and 14bg never see
                          it, whose kept copy sits under the same heading
                          but in another group of the list or another
                          table (#2154: two courses listed under one
                          programme line and again under a second). Most
                          are one record the CV wrote twice, so INFO and
                          review-copy only, each named by its element
                          index. Silent on a repeat with nothing of
                          another kind between the copies, on a citation
                          and on a copy under other headings. Reads
                          stage 3b
14bi. model_review        a model (Opus 5.5, `llm_config.yaml`'s
                          doctor_model_review stage) reads the source CV a
                          section at a time beside the whole output, then
                          each part of the output beside the whole source,
                          then settles how far each fault runs (#2291; that
                          third pass is left out past $3 a CV), and names
                          each record it finds lost, changed, misplaced,
                          duplicated, run together, cut in two, or showing
                          protected data (doctor recall 36% on two fresh
                          batches; MR-V2: 43% -> 66% with this lint, 81% of
                          its findings real). Review-copy only, one per
                          claim: WARN for a lost detail, a lost record, a
                          wrong section or a cut entry (`WARN_KINDS`,
                          MR-O1, MR-H1), else INFO. Paid, so only when the caller passes
                          `model_review=True` (the orchestrator does, unless
                          CVICHE_DOCTOR_MODEL_REVIEW=0); dispatched by hand
                          after the gates. Reads stage 2 and the docx
14bq. fanned_mentee_records two mentee tables stage 6's fan-out renders
                          from one mentee entry's stage-4 records name the
                          same mentee, the later starting in or after the
                          year the earlier ends: a later job, training post
                          or award of the mentee shown as a second mentee
                          (HFQYOM CAZIMU-02, #2067), or a real second role
                          the owner mentored them in. 4 of 19 farm fires
                          were the defect, so INFO. Reads stage 4
14bj. tracked_only_text   a stage-4 entry with three or more lower-case
                          words the document holds only inside a tracked
                          deletion: no accepted-view text and no #1205
                          sub-point holds them, so Accept All deletes them
                          (HFQYOM KYRYIJ-01: role notes under 28 citations
                          lived only in the struck CV line). Lint 14ak reads
                          deleted text as present, so it cannot see this.
                          WARN (TRK-ONLY: 20 of 20 hand-checked real) and
                          review-copy only, one per entry. Reads
                          stage 4 and the docx's blocks, its tracked
                          deletions and its sub-points
14br. teaching_records_merged a teaching entry whose stage-5c text has fewer
                          lines than the entry has distinct stage-4 records,
                          and leaves out the values that set one or more of
                          them apart (KYRYIJ-04, #2247: four talks at three
                          meetings rendered as one line naming one meeting).
                          Counts the records itself, so a merge 5c's own
                          `entry_records` makes, which 14r reads the same
                          way, is still seen; an entry 14r already reports
                          is left to it. INFO. Reads stage 5d

Lints 14-17 (plus 5a, stage3b_fallback_ratio, above) are the quality-score
HARD-FAIL gates and sit outside that ranking: they are the only ERROR-by-
construction lints, because each one on its own caps quality_score.py's final
score into the RED do-not-deliver band.
Without them an undeliverable run reported worst=WARN like every healthy one
(#437). Each calls quality_score.py's own predicate over the same artifacts
the scorer reads, so the doctor reports the gate rather than a second
definition of it -- what that buys is that the two cannot drift apart, NOT
independent confirmation that the gate itself is calibrated:

14. owner_contact_missing the stage-4 'cv_owner' block carries no usable name,
                          or a run that produced output has no stage-4
                          artifact at all — either way the score is capped at
                          25. The one lint that does not skip on a missing
                          artifact, because the gate trips on that too.
15. pipeline_errors_present a fatal error (NameError, traceback) recorded in an
                          'error' field of stage_2/stage_3b/stage_4 — the JSON
                          the deployed scorer globs — capped at 40; a stage-3b
                          second pass's own caught error is 14e's, not this
                          (#745)
16. no_output             a run that reached stage 4 but produced NEITHER a
                          stage-6 docx nor its render-warnings report at all
                          — nothing to deliver — capped at 20 (#745: web204
                          scored 88 GREEN with this reported only as an INFO
                          'skipped: missing stage_6_docx')
17. protected_data_in_output a date of birth, SSN, or other protected-data
                          label/value shape reaches the rendered docx's
                          paragraphs or table cells — the last line of
                          defence behind the pre-render detector and deny
                          pass (#820); capped at 25, same as the owner gate.
                          Unlike 14/15 this one IS an ordinary
                          `LINT_REGISTRY` row (it only needs the docx, not a
                          missing-artifact special case), but it is still
                          ERROR-by-construction and still caps the score, so
                          it is listed here rather than in the ranked list
                          above.

The doctor also returns a `metrics` dict alongside `findings` (#816): numbers
a batch layer can trend over many runs -- Appendix share, the honors-table
malformed-row rate, unrouted taxonomy codes, stage 3b's fallback ratio,
source coverage %, and the T-validation/fragment-reconnection yields -- with
no severity of their own. See `_build_metrics`.

Usage:

    PYTHONPATH=src python -m unified_pipeline.run_doctor <root> <uid> \
        [--source cv.docx] [--out report.json]

The CLI writes <uid>_doctor.json into the root (or --out), prints a summary,
and exits 1 if any finding is WARN or worse. The library entry point
run_doctor(root, uid, source=None) -> dict never calls sys.exit; missing or
unreadable artifacts skip their lints with an INFO note instead of crashing,
and a lint that raises becomes one ERROR finding under its own key while the
remaining lints still run (#748).
"""

import argparse
import json
import logging
import math
import os
import re
import sys
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from unified_pipeline.core.template_boilerplate import is_source_boilerplate
from unified_pipeline.doctor.lints.classification import (  # noqa: F401,E402
    lint_degree_row_not_degree,
    lint_pinned_heading_empty,
    lint_section_consistency,
)
from unified_pipeline.doctor.lints.completeness import (  # noqa: F401,E402
    lint_mentee_field_incomplete,
)
from unified_pipeline.doctor.lints.contact import (  # noqa: F401,E402
    lint_contact_slot_lost,
)
from unified_pipeline.doctor.lints.coverage import (  # noqa: F401,E402
    lint_source_line_coverage,
    lint_tracked_only_text,
)
from unified_pipeline.doctor.lints.enrichment import (  # noqa: F401,E402
    _OWNER_CAP,
    _OWNER_GATE,
    lint_enrichment_failures,
    lint_enrichment_pubtype_mismatch,
    lint_institution_cleaned_name,
    lint_owner_contact_missing,
    lint_pubmed_title_truncated,
)
from unified_pipeline.doctor.lints.extraction import (  # noqa: F401,E402
    _DEDUP_TOKEN_RE,
    _FUNDING_SECTIONS,
    _STATUS_LABEL_RE,
    _YEAR_EDGE_LINE_RE,
    CLASSIFIED_UNRENDERED_WARN_ENTRIES,
    DEDUP_SAFE_CONTAINMENT,
    INVENTED_RECORD_LICENSURE_CODE,
    INVENTED_RECORD_MIN_VALUES,
    UNDER_EXTRACTION_MAX_PCT,
    UNDER_EXTRACTION_MIN_CHARS,
    UNDER_EXTRACTION_MIN_RECORDS,
    _alphanumeric_tokens,
    _entry_rendered,
    _entry_status,
    _funding_haystacks,
    _is_invented_record,
    _nonempty_field_values,
    _rendered_row_value_sets,
    lint_appointment_title_overlong,
    lint_bucket_status,
    lint_classified_unrendered,
    lint_cross_entry_value,
    lint_dedup_drops,
    lint_dedup_merged,
    lint_footer_in_record,
    lint_grant_boundary,
    lint_grant_bucket,
    lint_grant_facts,
    lint_implausible_year,
    lint_invented_records,
    lint_journal_name_joined,
    lint_multi_record_coverage,
    lint_offschema_fields,
    lint_orphaned_fragments,
    lint_record_boundary,
    lint_role_consistency,
    lint_span_count,
    lint_record_cut_in_two,
    lint_fanned_mentee_records,
    lint_stage3b_duplicate_drops,
    lint_taxonomy_code_coverage,
    lint_under_extraction,
    lint_wrong_start_date,
    lint_year_not_in_source,
    unrouted_code_counts,
)
from unified_pipeline.doctor.lints.formatting import (  # noqa: F401,E402
    lint_citation_grounding,
    lint_teaching_postcheck,
    lint_teaching_records_merged,
)
from unified_pipeline.doctor.lints.protected_data import (  # noqa: F401,E402
    lint_protected_data_in_output,
)
from unified_pipeline.doctor.lints.render import (  # noqa: F401,E402
    _APPENDIX_ENTRY_RE,
    _APPENDIX_HEADER,
    _BRACKET_CODE_RE,
    _NUMBERED_LINE_RE,
    _PASSAGE_ENUMERATOR_RE,
    _PASSAGE_PUNCT_RE,
    _RECORD_DATE_PREFIX_RE,
    _SENTENCE_BOUNDARY_RE,
    _US_STATE_ABBREVS,
    _VENUE_DATE_RE,
    _YEAR_RE,
    DEAD_SECTION_MIN_LINES,
    DUPLICATE_PASSAGE_MIN_BLOCKS,
    DUPLICATE_PASSAGE_WARN_COUNT,
    DUPLICATE_RECORD_MIN_CHARS,
    DUPLICATE_RECORD_WARN_COUNT,
    DUPLICATE_RECORD_WINDOW,
    HONORS_NAME_BLOB_CHARS,
    PIPE_CLUSTER_MIN,
    PIPE_LEAK_MIN_SEPS,
    RECORD_DATE_LINE_MIN_CHARS,
    UNRENDERED_MIN_RECORD_LINES,
    _is_appendix_noise,
    _line_token_sets,
    _names_match,
    _passage_key,
    _record_lines,
    _record_rendered,
    appendix_entry_count,
    honors_table_totals,
    lint_citation_field_dropped,
    lint_cross_section_duplicate,
    lint_date_cell_shape,
    lint_open_end_unsupported,
    lint_date_only_lines,
    lint_dead_sections,
    lint_duplicate_passages,
    lint_duplicate_records,
    lint_etal_added,
    lint_fanout_cell_residue,
    lint_glyph_field,
    lint_group_credit_dropped,
    lint_group_header_context,
    lint_identical_rendered_rows,
    lint_junk_or_header_row,
    lint_licensure_fallback_truncated,
    lint_licensure_row_not_licence,
    lint_llm_refusal_in_output,
    lint_output_hygiene,
    lint_owner_attribution,
    lint_owner_missing_from_citation,
    lint_pipe_leaks,
    lint_python_repr_in_output,
    lint_renderer_row_receipts,
    lint_section_lost,
    lint_session_title_missing,
    lint_shattered_prose,
    lint_split_child_unsourced,
    lint_stage6_warnings,
    lint_table_shape,
    lint_unrendered_records,
)
from unified_pipeline.doctor.lints.model_review import (  # noqa: F401,E402
    MODEL_REVIEW_STAGE,
    REVIEW_PROMPT_SHA256,
    lint_model_review,
)
from unified_pipeline.doctor.lints.runtime import (  # noqa: F401,E402
    lint_llm_fallback_served,
    lint_no_output,
    lint_pipeline_errors,
    lint_research_summary_call_failed,
    lint_stage3b_fallback_ratio,
    lint_stage3b_second_pass_errors,
    lint_stage4_group_failures,
    lint_stage4_unplaced_items,
    lint_stage_failure_recorded,
)
from unified_pipeline.doctor.lints.segmentation import (  # noqa: F401,E402
    MISSED_HEADERS_WARN_COUNT,
    _header_key,
    _hierarchy_titles,
    lint_header_consumed_record,
    lint_missed_headers,
    lint_record_date_shift,
    lint_segmentation,
    lint_segmentation_collapse,
    lint_stage2_span_overlap,
    lint_stage2_text_break,
    lint_stage2_unaccounted,
    lint_table_lost,
)
from unified_pipeline.doctor.lints.summary import (  # noqa: F401,E402
    lint_summary_unsupported_claim,
)
from unified_pipeline.doctor.precision import precision_payload

# Lint rules and their primitives now live in the doctor/ package (#493).
# Re-exported here rather than updating callers: five files import 33 names
# from this module, including the backend orchestrator, and a moved address
# that is not re-exported fails at IMPORT time -- which reads as a lost fix.
# test_run_doctor_contract.py pins that surface.
from unified_pipeline.doctor.shared import (  # noqa: F401,E402
    _LINE_SENTINEL,
    _RENDER_TOKEN_RE,
    _SECTION_HEADER_RE,
    FINDING_STATUSES,
    RENDER_PIECE_MIN_CHARS,
    RENDER_PIECE_WINDOW,
    RENDER_TOKEN_MIN_COUNT,
    RENDER_TOKEN_OVERLAP,
    STATUS_RAN,
    STATUS_SKIPPED,
    STATUS_UNREADABLE,
    Haystack,
    SubpointText,
    _cell_text,
    _docx_text,
    _entry_pieces,
    _finding,
    _haystacks,
    _long_word_tokens,
    _magnitude_severity,
    _output_section_header,
    _table_lines,
    as_written_deletions,
    docx_body_blocks,
    docx_review_text,
    docx_subpoint_lines,
    docx_table_rows,
    subpoint_placements,
    subpoint_text,
)
from unified_pipeline.llm_provenance import STAGE4_5_FALLBACK_CALLS_KEY
from unified_pipeline.log_redaction import redacted_error_label
from unified_pipeline.quality_score import (
    prompt_log_fallback_served,
    stage3b_fallback_ratios,
)
from unified_pipeline.segmentation_regression import (
    compute_metrics,
    iter_source_block_lines,
)
from unified_pipeline.stage3b.fragment_merge import fragment_text_in_parent
from unified_pipeline.stage6.supplementary import SUBPOINT_PLACEMENTS_KEY
from unified_pipeline.stage_errors import (
    StageError,
    read_stage_errors,
    stage_errors_path,
)

if TYPE_CHECKING:  # the client is imported only when the model review runs
    from unified_pipeline.llm_client import LlmUsage

logger = logging.getLogger(__name__)


SEVERITY_ORDER = ("ERROR", "WARN", "INFO")  # most to least severe


# How often each lint fires at all, over the same 73 scored runs. Used only to
# ORDER what gets shown, never to decide severity. `top_lints` used to be
# `most_common(4)`, which ranks by raw finding count -- so output_hygiene
# (87.7% of runs) and table_shape (56.2%) consumed half the slots in every
# report and pushed the 1-3% lints, the ones that actually distinguish this run
# from every other run, out of view (#438).
#
# Same staleness caveat as the thresholds above: #440 replaces this with a live
# baseline. A lint absent from this table is treated as maximally surprising,
# which is the safe direction -- a newly added lint surfaces rather than hides.
#: Every lint key `run_doctor` can emit, in the order the lints run (#268).
#:
#: This is the canonical list. Consumers must import it rather than hardcoding
#: their own copy -- `scripts/corpus_doctor_sweep.py` kept one and it drifted.
#:
#: It cannot be derived from the `lint_*` function names, and that is not a
#: style preference. Two functions emit a key that is not their own name:
#:
#:     lint_stage6_warnings  -> "stage6_render_warnings"
#:     lint_pipeline_errors  -> "pipeline_errors_present"
#:
#: A name-derived list would invent two keys no finding ever carries (so they
#: report as "ran on 0 CVs") and drop the two that are real. A name-derived
#: COUNT is wrong for a third reason: `lint_surprise` matches the `lint_`
#: prefix but is a ranking helper, not a rule, and emits no findings at all.
#:
#: Order is load-bearing. The sweep breaks ranking ties on index, so reordering
#: this changes its report even when every finding is identical. Keep it in
#: dispatch order: `LINT_REGISTRY`'s rows, then the two hard-fail gates
#: `run_doctor()` dispatches by hand.
#:
#: `test_run_doctor_contract.py` checks this against the keys the lint
#: bodies actually pass to `_finding`/`_ready`, so adding a lint without
#: registering it here fails in CI.
KNOWN_LINTS = (
    "segmentation",
    "missed_headers",
    "bucket_status",
    "under_extraction",
    "classified_unrendered",
    "taxonomy_code_coverage",
    "stage3b_fallback_ratio",
    "output_hygiene",
    "dead_sections",
    "unrendered_records",
    "section_lost",
    "enrichment_failures",
    "stage6_render_warnings",
    "dedup_drops",
    "pipe_leaks",
    "table_shape",
    "duplicate_passages",
    "duplicate_records",
    "protected_data_in_output",
    "invented_records",
    "wrong_start_date",
    "table_lost",
    "date_only_lines",
    "stage3b_second_pass_error",
    "offschema_fields",
    "implausible_year",
    "stage4_group_failures",
    "python_repr_in_output",
    "llm_refusal_in_output",
    "llm_fallback_served",
    "stage_failure_recorded",
    "owner_missing_from_citation",
    "etal_added",
    "multi_record_coverage",
    "year_not_in_source",
    "date_cell_shape",
    "junk_or_header_row",
    "teaching_postcheck",
    "contact_slot_lost",
    "pubmed_title_truncated",
    "enrichment_pubtype_mismatch",
    "section_consistency",
    "segmentation_collapse",
    "grant_boundary",
    "grant_bucket",
    "research_summary_call_failed",
    "span_count",
    "role_consistency",
    "fanout_cell_residue",
    "identical_rendered_rows",
    "split_child_unsourced",
    "record_boundary",
    "record_cut_in_two",
    "citation_field_dropped",
    "group_header_context",
    "orphaned_fragments",
    "stage4_unplaced_items",
    "summary_unsupported_claim",
    "owner_attribution",
    "citation_grounding",
    "shattered_prose",
    "source_line_coverage",
    "appointment_title_overlong",
    "grant_facts",
    "licensure_fallback_truncated",
    "footer_in_record",
    "glyph_field",
    "stage2_unaccounted",
    "record_date_shift",
    "header_consumed_record",
    "stage2_text_break",
    "stage2_span_overlap",
    "cross_entry_value",
    "session_title_missing",
    "journal_name_joined",
    "group_credit_dropped",
    "institution_cleaned_name",
    "renderer_row_missing",
    "mentee_field_incomplete",
    "pinned_heading_empty",
    "open_end_unsupported",
    "cross_section_duplicate",
    "degree_row_not_degree",
    "licensure_row_not_licence",
    "dedup_merged",
    "stage3b_duplicate_drops",
    "fanned_mentee_records",
    "tracked_only_text",
    "teaching_records_merged",
    "owner_contact_missing",
    "pipeline_errors_present",
    "no_output",
    "model_review",
)


# duplicate_records' prevalence below was measured on the 66-uid doctor-gate
# farm (scripts/doctor_gate.py), a DIFFERENT and smaller corpus than the one
# every other entry in this table was measured on (#438's 73 scored runs /
# #446's 125 rendered corpus outputs) -- the two are not comparable counts,
# only comparable ROUGH ORDER-OF-MAGNITUDE signals for `lint_surprise`.
# protected_data_in_output's is a THIRD, smaller, more recent basis still:
# the #820 retro-scan of 89 canonical batch outputs + 65 farm outputs (one
# uid), 1/154.
LINT_PREVALENCE = {
    "output_hygiene": 0.877,
    "table_shape": 0.562,
    "missed_headers": 0.288,
    "classified_unrendered": 0.288,
    # 32 of 126 corpus renders fired at any severity (33 with prod run
    # ZXVGAC), from a fresh dev render of the same farm + 2026-09-11/-17
    # batches section_lost was calibrated on (#259).
    "date_only_lines": 0.254,
    "stage6_render_warnings": 0.123,
    # #666: 60 of 227 runs fire at any severity (38 YUYVIG dev-259 live, 63
    # EBYSBC farm live, the 126-CV wave-1 farm re-rendered at dev), measured
    # 2026-10-08 with the class/range/name/delivery WARN rules; origin/dev's
    # rules fire on 55 of the same 227 (0.242). The 0.110 it replaces was the
    # 2026-07-25 batch's 73 runs, under the older lint.
    "dedup_drops": 0.264,
    "segmentation": 0.082,
    # 30 of 165 corpus runs (farm + 2026-09-11/-17 batches, stored stage-2
    # artifacts, measured 2026-09-29); 19 of the 30 also trip `segmentation`.
    "table_lost": 0.182,
    "enrichment_failures": 0.082,
    # 9 of 126 corpus renders from dev (farm + 2026-09-11/-17 batches,
    # re-rendered 2026-09-29), the corpus section_lost was calibrated on.
    "section_lost": 0.071,
    "owner_contact_missing": 0.068,
    "duplicate_records": 0.061,
    "pipe_leaks": 0.055,
    "unrendered_records": 0.027,
    "dead_sections": 0.027,
    "duplicate_passages": 0.014,
    "bucket_status": 0.014,
    "under_extraction": 0.014,
    "pipeline_errors_present": 0.001,
    # #818: 6 of 183 stored stage-3b artifacts (farm25 + outputs99 + the
    # 2026-09-11/-17 batches, measured 2026-09-29) carry a second-pass
    # `error`; all 6 are older builds -- 0 of the 60 batch artifacts do.
    "stage3b_second_pass_error": 0.033,
    # #810: zero of the 2026-09-11 batch's 40 uids tripped the gate -- every
    # ratio stayed under STAGE3B_FALLBACK_RATIO_THRESHOLD (max observed
    # 0.0004, three orders of magnitude under it). The only known real
    # positive is web30's own partial-outage numbers, from a DIFFERENT
    # slice-batch corpus (~worktrees/batch-slices) not otherwise represented
    # in this table. Same zero-observed rarity class as
    # pipeline_errors_present above -- same floor, made explicit here rather
    # than left to lint_surprise's absent-key default (which is also 0.001,
    # so this row changes no ranking; it only stops the value from reading
    # as an oversight).
    "stage3b_fallback_ratio": 0.001,
    # Measured on the 2026-09-11 batch's clean re-run (40 CVs, a DIFFERENT
    # and much smaller corpus than the 73/125-run measurements above -- same
    # rough-order-of-magnitude caveat as duplicate_records): web204 is the
    # one uid of 40 with no stage-6 output at all (1/40 = 0.025).
    "no_output": 0.025,
    "protected_data_in_output": 0.006,
    # Re-measured over 278 unique local stage-4 artifact sets (the rg_farm,
    # batch-3, batch-4, the local _autopsy stage_4 set at
    # data/sample_cvs/word/web_harvest/_batch_runs/_autopsy_artifacts/stage_4,
    # src/unified_pipeline/outputs, and the A5IZ6Q incident this lint was
    # written for; 149 of the 278 have a locally retained rendered docx):
    # NOT the zero-observed rarity class the original introducing commit
    # claimed. 3 of 278 uids fire (3/278 = 0.011) -- A5IZ6Q itself, plus two
    # organic corpus hits, 976WPY and IO4DEA, each the same fabricated "New
    # York State" F1 record as A5IZ6Q's, built from the identical unfilled
    # licensure-instruction paragraph (part (b) of lint_invented_records).
    # All three are true positives -- the corpus fire count is 0.011, not
    # pipeline_errors_present/stage3b_fallback_ratio's true zero-observed
    # 0.001 floor; this row now carries its own measured value rather than
    # borrowing theirs.
    "invented_records": 0.011,
    # Both measured 2026-10-02 on the 163-CV wave-1 stage-4 farm, one fire
    # per CV at any severity: offschema_fields 37/163 (16 of 23 sampled
    # findings a value missing from the rendered docx, before record-shaped
    # values on text-rendered entries were reported too: 20 more values, 11
    # with a string the docx lacks), implausible_year 6/163 (every one of
    # its 17 findings a hand-checked wrong century).
    "offschema_fields": 0.227,
    "implausible_year": 0.037,
    # #1174: 3 of 163 corpus CVs (the 126-CV census farm + the 37 uids of the
    # 2026-10-02 IPXFBA batch, scripts/doctor_gate.py, measured 2026-10-02):
    # two batch uids whose stage-4 group call returned two JSON objects, and
    # one older-build census uid whose group call hit a provider error. Same
    # mixed-corpus caveat as duplicate_records above.
    "stage4_group_failures": 0.018,
    # #1174: the two signals below fire on none of the 163 corpus CVs (126
    # census + 37 IPXFBA; scripts/doctor_gate.py, 2026-10-02): no stored
    # artifact predates the provenance field or the stage-error record. The
    # zero-observed floor, as for pipeline_errors_present above.
    "llm_fallback_served": 0.001,
    "stage_failure_recorded": 0.001,
    # #1174: the record research_summary_call_failed reads is new, so no
    # stored artifact carries it yet. The zero-observed floor.
    "research_summary_call_failed": 0.001,
    # 11 of the 63 runs of the EBYSBC/s7ab/pilot farm (scripts/doctor_gate.py
    # over origin/dev c3d87c5f renders, 2026-10-02), one fire per CV at any
    # severity; another small mixed corpus, as for duplicate_records. That
    # stage-4 output predates #1348's year_not_in_source repair in stage 4,
    # so this overstates the rate on runs built after it.
    "year_not_in_source": 0.175,
    # python_repr_in_output and llm_refusal_in_output (#1233, #1224): fire
    # counts on the 163 stage-6 renders of the 2026-10 wave-1 corpus (126
    # census + 37 IPXFBA CVs) as rendered by origin/dev e59aaf44, which still
    # has both defects: 10 CVs carry a dict or list repr, 1 (MYAXRH) a refusal.
    # Not comparable to the rows above (different corpus, defects present),
    # and both should fall toward zero as the renderers are fixed.
    "python_repr_in_output": 0.061,
    "llm_refusal_in_output": 0.006,
    # #1259: runs with a finding, on the 63-run farm of the 2026-10-02
    # EBYSBC, s7ab and pilot batches (rendered from origin/dev c3d87c5f,
    # scripts/doctor_gate.py). The 5d "first 6, et al." rule is still in the
    # prompt there, so both are high, and both should fall toward zero once
    # it is removed. Same mixed-corpus caveat as duplicate_records above.
    "owner_missing_from_citation": 0.476,
    "etal_added": 0.937,
    # #1243: 64 of the 126 census CVs of the wave-1 stage-4 farm the two rows
    # above were measured on, one fire per CV at any severity (firing reads
    # stage 4 only; the docx sets severity), measured 2026-10-02. The farm's
    # 37 IPXFBA artifacts are no longer on disk, so the denominator is 126,
    # not 163. On the 63 autopsied runs (EBYSBC 40, s7ab 10, pilot 13) it is
    # 38/63, 35 at WARN; the autopsies found the class it reports on 17 of
    # EBYSBC's 40 CVs, so it is common rather than surprising.
    "multi_record_coverage": 0.508,
    # date_cell_shape (EBYSBC E9/E21): 19 of the 63 runs of the EBYSBC/s7ab/
    # pilot farm fire at any severity (18 at WARN), as rendered by origin/dev
    # 8a0a5445, measured 2026-10-03. #1368's stage-6 date fixes removed most
    # raw and same-ended dates; open D2/D3 and earlier-D1 rows, which stage 6
    # still prints '-Present' under the 2026-10-02 decision on #1342, are
    # most of what is left. Same mixed-corpus caveat as above.
    "date_cell_shape": 0.302,
    # junk_or_header_row (EBYSBC E8/E10/E29): 23 of the 63 runs of the
    # EBYSBC/s7ab/pilot farm fire, as rendered by origin/dev fb466a0f,
    # measured 2026-10-04. Same mixed-corpus caveat as above.
    "junk_or_header_row": 0.365,
    # teaching_postcheck (EBYSBC E20): 17 of the 63 runs of the EBYSBC/s7ab/
    # pilot farm fire at any severity (10 at WARN), on origin/dev fb466a0f,
    # measured 2026-10-04. Their stage-5c output predates #1349's post-check,
    # which now rejects these lines, so the rate should fall toward the
    # rejections it reports at INFO. Same mixed-corpus caveat as above.
    "teaching_postcheck": 0.270,
    # contact_slot_lost (EBYSBC E25): 1 of the same 63 runs on fb466a0f's
    # render, after #1381 fixed the contact routing; 9 of 63 on the dev-242
    # documents the autopsy read. Same mixed-corpus caveat as above.
    "contact_slot_lost": 0.016,
    # EBYSBC E19, measured 2026-10-04 on the 63 runs of the EBYSBC/s7ab/pilot
    # farm (its stored stage-5 JSON, built before #1358): titles cut on 8 of
    # 63 runs, a notice accepted on 2 of 63. #1358 fixed both at the source,
    # so both should fall toward zero on runs built after it.
    "pubmed_title_truncated": 0.127,
    "enrichment_pubtype_mismatch": 0.032,
    # section_consistency (EBYSBC E11/E30): 23 of the 63 runs of the
    # EBYSBC/s7ab/pilot farm, and segmentation_collapse (E17): 1 of 63
    # (DPEHSZ), one fire per CV, over the farm's stage 1b/2/3b artifacts,
    # measured 2026-10-04. Both lints read only those artifacts, so the
    # render arm does not matter. Same mixed-corpus caveat as above.
    "section_consistency": 0.365,
    "segmentation_collapse": 0.016,
    # grant_boundary and grant_bucket (EBYSBC E5/E7): 11 and 2 of the 63 runs
    # of the same farm, as rendered by origin/dev fb466a0f, measured
    # 2026-10-04. Same mixed-corpus caveat as above.
    "grant_boundary": 0.175,
    "grant_bucket": 0.032,
    # span_count (#1245, batch RCBKFG): 64 of 245 stored runs with stage-4
    # JSON (106 analysis/<uid>, 13 analysis/pilot, and the 126-run farm and
    # 2026-09-11/-17 batches), as rendered by origin/dev 5e6eac1d plus this
    # lint's stage-6 envelope fix, measured 2026-10-05 (66 of 245 on the
    # render without the fix). Same mixed-corpus caveat as above.
    "span_count": 0.261,
    # role_consistency (#1403, X6-role in doctor/PRECISION.md): 106 of 251
    # runs at any severity, measured 2026-10-06: 75 of the 125 analysis/ and
    # analysis/pilot runs over their stored docx, and 31 of the 126 farm/
    # batch-3/batch-4 runs over a render of origin/dev 05966dac. The X6
    # shapes owner_pi_role_empty and owner_also_co_i are most of the rise
    # (37 of 251 before them); runs built before #1410 carry most of it.
    # Same mixed-corpus caveat as above.
    "role_consistency": 0.422,
    # fanout_cell_residue (#1445, FAN-RES in doctor/PRECISION.md): 1 of the
    # 102 fresh renders of origin/dev 8b287ec2 (EBYSBC/s7ab/pilot 63, EOAHMI
    # 9, NDMRSO 30), measured 2026-10-05. #1449 fixed the stage-6 fallbacks
    # behind most of it, so it is near the floor; on the dev-248 render of the
    # 9 EOAHMI runs, before #1449, it fired on 3 of 9.
    "fanout_cell_residue": 0.010,
    # identical_rendered_rows (EOAHMI QTATUP-04, BRUSUZ-01; IDR in
    # doctor/PRECISION.md): 8 of the 102 fresh renders of origin/dev 8b287ec2
    # (EBYSBC/s7ab/pilot 63, EOAHMI 9, NDMRSO 30), measured 2026-10-05. Same
    # mixed-corpus caveat as above.
    "identical_rendered_rows": 0.078,
    # split_child_unsourced (EOAHMI DUTAVD-03/WYMVGU-02, SC-1 in
    # doctor/PRECISION.md): 1 of 102 runs (WYMVGU), measured 2026-10-05 over
    # fresh renders of origin/dev 8b287ec2 of the EBYSBC/s7ab/pilot (63),
    # EOAHMI (9) and NDMRSO (30) farms. Same mixed-corpus caveat as above.
    "split_child_unsourced": 0.01,
    # record_boundary (X6 class E5, X6-grant in doctor/PRECISION.md): 10 of
    # 306 distinct stored stage-4 JSON files (the EBYSBC/s7ab/pilot, EOAHMI,
    # X6 and NDMRSO farms, analysis/<uid>, src/unified_pipeline/outputs and
    # the _autopsy_artifacts batches), measured 2026-10-07. Reads stage 4
    # only. Same mixed-corpus caveat as above.
    "record_boundary": 0.033,
    # record_cut_in_two (#1226, CUT-1 in doctor/PRECISION.md): 28 of 416 runs,
    # the 197 labelled stored runs (13) and 219 held-out prod runs with
    # stage-4 output (15), measured 2026-10-19. Reads stage 4 only.
    "record_cut_in_two": 0.067,
    # citation_field_dropped (X6 KJJVVO-10, UXBHHF-20, VPMMFM-08; X6-cite in
    # doctor/PRECISION.md): 18 of the 111 runs under analysis/ with a stage-4
    # artifact and a stage-6 docx, each over its stored docx, measured
    # 2026-10-06 (6 of the 63 on the EBYSBC/s7ab/pilot farm's base render).
    # Several of the 18 are one CV run more than once. Same mixed-corpus
    # caveat as above.
    "citation_field_dropped": 0.162,
    # group_header_context (X6 E8/E11, X6-header in doctor/PRECISION.md): 23
    # of the 63 runs of the EBYSBC/s7ab/pilot farm at any severity, over its
    # render of origin/dev fb466a0f, measured 2026-10-06 (46 of the 111
    # stored analysis/ runs). Same mixed-corpus caveat as above.
    "group_header_context": 0.365,
    # orphaned_fragments (#1256, FRAG in doctor/PRECISION.md): 17 of 125
    # distinct stored stage-3b artifacts (the EBYSBC/s7ab/pilot, NDMRSO, X6
    # and EOAHMI farms and analysis/<uid>) at any severity once
    # stage3b.fragment_merge has run over them, measured 2026-10-07; 22 of 125
    # as stored, before it. Same mixed-corpus caveat as above.
    "orphaned_fragments": 0.136,
    # stage4_unplaced_items (#1243): the stamp it reads is new (#1417), and
    # none of the 112 stored analysis/ runs nor the eb/eo/ndm/x6 farms'
    # stage-4 artifacts carries it, measured 2026-10-07. The zero-observed
    # floor, as for research_summary_call_failed above.
    "stage4_unplaced_items": 0.001,
    # summary_unsupported_claim (#1554, S1554-R in doctor/PRECISION.md): 55
    # of the 296 stored (uid, summary, stage-4) pairs S1554-R reads (the
    # YUYVIG, NECRGC, s3, OIEPQD, eb and extra runs and 111 others) at any
    # severity, measured 2026-10-27; 51 of 296 on origin/dev 0daa5392.
    # S1554-PC's 34 of 224 (0.152, 2026-10-14) was mostly summaries from
    # before #1558's prompt. Same mixed-corpus caveat as above.
    "summary_unsupported_claim": 0.186,
    # owner_attribution (#1573, YUY-OA in doctor/PRECISION.md): 36 of the 145
    # runs of the YUYVIG (37), EBYSBC/s7ab/pilot (63), NDMRSO (30), EOAHMI (9)
    # and X6 (6) farms at any severity, 3 at WARN, over fresh renders of
    # origin/dev a65857e7, measured 2026-10-08. Same mixed-corpus caveat as
    # above.
    "owner_attribution": 0.248,
    # citation_grounding (#1570, YUY-CG in doctor/PRECISION.md): 51 of 276
    # runs at INFO -- 14 of the 38 YUYVIG runs (dev-259 artifacts, BCTOGR's
    # retry included) and 37 of 238 held-out runs' stored stage-5d JSON --
    # measured 2026-10-08. Same mixed-corpus caveat as above.
    "citation_grounding": 0.185,
    # shattered_prose (#1583, YUY-SP in doctor/PRECISION.md): 3 of the 272
    # runs of the YUYVIG (38), EBYSBC/s7ab/pilot (63), NDMRSO (30), EOAHMI
    # (9), X6 (6) and wave-1 (126) farms, over fresh renders of this branch
    # with stage 6's fold (origin/dev 64bb4541 merged) -- the post-fold rate,
    # the same 3 runs as before the fold, since the fold mends none of their
    # 15 entries -- measured 2026-10-08. Same mixed-corpus caveat as above.
    "shattered_prose": 0.011,
    # source_line_coverage (#1588, SLC-A3 in doctor/PRECISION.md): 156 of
    # the 167 runs with a source docx among the 197 stored labelled runs
    # (EBYSBC, s7ab, pilot, NDMRSO, NECRGC, JAFPFP, YUYVIG, OIEPQD, EOAHMI,
    # X6; EMHFMB held out), each re-doctored on its stored delivered docx,
    # measured 2026-10-16; the word-pair rule it replaced fires on 143 of the
    # same 167. It replaces YUY-SLC2's 81 of 100. Same mixed-corpus caveat
    # as above.
    "source_line_coverage": 0.934,
    # appointment_title_overlong (#1205, YUY-AT in doctor/PRECISION.md): 2 of
    # the 132 runs of the YUYVIG (39), EBYSBC/s7ab/pilot (63) and NDMRSO (30)
    # farms (scripts/doctor_gate.py, measured 2026-10-08). Same mixed-corpus
    # caveat as above.
    "appointment_title_overlong": 0.015,
    # stage2_unaccounted, record_date_shift and header_consumed_record (the
    # NECRGC autopsy; NEC-S2 in doctor/PRECISION.md): 11, 7 and 8 of 206
    # runs -- the 40 NECRGC/JAFPFP runs (dev-264/267, stored artifacts) and
    # 166 local farm runs (src/unified_pipeline/outputs 106, the 2026-09-11
    # and 2026-09-17 _autopsy_artifacts batches 40 and 20) -- measured
    # 2026-10-12. Same mixed-corpus caveat as above.
    "stage2_unaccounted": 0.053,
    "record_date_shift": 0.034,
    "header_consumed_record": 0.039,
    # stage2_text_break (#1226 forensics G4; S2-TB in doctor/PRECISION.md):
    # 73 of the same 206 runs, the docx read where one is on hand (the 40
    # NECRGC runs and 65 of the 106 under src/unified_pipeline/outputs) --
    # 2 NECRGC, 47 outputs, 16 and 8 of the two _autopsy_artifacts batches --
    # measured 2026-10-12. Same mixed-corpus caveat as above; the old farm
    # runs carry far more text breaks than current ones.
    "stage2_text_break": 0.354,
    # stage2_span_overlap (#1433; S2-SO2 in doctor/PRECISION.md): 34 of 324
    # distinct local stage-2 artifacts -- under src/unified_pipeline/outputs,
    # the _autopsy_artifacts batches, analysis/ and the wave1 farm --
    # measured 2026-10-20, once one-element overlaps were reported (19 of the
    # same 324 before). Same mixed-corpus caveat as above.
    "stage2_span_overlap": 0.105,
    # cross_entry_value (#1575; CEV-1 in doctor/PRECISION.md): 19 of 400
    # distinct stored stage-4 outputs (392 uids) on this machine, 2026-10-15,
    # re-measured after #1840 (22 before it). Most predate #1609, which now
    # removes a borrowed date, amount, percent or grant number in stage 4
    # itself, so current runs should hit it less.
    "cross_entry_value": 0.048,
    # session_title_missing (#1346; STM-1 in doctor/PRECISION.md): 8 of the
    # 63 EBYSBC/s7ab/pilot farm runs (dev-242 stage 4), 2 of the 40
    # NECRGC/JAFPFP runs (dev-264/267) and 3 of the 37 YUYVIG runs (dev-259),
    # each rendered on origin/dev 7e41cd29, so 13 of 140, measured
    # 2026-10-15. Same mixed-corpus caveat as above.
    "session_title_missing": 0.093,
    # journal_name_joined (#1414; JNJ-1 in doctor/PRECISION.md): 72 of 292
    # distinct stored stage-4 outputs (284 uids) on this machine, 2026-10-15.
    # Most predate #1808, which now splits a name joined from separate tab
    # cells in stage 4 itself, so current runs should hit it less.
    "journal_name_joined": 0.247,
    # group_credit_dropped (#1661; GCD-1 in doctor/PRECISION.md): 42 of 303
    # stored runs with a stage-4 JSON and a rendered docx, one per uid,
    # measured 2026-10-15. Same mixed-corpus caveat as above.
    "group_credit_dropped": 0.139,
    # institution_cleaned_name (#1257; INST-1 in doctor/PRECISION.md): 16 of
    # 177 distinct runs rendered from origin/dev 6190ab29 (the analysis/
    # runs, the EBYSBC/s7ab/pilot farm, OIEPQD and YUYVIG), 2026-10-15. The
    # 5b artifacts predate #1791, so source_place_replaced should fall.
    "institution_cleaned_name": 0.09,
    # mentee_field_incomplete (#1941; MFI-1 in doctor/PRECISION.md): 151 of 300
    # distinct CVs over the 465 S3 runs' stored delivered docx, 2026-10-19.
    # Most CVs leave some mentee field blank; it is INFO and review-copy only.
    "mentee_field_incomplete": 0.503,
    # pinned_heading_empty (#1949; PHE-1 in doctor/PRECISION.md): 32 of 418
    # distinct uids with a stored stage-3b artifact and its stage-3a mapping,
    # 2026-10-19.
    "pinned_heading_empty": 0.077,
    # open_end_unsupported (#1342; OEU-1 in doctor/PRECISION.md): 1 of 471
    # fresh renders (the #1243 census farm's 460 runs and the 11 MIX11 runs),
    # 2026-11-04.
    "open_end_unsupported": 0.002,
    # cross_section_duplicate (#1435; CSD-1 in doctor/PRECISION.md): 161 of the
    # 460 w1243 farm runs rendered fresh from origin/dev 03955964, 2026-11-04.
    # The farm holds several uploads of some CVs (135 distinct owners flagged).
    "cross_section_duplicate": 0.35,
    # degree_row_not_degree (#1415; DRN-1 in doctor/PRECISION.md): 64 of the
    # w1243 farm's 460 runs, fresh stage-6 renders, 2026-11-04.
    "degree_row_not_degree": 0.139,
    # licensure_row_not_licence (#1577; LRNL-1 in doctor/PRECISION.md): 13 of 471
    # fresh renders on origin/dev 03955964 (the #1243 census farm's 460 and
    # the 11 MIX11 runs), 2026-11-04.
    "licensure_row_not_licence": 0.028,
    # dedup_merged (#666; DD-LIST in doctor/PRECISION.md): 93 of 192
    # label-store runs rendered fresh on origin/dev 500a02d6, 2026-11-17.
    "dedup_merged": 0.484,
    # stage3b_duplicate_drops (#2154; S3B-DUP in doctor/PRECISION.md): 40 of
    # 498 stored runs, stage 3b's marks replayed on origin/dev ddcd64b3,
    # 2026-11-19.
    "stage3b_duplicate_drops": 0.08,
    # tracked_only_text (TRK-ONLY in doctor/PRECISION.md): 11 of the 454
    # unitA farm runs, re-rendered on origin/dev 74013e49, 2026-12-08.
    "tracked_only_text": 0.02,
    # model_review (MR-V2 in doctor/PRECISION.md): findings on 31 of 32
    # labelled runs, the 16 KFUTTD/BRAQDE and 16 older ones, 2026-11-20.
    "model_review": 0.97,
    # fanned_mentee_records (#2067; FMR-1 in doctor/PRECISION.md): 11 of 454
    # runs of the unitA farm, stored stage 4, origin/dev 74013e49, 2026-12-08.
    "fanned_mentee_records": 0.024,
    # teaching_records_merged (KYRYIJ-04, #2247; TRM-1 in doctor/PRECISION.md):
    # 0 of the unitA farm's 454 stored runs, 2026-12-08, so the floor.
    "teaching_records_merged": 0.001,
}


def lint_surprise(lint: str) -> float:
    """How informative it is that THIS lint fired, in bits.

    A lint that fires on 88% of runs says almost nothing about the run in front
    of you; one that fires on 1.4% says a great deal. Ranking by raw count gets
    this exactly backwards, because the ubiquitous lints are also the ones that
    fire many times."""
    return math.log2(1.0 / max(LINT_PREVALENCE.get(lint, 0.001), 0.001))


def rank_lints(counts: dict[str, int]) -> list[tuple[str, int]]:
    """Order lints for display: most surprising first, count as the tiebreak."""
    return sorted(counts.items(),
                  key=lambda kv: (-lint_surprise(kv[0]), -kv[1], kv[0]))


# A well-formed report is a few KB. A malformed artifact with huge text fields
# could inflate the findings into a multi-MB file; cap it. Evidence strings are
# already sliced at construction, so the only way to blow the cap is a very
# large NUMBER of findings — truncating the list is the effective lever.
MAX_REPORT_BYTES = 10 * 1024 * 1024
MAX_REPORT_FINDINGS = 1000


# ----------------------------------------------------------------- docx views

def _get_docx_document():
    """Lazy python-docx import. The doctor is optional tooling and must import
    cleanly where python-docx isn't installed (JSON-only lints still run), so
    the import stays out of module scope -- but it's the SAME import in three
    docx views, so centralize it here and give a clear message when missing."""
    try:
        from docx import Document
    except ImportError as e:  # pragma: no cover - only when the extra is absent
        raise ImportError("python-docx is required for the docx lints: "
                          "pip install python-docx") from e
    return Document


#: A credential in name-suffix position (', MD' / ', Ph.D.') -- the marker of a
#: person line rather than a section header. Anchored on the comma so headers
#: that merely contain commas are not swallowed.
_NAME_CREDENTIAL_RE = re.compile(
    r",\s*(?:M\.?D\.?|D\.?O\.?|Ph\.?\s?D\.?|M\.?B\.?B\.?S\.?|MBA|MPH|MSc?|"
    r"FACEP|FAAEM|FACS|FACP|CPE|DDS|DMD|DVM|JD|RN|PA-C)\b",
    re.IGNORECASE,
)

def _logical_cells(row) -> list:
    """The row's distinct cells. python-docx's ``row.cells`` repeats one
    gridSpan-merged cell once per layout-grid column it spans, so a merged
    row reads as several copies of the same cell; this collapses them on the
    underlying ``<w:tc>`` element."""
    cells: list = []
    for cell in row.cells:
        if not any(cell._tc is kept._tc for kept in cells):
            cells.append(cell)
    return cells


def _is_single_column(tbl) -> bool:
    """Is this table one LOGICAL column -- every row exactly one cell,
    whatever the layout grid says?

    ``len(tbl.columns)`` counts ``w:tblGrid`` layout columns, and CVs
    routinely build a 1x1 section-container table on a two- or three-column
    grid with each row's single cell gridSpan-merged across it (#446 review,
    run_doctor.py thread item 6 / #749: 32 of 183 sample docx carry
    gridSpan), so the grid count read such a table as a data table and the
    section headers inside it were never candidates. The representation this
    commits to: a row with two or more logical cells is a data row wherever
    the grid puts it, so one such row makes the whole table multi-column --
    including a variable-width table whose merged title row sits over data
    rows, which a first-row-only count would misread as single-column."""
    return all(len(_logical_cells(row)) == 1 for row in tbl.rows)


#: An enumeration token followed by a TAB ('I.<tab>OVERVIEW OF ...'): the tab
#: separates the numeral from the title, it does not split a label from a
#: value, so the line is still a header candidate (#1232). Roman numeral or a
#: single letter only: an arabic numeral is rejected by the digit-free rule.
_ENUM_TAB_RE = re.compile(r"^(\s*(?:[IVXLCivxlc]+|[A-Za-z])\.)\s*\t\s*")


def iter_header_candidates(docx_path: str) -> list[str]:
    """Header-looking source lines: short, letters-only, ALL-CAPS, and bold or
    styled as a Heading, from top-level paragraphs and single-column table
    cells (the 1x1 layout tables CVs use as section containers; see
    `_is_single_column` for what single-column means). Multi-column tables
    are data tables — their bold cells are column headers — and document
    furniture ('CURRICULUM VITAE', revision stamps) is not a header either.
    These are what stage 1a should have promoted to hierarchy nodes."""
    Document = _get_docx_document()

    candidates: list[str] = []

    def consider(para):
        text = _ENUM_TAB_RE.sub(r"\1 ", para.text.strip(), count=1)
        if not 3 <= len(text) <= 60:
            return
        if not any(ch.isalpha() for ch in text) or any(ch.isdigit() for ch in text):
            return
        if is_source_boilerplate(text):
            return
        # A section header is a standalone label. A tab means 'label<TAB>value'
        # -- a data row that happens to be styled like a heading, e.g. the
        # licensure rows 'Active\t\t\tMaryland' / 'Certification:\t\t\tAmerican
        # Board of Surgery'. Segmentation is right not to promote these.
        if "\t" in text:
            return
        # The owner's name/credential line is document furniture, not a section:
        # 'STANLEY J. SZEFLER, M.D.', 'LEE W. SHOCKLEY, MD, MBA, FACEP, FAAEM,
        # CPE', 'CURRICULUM VITAE - JEFFREY R OLSEN, MD'. Anchored on the
        # comma-suffix position so real headers that merely contain a comma
        # ('ADMINISTRATIVE APPOINTMENTS, SCHOOL OF MEDICINE, CU:') survive.
        if _NAME_CREDENTIAL_RE.search(text):
            return
        # Only an ALL-CAPS line is a candidate, whatever its style (#1232,
        # decided 2026-10-30). A Heading style alone admitted the record
        # titles, journal names and contact-block lines CVs style Heading 1-6:
        # on one batch 42 of 75 findings were such lines and none was a real
        # miss. The cost is a mixed-case Heading-styled section label that
        # stage 1a truly missed, which is no longer reported. A role-marker
        # name line ('PI. Jane Q. Sample', #539) is mixed-case, so it stays out.
        if text != text.upper():
            return
        style = getattr(para.style, "name", "") or ""
        if style.startswith("Heading"):
            candidates.append(text)
            return
        runs = [r for r in para.runs if r.text.strip()]
        if runs and all(r.bold for r in runs):
            candidates.append(text)

    def walk_table(tbl) -> None:
        if not _is_single_column(tbl):
            return
        for row in tbl.rows:
            for cell in _logical_cells(row):
                for para in cell.paragraphs:
                    consider(para)
                for nested in cell.tables:
                    walk_table(nested)

    from unified_pipeline.core.docx_structure_extractor import (
        unwrap_body_content_controls,
    )

    doc = Document(docx_path)
    # Read as stage 1 reads it: a body content control's paragraphs and
    # tables are body paragraphs and tables (#1656).
    unwrap_body_content_controls(doc)
    for para in doc.paragraphs:
        consider(para)
    for tbl in doc.tables:
        walk_table(tbl)
    return candidates


# `_docx_text`, `_cell_text`, `_table_lines` and the body-order block walk
# moved to `doctor/shared.py` (#820 round 2) so `quality_score.py` can read a
# rendered document through the SAME reader the lints use without importing
# this module (a cycle: run_doctor -> lints.enrichment -> quality_score).
# Re-exported by name above for the five files that import them from here.


def read_docx_blocks(docx_path: str, *, deleted: bool = False) -> list[tuple[str, str]]:
    """Body-order blocks of a docx: ("p", text) per paragraph, ("table",
    _table_lines joined by newlines) per table. Grants render as one Word
    table per grant, so any output check must read tables AND paragraphs.
    ``deleted=True``: the tracked-deletion view (`docx_body_blocks`)."""
    Document = _get_docx_document()
    return docx_body_blocks(Document(docx_path), deleted=deleted)


def read_docx_subpoints(docx_path: str, report: dict | None = None) -> SubpointText:
    """The docx's tracked-deleted sub-points (#1205; `docx_subpoint_lines`),
    ready for `offered_as_subpoint`: each entry's own among them, too, when
    `report` (the render-warnings sidecar) records whose each one is."""
    Document = _get_docx_document()
    return subpoint_text(docx_subpoint_lines(Document(docx_path)), subpoint_placements(report))


def read_docx_review_text(docx_path: str) -> str:
    """The docx as the model review reads it (`docx_review_text`)."""
    Document = _get_docx_document()
    return docx_review_text(Document(docx_path))


def read_docx_table_rows(docx_path: str) -> list[list[list[str]]]:
    """Raw per-row cell texts of every top-level table, EMPTY CELLS INCLUDED
    — _table_lines drops empty cells, which hides an empty date column from
    the shape checks (lint 13)."""
    Document = _get_docx_document()
    return docx_table_rows(Document(docx_path))


# --------------------------------------------------------- artifact resolution

class ArtifactSpec(NamedTuple):
    stage_dir: str
    suffix: str
    #: Top-level keys that must be present and hold a list of objects -- the
    #: records every lint on this artifact iterates.
    record_lists: tuple[str, ...] = ()
    #: Top-level keys that, when present, must hold a list of objects; absent
    #: is a valid (empty) artifact of this kind.
    optional_lists: tuple[str, ...] = ()
    #: Top-level keys that, when present and not null, must hold an object.
    object_fields: tuple[str, ...] = ()


#: What "a valid artifact of this kind" means at the loading boundary (#446
#: review, run_doctor.py thread item 2 / #747): the top-level shape every
#: lint that reads the artifact indexes into, measured over the farm's
#: 115/106/98/66/62 files of each JSON kind. Every one is an object; every
#: stage-1a carries a `hierarchy` list of nodes; every stage-2/3b/4/5
#: carries an `entries` list of objects; stage-4's `cv_owner` is an object
#: where present (absent on 2 of 66, which the owner gate scores as missing,
#: not invalid); the render sidecar's `warnings`/`dedup_decisions` are lists
#: of objects where present, and so are its sub-point placements (#1205,
#: newer than the farm). Nested shapes stay the lints' business -- this
#: is the boundary check, not a schema.
#: The automatic repair's change list (`repair.auto_repair`), beside the document
#: it corrected; most runs' stored outputs have none.
REPAIR_CHANGES_SUFFIX = "_repair_changes.json"

_ARTIFACTS = {
    "stage_1a": ArtifactSpec("stage_1a_segmentation", "_segmented.json",
                             record_lists=("hierarchy",)),
    "stage_1b": ArtifactSpec("stage_1b_hierarchy_mapping", "_hierarchy_mapped.json",
                             record_lists=("hierarchy_with_indices", "section_boundaries")),
    "stage_2": ArtifactSpec("stage_2_entry_extraction", "_entries.json",
                            record_lists=("entries",)),
    "stage_3a": ArtifactSpec("stage_3a_header_mappings", "_header_taxonomy.json",
                             optional_lists=("mappings",)),
    "stage_3b": ArtifactSpec("stage_3b_classified_entries", "_classified.json",
                             record_lists=("entries",)),
    "stage_4": ArtifactSpec("stage_4_field_extraction", "_fields.json",
                            record_lists=("entries",), object_fields=("cv_owner",)),
    "stage_4_5": ArtifactSpec("stage_4_5_research_summary", "_research_summary.json",
                              optional_lists=(STAGE4_5_FALLBACK_CALLS_KEY,),
                              object_fields=("research_summary",)),
    "stage_5_enrichment": ArtifactSpec("stage_5_enrichment", "_enriched.json",
                                       record_lists=("entries",)),
    "stage_5b": ArtifactSpec("stage_5b_institution_enrichment",
                             "_institution_enriched.json", record_lists=("entries",)),
    "stage_5d": ArtifactSpec("stage_5d_citation_formatted",
                             "_citation_formatted.json", record_lists=("entries",)),
    "stage_6_docx": ArtifactSpec("stage_6_wcm_documents", "_wcm.docx"),
    "stage_6_report": ArtifactSpec("stage_6_wcm_documents", "_render_warnings.json",
                                   optional_lists=("warnings", "dedup_decisions", "row_receipts",
                                                   SUBPOINT_PLACEMENTS_KEY)),
    "repair_changes": ArtifactSpec("stage_6_wcm_documents", REPAIR_CHANGES_SUFFIX,
                                   record_lists=("operations", "entries")),
}

#: The artifacts `_load_json` reads, in load order; the docx is read by its
#: own views.
_JSON_ARTIFACTS = tuple(key for key, spec in _ARTIFACTS.items()
                        if spec.suffix.endswith(".json"))


def _artifact_shape_error(data: object, spec: ArtifactSpec) -> str | None:
    """The first way `data` fails to be a valid artifact of `spec`'s kind, or
    None when it is one. Names the offending field, so the ERROR finding a
    reader sees says what is wrong with the file rather than which lint
    happened to trip over it first."""
    if not isinstance(data, dict):
        return f"top level is {type(data).__name__}, not an object"
    for key in spec.record_lists:
        if key not in data:
            return f"missing '{key}'"
    for key in spec.record_lists + spec.optional_lists:
        if key not in data:
            continue
        value = data[key]
        if not isinstance(value, list):
            return f"'{key}' is {type(value).__name__}, not a list"
        for i, item in enumerate(value):
            if not isinstance(item, dict):
                return f"'{key}[{i}]' is {type(item).__name__}, not an object"
    for key in spec.object_fields:
        value = data.get(key)
        if value is not None and not isinstance(value, dict):
            return f"'{key}' is {type(value).__name__}, not an object"
    return None

#: The owner gate reports an ABSENT *_fields.json only for a run that got as
#: far as rendering a deliverable, or whose stage-4 file exists but will not
#: parse. An earlier artifact (stage_2/stage_3b) is not enough: a run doctored
#: mid-pipeline, or one that crashed after stage 2, has no owner name YET --
#: reporting "do not deliver" on it would be a false positive (#437).
_DELIVERABLE = ("stage_4", "stage_6_docx")


def _uid_owns(name: str, uid: str) -> bool:
    """Does file ``name`` belong to ``uid`` -- and not to a longer uid that
    merely starts with it?

    ``glob(f"{uid}*")`` is a PREFIX match, so uid 'web05' also matches
    'web050_entries.json'. Sorted, '0' (0x30) sorts before '_' (0x5F), so the
    WRONG CV wins: the 2026-07-15 sweep doctored web04 against web049, web05
    against web050 and web06 against web060 -- 3 of 25 CVs diagnosed entirely
    against another CV's artifacts. Require the uid to end at a non-alphanumeric
    boundary ('web05_entries.json' yes, 'web050_entries.json' no).
    """
    if not uid or not name.startswith(uid):
        return False
    rest = name[len(uid):]
    return bool(rest) and not rest[0].isalnum()


def artifact_layout(root: Path, uid: str) -> dict[str, Path]:
    """Where the pipeline writes each artifact the doctor reads, under
    ``root``: a caller assembling a run from its stored files (the corrected
    copy's re-run, #1654) writes them here, and `_find_artifact` finds them."""
    return {key: Path(root) / spec.stage_dir / f"{uid}{spec.suffix}"
            for key, spec in _ARTIFACTS.items()}


def _find_artifact(root: Path, uid: str, key: str) -> Path | None:
    spec = _ARTIFACTS[key]
    directory = root / spec.stage_dir
    if not directory.is_dir():
        return None
    matches = sorted(p for p in directory.glob(f"{uid}*{spec.suffix}")
                     if _uid_owns(p.name, uid))
    return matches[0] if matches else None


def _find_source(root: Path, uid: str) -> Path | None:
    for directory in (root, root / "uploads"):
        if directory.is_dir():
            matches = sorted(p for p in directory.glob(f"{uid}*.docx")
                             if not p.name.endswith("_wcm.docx")
                             and _uid_owns(p.name, uid))
            if matches:
                return matches[0]
    return None


def _load_json(path: Path | None, label: str | None = None,
               on_unreadable: Callable[[str, str], None] | None = None,
               spec: ArtifactSpec | None = None) -> dict | None:
    """Load an artifact JSON, or None if it is absent.

    `path` comes from _find_artifact/_find_source, which glob -- so a non-None
    path always names a file that EXISTS. A load failure on it therefore means
    present-but-unreadable (corrupt JSON, permission error), which is NOT the
    same as absent: report it via on_unreadable so a lint does not silently
    degrade to "skipped: missing <stage>". Absent (path is None) stays quiet.

    With `spec`, the parsed JSON must also be a valid artifact of that kind
    (`_artifact_shape_error`): a file that parses but is not the shape its
    lints index into is reported through the same on_unreadable path as
    corrupt JSON, naming the offending field, instead of failing later inside
    whichever lint reaches it first (#446 review, run_doctor.py thread item
    2 / #747). "JSON parsed" is not "this is a stage-4 artifact".
    """
    if not path:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("run_doctor could not read %s (%s)",
                       label or path, redacted_error_label(e))
        logger.debug("run_doctor could not read %s: %s", label or path, e)
        if on_unreadable is not None:
            on_unreadable(label or str(path), redacted_error_label(e))
        return None
    problem = _artifact_shape_error(data, spec) if spec is not None else None
    if problem is None:
        return data
    logger.warning("run_doctor: %s is not a valid %s artifact: %s",
                   path, label or "stage", problem)
    if on_unreadable is not None:
        on_unreadable(label or str(path), f"invalid artifact: {problem}")
    return None


def _load_stage_errors(path: Path, on_unreadable: Callable[[str, str], None]) -> list[StageError] | None:
    """The drivers' stage-failure records for this run (#745), or ``[]`` when
    the file is absent: a clean run, or one from before the record, leaves
    none, so absent is not a skip. Present but unreadable or malformed is
    reported through ``on_unreadable`` like any other artifact, and returns
    None so `_ready` turns it into the ERROR rather than a silent pass."""
    if not path.exists():
        return []
    try:
        return read_stage_errors(path)
    except (OSError, ValueError) as e:
        logger.warning("run_doctor could not read %s (%s)", path, redacted_error_label(e))
        logger.debug("run_doctor could not read %s: %s", path, e)
        on_unreadable("stage_errors", redacted_error_label(e))
        return None


def _try(fn, label: str | None = None, on_unreadable=None):
    """Run a docx-reading loader. Its callers guard on the path existing, so a
    failure here is also present-but-unreadable, reported like _load_json."""
    try:
        return fn()
    except Exception as e:
        logger.warning("run_doctor could not read %s (%s)",
                       label or "docx", redacted_error_label(e))
        logger.debug("run_doctor could not read %s: %s", label or "docx", e)
        if on_unreadable is not None:
            on_unreadable(label or "docx", redacted_error_label(e))
        return None


# --------------------------------------------------------------------- doctor

def _ready(lint_id: str, *, unreadable: dict[str, str], findings: list[dict],
           **inputs) -> bool:
    """True when every input for a lint is present; else record why it was
    skipped and return False.

    A None input is an ERROR when its file existed but would not parse, and the
    benign INFO "skipped: missing" when it was genuinely absent. The two are
    told apart by looking the input's NAME up in `unreadable`, so each keyword
    name passed here MUST equal the label the matching loader gave `_note`
    (e.g. missed_headers' `candidates` input is loaded with label
    "candidates"). Break that alignment and a broken artifact silently degrades
    to INFO. `unreadable`/`findings` are passed in explicitly rather than closed
    over so that coupling is visible in the signature."""
    missing = [name for name, value in inputs.items() if value is None]
    if not missing:
        return True
    broken = [name for name in missing if name in unreadable]
    absent = [name for name in missing if name not in unreadable]
    if absent:
        findings.append(_finding(
            lint_id, "INFO", "skipped: missing " + ", ".join(absent),
            status=STATUS_SKIPPED, reason=", ".join(absent)))
    if broken:
        findings.append(_finding(
            lint_id, "ERROR", "skipped: unreadable " + ", ".join(
                f"{name} ({unreadable[name]})" for name in broken),
            status=STATUS_UNREADABLE, reason=", ".join(broken)))
    return False


def _run_lint(lint_id: str, rule: Callable[..., list[dict]],
              args: Sequence[object], findings: list[dict]) -> None:
    """Run one lint inside its own fault boundary (#446 review, run_doctor.py
    thread item 3 / #748). A lint that raises becomes ONE ERROR finding
    under its own key -- logged with the traceback, never swallowed -- and
    the lints after it still run. The doctor diagnoses failures; it must not
    become one: the backend calls run_doctor in-process, so an uncaught lint
    exception used to take the quality score and the Teams card with it."""
    try:
        findings.extend(rule(*args))
    except Exception as e:
        logger.error("run_doctor: lint %s crashed: %s", lint_id, redacted_error_label(e))
        logger.debug("run_doctor: lint %s crashed", lint_id, exc_info=True)  # the traceback ends in str(e) (§4.7)
        findings.append(_finding(
            lint_id, "ERROR", f"lint {lint_id} crashed: {redacted_error_label(e)}"))


class LintSpec(NamedTuple):
    """One row of the lint registry: the key the lint emits, the rule that
    emits it, and the loaded-input views it takes, in the rule's positional
    order. `optional` views are passed after `inputs` and may be None: the lint
    has a fallback without them, so their absence is not a skip (#890)."""
    lint_id: str
    rule: Callable[..., list[dict]]
    inputs: tuple[str, ...]
    optional: tuple[str, ...] = ()


#: The loader LABEL each input view is checked under by `_ready` -- the key
#: `_note` records an unreadable artifact by, so a None view is traced back
#: to a broken file rather than an absent one. The stage-6 docx feeds two
#: views (body blocks, raw table rows) under one label because they read one
#: file; the source docx feeds two readers under two labels because either
#: can fail alone.
_VIEW_LABELS = {
    "source_lines": "source",
    "source_block_lines": "source",
    "candidates": "candidates",
    "stage_1a": "stage_1a",
    "stage_1b": "stage_1b",
    "stage_2": "stage_2",
    "stage_3a": "stage_3a",
    "stage_3b": "stage_3b",
    "stage_4": "stage_4",
    "stage_4_as_repaired": "stage_4",
    "stage_4_5": "stage_4_5",
    "stage_errors": "stage_errors",
    "prompt_log_fallbacks": "prompt_logs",
    "stage_5_enrichment": "stage_5_enrichment",
    "stage_5b": "stage_5b",
    "stage_5d": "stage_5d",
    "stage_6_report": "stage_6_report",
    "blocks": "stage_6_docx",
    "deleted_blocks": "stage_6_docx",
    "deleted_as_written": "stage_6_docx",
    "subpoints": "stage_6_docx",
    "table_rows": "stage_6_docx",
    "review_text": "stage_6_docx",
}


#: The lint registry (#446 review, run_doctor.py thread item 5; the registry
#: half of #493): one row per artifact-gated lint, in dispatch order,
#: replacing the hand-written `if ready(...): findings.extend(...)` stanza
#: per lint that `run_doctor()` used to grow by two lines per lint. Adding a
#: lint is one row here plus its `KNOWN_LINTS` entry, and
#: `test_run_doctor_contract.py` pins the two against each other. The two
#: quality-score hard-fail gates (`owner_contact_missing`,
#: `pipeline_errors_present`) are not rows: each breaks the "missing
#: artifact -> skip" convention in its own way (see `run_doctor()`), and a
#: row shape that could express both would be a second dispatch language.
LINT_REGISTRY: tuple[LintSpec, ...] = (
    LintSpec("segmentation", lint_segmentation, ("source_lines", "stage_1a", "stage_2")),
    LintSpec("missed_headers", lint_missed_headers, ("candidates", "stage_1a", "stage_2"),
             optional=("stage_4",)),
    LintSpec("bucket_status", lint_bucket_status, ("stage_4", "blocks")),
    # `subpoints` (#1205) reads the same docx as `blocks`: prose a
    # tracked-deleted sub-point offers is delivered for review, not lost.
    LintSpec("under_extraction", lint_under_extraction, ("stage_4",),
             optional=("subpoints",)),
    LintSpec("classified_unrendered", lint_classified_unrendered, ("stage_3b", "blocks"),
             optional=("stage_4", "stage_5b")),
    LintSpec("taxonomy_code_coverage", lint_taxonomy_code_coverage, ("stage_3b",)),
    LintSpec("stage3b_fallback_ratio", lint_stage3b_fallback_ratio, ("stage_3b",)),
    LintSpec("output_hygiene", lint_output_hygiene, ("blocks",)),
    LintSpec("dead_sections", lint_dead_sections, ("stage_2", "blocks")),
    LintSpec("unrendered_records", lint_unrendered_records, ("stage_4", "blocks"),
             optional=("subpoints",)),
    LintSpec("section_lost", lint_section_lost, ("stage_4_as_repaired", "blocks"),
             optional=("stage_6_report",)),
    LintSpec("enrichment_failures", lint_enrichment_failures, ("stage_5_enrichment",)),
    LintSpec("stage6_render_warnings", lint_stage6_warnings, ("stage_6_report",)),
    LintSpec("dedup_drops", lint_dedup_drops, ("stage_6_report",),
             optional=("blocks", "stage_5d")),
    LintSpec("pipe_leaks", lint_pipe_leaks, ("blocks",)),
    LintSpec("table_shape", lint_table_shape, ("table_rows",),
             optional=("stage_4",)),
    LintSpec("duplicate_passages", lint_duplicate_passages, ("blocks",)),
    LintSpec("duplicate_records", lint_duplicate_records, ("blocks",),
             optional=("stage_5d",)),
    LintSpec("protected_data_in_output", lint_protected_data_in_output, ("blocks",),
             optional=("deleted_blocks", "stage_4")),
    LintSpec("invented_records", lint_invented_records, ("stage_4", "table_rows")),
    LintSpec("wrong_start_date", lint_wrong_start_date, ("stage_4",)),
    # Last row, not beside `segmentation`: this order breaks the sweep's
    # ranking ties, so a new lint appends rather than shifting every other.
    LintSpec("table_lost", lint_table_lost, ("source_block_lines", "stage_2")),
    LintSpec("date_only_lines", lint_date_only_lines, ("blocks",)),
    LintSpec("stage3b_second_pass_error", lint_stage3b_second_pass_errors, ("stage_3b",)),
    LintSpec("offschema_fields", lint_offschema_fields, ("stage_4",),
             optional=("blocks", "subpoints")),
    LintSpec("implausible_year", lint_implausible_year, ("stage_4",),
             optional=("stage_5d", "blocks")),
    LintSpec("stage4_group_failures", lint_stage4_group_failures, ("stage_4",)),
    LintSpec("python_repr_in_output", lint_python_repr_in_output, ("blocks",)),
    LintSpec("llm_refusal_in_output", lint_llm_refusal_in_output, ("blocks",)),
    LintSpec("llm_fallback_served", lint_llm_fallback_served, ("stage_4",),
             optional=("stage_4_5", "prompt_log_fallbacks")),
    LintSpec("stage_failure_recorded", lint_stage_failure_recorded, ("stage_errors",)),
    LintSpec("owner_missing_from_citation", lint_owner_missing_from_citation,
             ("stage_4", "blocks")),
    LintSpec("etal_added", lint_etal_added, ("stage_4", "blocks")),
    LintSpec("multi_record_coverage", lint_multi_record_coverage, ("stage_4", "blocks")),
    LintSpec("year_not_in_source", lint_year_not_in_source, ("stage_4",),
             optional=("stage_5d",)),
    # `blocks` reads the same docx as `table_rows`, so it is gated by that
    # view's row; a row may name each artifact only once.
    LintSpec("date_cell_shape", lint_date_cell_shape, ("stage_4", "table_rows"),
             optional=("blocks", "stage_6_report")),
    LintSpec("junk_or_header_row", lint_junk_or_header_row, ("stage_4", "table_rows"),
             optional=("blocks", "stage_6_report")),
    LintSpec("teaching_postcheck", lint_teaching_postcheck, ("stage_5d",)),
    LintSpec("contact_slot_lost", lint_contact_slot_lost, ("stage_4", "table_rows")),
    LintSpec("pubmed_title_truncated", lint_pubmed_title_truncated, ("stage_5_enrichment",)),
    LintSpec("enrichment_pubtype_mismatch", lint_enrichment_pubtype_mismatch,
             ("stage_5_enrichment",)),
    LintSpec("section_consistency", lint_section_consistency, ("stage_3b",),
             optional=("stage_4", "stage_3a")),
    LintSpec("segmentation_collapse", lint_segmentation_collapse, ("stage_1b", "stage_2")),
    LintSpec("grant_boundary", lint_grant_boundary, ("stage_4",)),
    LintSpec("grant_bucket", lint_grant_bucket, ("stage_4", "blocks")),
    LintSpec("research_summary_call_failed", lint_research_summary_call_failed, ("stage_4_5",)),
    LintSpec("span_count", lint_span_count, ("stage_4", "blocks")),
    LintSpec("role_consistency", lint_role_consistency, ("stage_4",),
             optional=("table_rows",)),
    LintSpec("fanout_cell_residue", lint_fanout_cell_residue, ("stage_4", "table_rows")),
    LintSpec("identical_rendered_rows", lint_identical_rendered_rows,
             ("stage_4", "table_rows")),
    LintSpec("split_child_unsourced", lint_split_child_unsourced, ("stage_4",),
             optional=("table_rows",)),
    LintSpec("record_boundary", lint_record_boundary, ("stage_4",)),
    LintSpec("record_cut_in_two", lint_record_cut_in_two, ("stage_4",)),
    LintSpec("citation_field_dropped", lint_citation_field_dropped, ("stage_4", "blocks")),
    # `blocks` reads the same docx as `table_rows`, as for junk_or_header_row.
    LintSpec("group_header_context", lint_group_header_context, ("stage_4", "table_rows"),
             optional=("blocks", "stage_6_report")),
    LintSpec("orphaned_fragments", lint_orphaned_fragments, ("stage_3b",)),
    LintSpec("stage4_unplaced_items", lint_stage4_unplaced_items, ("stage_4",)),
    LintSpec("summary_unsupported_claim", lint_summary_unsupported_claim,
             ("stage_4_5", "stage_4"), optional=("source_lines",)),
    LintSpec("owner_attribution", lint_owner_attribution, ("stage_4", "blocks")),
    LintSpec("citation_grounding", lint_citation_grounding, ("stage_5d",)),
    LintSpec("shattered_prose", lint_shattered_prose, ("stage_4", "blocks")),
    # `deleted_as_written` is the same docx's tracked deletions, as for
    # protected_data_in_output, with each sub-point paragraph cut of its
    # line's restatement read as the line it was written from (#1205), so a
    # source line split between the two is found in one place;
    # `subpoints` says whose each tracked-deleted sub-point among them is,
    # so it counts for its own entry.
    LintSpec("source_line_coverage", lint_source_line_coverage, ("source_lines", "blocks"),
             optional=("deleted_as_written", "stage_1a", "stage_3b", "table_rows", "stage_4_5",
                       "subpoints")),
    LintSpec("appointment_title_overlong", lint_appointment_title_overlong, ("stage_4",)),
    # `blocks` and `subpoints` read the same docx as `table_rows`, as for
    # offschema_fields: where else a stated grant value reaches the reader.
    LintSpec("grant_facts", lint_grant_facts, ("stage_4", "table_rows"),
             optional=("blocks", "subpoints")),
    LintSpec("licensure_fallback_truncated", lint_licensure_fallback_truncated,
             ("stage_4", "table_rows")),
    LintSpec("footer_in_record", lint_footer_in_record, ("stage_4",)),
    LintSpec("glyph_field", lint_glyph_field, ("table_rows",), optional=("stage_4",)),
    LintSpec("stage2_unaccounted", lint_stage2_unaccounted, ("stage_2",)),
    LintSpec("record_date_shift", lint_record_date_shift, ("stage_2",)),
    LintSpec("header_consumed_record", lint_header_consumed_record, ("stage_2",),
             optional=("blocks",)),
    LintSpec("stage2_text_break", lint_stage2_text_break, ("stage_2",),
             optional=("stage_1a", "blocks")),
    LintSpec("stage2_span_overlap", lint_stage2_span_overlap, ("stage_2",)),
    LintSpec("cross_entry_value", lint_cross_entry_value, ("stage_4",),
             optional=("stage_3b",)),
    # `table_rows` and `blocks` read the same docx; neither gates the row.
    LintSpec("session_title_missing", lint_session_title_missing, ("stage_4",),
             optional=("table_rows", "blocks")),
    LintSpec("journal_name_joined", lint_journal_name_joined, ("stage_4",)),
    LintSpec("group_credit_dropped", lint_group_credit_dropped, ("stage_4", "blocks")),
    # `blocks` reads the same docx as `table_rows`, as for junk_or_header_row.
    LintSpec("institution_cleaned_name", lint_institution_cleaned_name,
             ("stage_5b", "table_rows"), optional=("blocks",)),
    LintSpec("renderer_row_missing", lint_renderer_row_receipts, ("stage_6_report",),
             optional=("stage_4",)),
    # `blocks` reads the same docx as `table_rows`, as for junk_or_header_row.
    LintSpec("mentee_field_incomplete", lint_mentee_field_incomplete, ("table_rows",),
             optional=("blocks",)),
    LintSpec("pinned_heading_empty", lint_pinned_heading_empty, ("stage_3b", "stage_3a")),
    LintSpec("open_end_unsupported", lint_open_end_unsupported, ("stage_4", "blocks")),
    # `blocks` reads the same docx as `table_rows`, as for junk_or_header_row.
    LintSpec("cross_section_duplicate", lint_cross_section_duplicate, ("stage_4", "table_rows"),
             optional=("blocks",)),
    LintSpec("degree_row_not_degree", lint_degree_row_not_degree, ("table_rows",)),
    LintSpec("licensure_row_not_licence", lint_licensure_row_not_licence, ("table_rows",),
             optional=("stage_4",)),
    # The same views as dedup_drops, so the two never name the same drop.
    LintSpec("dedup_merged", lint_dedup_merged, ("stage_6_report",),
             optional=("blocks", "stage_5d")),
    LintSpec("stage3b_duplicate_drops", lint_stage3b_duplicate_drops, ("stage_3b",)),
    LintSpec("fanned_mentee_records", lint_fanned_mentee_records, ("stage_4",)),
    # `deleted_blocks` and `subpoints` read the same docx as `blocks`, as for
    # protected_data_in_output and source_line_coverage.
    LintSpec("tracked_only_text", lint_tracked_only_text, ("stage_4", "blocks"),
             optional=("deleted_blocks", "subpoints")),
    LintSpec("teaching_records_merged", lint_teaching_records_merged, ("stage_5d",)),
)

#: The views read from the stage-6 docx.
_DOCX_VIEWS = frozenset(view for view, label in _VIEW_LABELS.items() if label == "stage_6_docx")
#: Lints that read no stage-6 docx, by any input: the registry rows with no
#: docx view, and two of the hand-dispatched gates (no_output reads the docx's
#: path). A reviewer's corrected copy cannot change what they find, so its
#: doctor re-run (#1654) compares them with nothing: a difference there is the
#: re-run's inputs (no prompt logs, no PDF-converted source), not the review.
DOCUMENT_INDEPENDENT_LINTS = frozenset(
    {spec.lint_id for spec in LINT_REGISTRY if not _DOCX_VIEWS & {*spec.inputs, *spec.optional}}
    | {"owner_contact_missing", "pipeline_errors_present"})


def _build_metrics(views: dict) -> dict:
    """Batch-trend numbers, as distinct from the per-run findings above
    (#816): things that are true of the PIPELINE in general -- how big the
    Appendix usually runs, how often stage 3b falls back to default codes --
    belong in a trend line, not a per-run WARN. `output_hygiene`'s appendix
    count, `table_shape`'s honors-malformed-row count and
    `taxonomy_code_coverage`'s unrouted-code counts fired on 37, 24 and 10 of
    40 runs respectively in the 2026-09-11 batch and carried no per-run
    information (#438's class) -- their lints now report those numbers here
    instead of in a WARN, alongside three metrics with no lint of their own
    yet (`stage3b_fallback_ratio` from #810, `t_validation_yield` and
    `fragment_reconnection_yield` and `total_post_corrections` from #818).

    Corpus-outlier promotion (the p75/p90 convention #438 introduced for
    `missed_headers`) is explicitly OUT of scope here -- that is a batch-
    layer concern over many runs' worth of these numbers, not something one
    run's doctor call can compute. Numbers only, no severity.

    Every number is read from the artifact directly or from a function a
    finding above already calls (`appendix_entry_count`, `honors_table_
    totals`, `unrouted_code_counts`, `stage3b_fallback_ratios`,
    `compute_metrics`) -- never a second definition of the same predicate
    (§1.5). A metric whose inputs are absent, or whose denominator is 0, is
    simply omitted rather than reported as a misleading 0. Each of the four
    sections below (appendix, honors tables, stage-3b-derived, source
    coverage) is independent and individually guarded: a stage_3b shaped
    nothing like the real artifact drops only the stage-3b-derived metrics,
    not the appendix or coverage ones computed from other views -- run_doctor()
    additionally wraps the whole call, but that would discard every metric
    over one bad section rather than just the section that broke."""
    metrics: dict[str, object] = {}
    blocks = views.get("blocks")
    stage_3b = views.get("stage_3b")

    try:
        if blocks is not None:
            appendix_entries = appendix_entry_count(blocks)
            if appendix_entries is not None:
                metrics["appendix_entries"] = appendix_entries
                if isinstance(stage_3b, dict):
                    classified = len(stage_3b.get("entries") or [])
                    if classified:
                        metrics["appendix_share"] = round(
                            appendix_entries / classified, 4)
    except Exception:
        logger.exception("run_doctor: appendix metrics crashed")

    try:
        table_rows = views.get("table_rows")
        if table_rows is not None:
            malformed, total = honors_table_totals(table_rows)
            if total:
                metrics["honors_malformed_rows"] = malformed
                metrics["honors_rows"] = total
    except Exception:
        logger.exception("run_doctor: honors-table metrics crashed")

    try:
        if isinstance(stage_3b, dict):
            unrouted = unrouted_code_counts(stage_3b)
            if unrouted:
                metrics["unrouted_code_entries"] = unrouted

            ratios = stage3b_fallback_ratios(stage_3b)
            if ratios:
                metrics["stage3b_fallback_ratio"] = round(max(ratios.values()), 4)

            stats = stage_3b.get("meta") or {}
            stats = stats.get("stats") or {} if isinstance(stats, dict) else {}
            tv = stats.get("t_validation") or {}
            reviewed = tv.get("t_entries_reviewed") if isinstance(tv, dict) else None
            if reviewed:
                metrics["t_validation_yield"] = round(
                    tv.get("t_entries_reclassified", 0) / reviewed, 4)
            corrections = stats.get("total_post_corrections")
            if isinstance(corrections, int) and not isinstance(corrections, bool):
                metrics["total_post_corrections"] = corrections
            # #1256: the share of tagged fragments whose text their parent holds, not of tags.
            entries = stage_3b.get("entries") or []
            fragments = [i for i, e in enumerate(entries) if isinstance(e, dict) and e.get("is_fragment")]
            if fragments and all(isinstance(e, dict) for e in entries):
                metrics["fragment_reconnection_yield"] = round(
                    sum(fragment_text_in_parent(entries, i) for i in fragments) / len(fragments), 4)
    except Exception:
        logger.exception("run_doctor: stage3b-derived metrics crashed")

    try:
        source_lines, stage_1a, stage_2 = (
            views.get("source_lines"), views.get("stage_1a"), views.get("stage_2"))
        if source_lines is not None and stage_1a is not None and stage_2 is not None:
            metrics["source_coverage_pct"] = compute_metrics(
                source_lines, stage_1a, stage_2)["text_coverage_pct"]
    except Exception:
        logger.exception("run_doctor: source-coverage metric crashed")

    return metrics


def _run_hand_dispatched_gates(views: dict, paths: dict, uid: str,
                               unreadable: dict[str, str],
                               findings: list[dict], ready: Callable[..., bool]) -> None:
    """The three hard-fail gates `run_doctor()` dispatches by hand rather
    than through `LINT_REGISTRY`, because none of them fits `_ready()`'s
    "this exact loaded artifact is present" convention: owner_contact_missing
    and pipeline_errors_present each read a DIFFERENT completeness condition
    (see their own comments below), and no_output's three inputs are
    artifact PATHS, never loaded content. Split out of `run_doctor()` (round-2
    N1, a pure move: same bodies, same call sites, only the disclosure length
    changes) so that function stays at a glance-able size."""
    stage_2, stage_3b, stage_4 = views["stage_2"], views["stage_3b"], views["stage_4"]
    # score_cv_owner caps at 25 for an ABSENT *_fields.json as well as an empty
    # cv_owner name, so this lint breaks the house "missing artifact -> skip"
    # convention: skipping the absent case would report the more broken run
    # more quietly (#437). It still skips for a run that never reached stage 4
    # -- an incomplete or wrong-uid run has no owner name yet, and the batch
    # runner doctors CVs whose pipeline returned rc!=0.
    if stage_4 is not None or any(paths[k] for k in _DELIVERABLE):
        _run_lint("owner_contact_missing", lint_owner_contact_missing,
                  (stage_4, uid, unreadable.get("stage_4")), findings)
    else:
        ready("owner_contact_missing", stage_4=stage_4)
    # The error scan covers exactly the JSON the DEPLOYED scorer globs:
    # quality_score_service copies *_entries/_classified/_fields.json into the
    # dir it scores, which are stage_2/stage_3b/stage_4 here. It scans whatever
    # subset of those loaded rather than requiring all three -- the scorer
    # scans whatever landed too, so an absent artifact must not hide a fatal
    # recorded in another. `ready` still reports the skip when none loaded, so
    # absent stays INFO and unreadable stays ERROR under real loader labels.
    scored_artifacts = {label: data for label, data in (
        ("stage_2", stage_2), ("stage_3b", stage_3b), ("stage_4", stage_4))
        if data is not None}
    if scored_artifacts:
        _run_lint("pipeline_errors_present", lint_pipeline_errors,
                  (scored_artifacts,), findings)
    else:
        ready("pipeline_errors_present", stage_2=stage_2, stage_3b=stage_3b,
              stage_4=stage_4)

    # no_output (#745): a third hand-dispatched hard-fail gate, alongside the
    # two above. Booleans, not loaded content -- `paths[...]` truthiness is
    # exactly "does this file exist", which is what the gate asks -- so it
    # cannot go through LINT_REGISTRY/`_ready()`, the same reason
    # owner_contact_missing/pipeline_errors_present don't either. It does not
    # replace the render lints' own per-artifact "skipped: missing
    # stage_6_docx"/"missing stage_6_report" INFO -- both still fire.
    _run_lint("no_output", lint_no_output,
              (bool(paths["stage_4"]), bool(paths["stage_6_docx"]),
               bool(paths["stage_6_report"])), findings)


class ReviewCaller(NamedTuple):
    """What a caller that may have to give a paid review up passes in: the
    usage, which it reads even then, and what to call before each model call
    (it raises to stop them)."""
    usage: LlmUsage
    check: Callable[[], None]


def _run_model_review(on: bool, views: dict[str, object], findings: list[dict],
                      ready: Callable[..., bool], caller: ReviewCaller | None) -> dict | None:
    """Lint 14bi, dispatched by hand after the gates: only the caller knows
    whether this run may pay for model calls. Off, it records its skip and
    returns None; on, what its calls cost, for the run's total and the
    report (prompt fingerprint and stage: CODING_STANDARDS §5.12)."""
    if not on:
        _run_lint("model_review", lint_model_review, [{}, "", None, None], findings)
        return None
    from unified_pipeline.llm_client import LlmUsage, call_llm  # the client only when it is used

    usage = caller.usage if caller else LlmUsage()
    check = caller.check if caller else lambda: None

    def review_call(stage: str, messages: list[dict]) -> dict:
        check()
        # A cut-off reply is parsed as far as it goes, as before truncation raised.
        return call_llm(stage, messages, keep_truncated=True, cancel_check=check)

    if ready("model_review", stage_2=views["stage_2"], stage_6_docx=views["review_text"]):
        _run_lint("model_review", lint_model_review,
                  [views["stage_2"], views["review_text"], review_call, usage], findings)
    return {"stage": MODEL_REVIEW_STAGE, "prompt_sha256": REVIEW_PROMPT_SHA256,
            "cost": round(usage.cost, 6), **usage.token_totals()}


def findings_payload(findings: list[dict]) -> dict[str, object]:
    """The report's keys that follow from its findings. A caller that changes
    a report's findings rebuilds these with it."""
    counts = {severity: 0 for severity in SEVERITY_ORDER}
    for f in findings:
        counts[f["severity"]] += 1
    return {
        "findings": findings,
        "counts": counts,
        "worst_severity": next((s for s in SEVERITY_ORDER if counts[s]), None),
        # Each fired lint's hand-checked precision from doctor/PRECISION.md
        # (#819): doctor.tsv and the Teams card print it next to the lint name.
        "lint_precision": precision_payload(f["lint"] for f in findings),
    }


def _as_repaired(stage4: dict | None, changes: dict | None) -> dict | None:
    """Stage 4 as the automatic repair left its entries: corrected ones with
    their new code and fields, removed duplicates gone. The document was
    rendered from those; `section_lost` read against the old ones calls a move
    out of a wrong section, or a corrected licence, a loss. The lints that ask
    what stage 4 extracted keep stage 4's own entries."""
    if stage4 is None or not changes or not changes["document_changed"]:
        return stage4
    corrected = {str(entry.get("element_idx_start")): entry for entry in changes["entries"]}
    removed = {str(op.get("entry")) for op in changes["operations"] if op.get("op") == "delete_entry"}
    entries = [{**entry, **corrected.get(idx, {})} for entry in stage4["entries"]
               if (idx := str(entry.get("element_idx_start"))) not in removed]
    return {**stage4, "entries": entries}


def run_doctor(root: Path, uid: str, source: Path | None = None,
               prompt_log_dir: Path | None = None, *, model_review: bool = False,
               review_caller: ReviewCaller | None = None) -> dict:
    """Run every lint whose artifacts exist under root for this document uid.
    ``prompt_log_dir`` is the run's prompt-log directory, when the caller has
    it; `llm_fallback_served` reads it for the stages no artifact covers.
    ``model_review`` runs lint 14bi, the one lint that calls a model and so
    costs money; the report's "model_review" key says what it cost (None when
    off), and ``review_caller`` lets a caller stop it. The caller copies its context into the thread this runs on, so the
    calls' prompt logs land in the run's own directory.
    Never raises on missing/unreadable artifacts, never raises out of a lint
    (`_run_lint` turns that into an ERROR finding) and never calls sys.exit
    — the backend calls this in-process; the CLI wraps it."""
    root = Path(root)
    paths = {key: _find_artifact(root, uid, key) for key in _ARTIFACTS}
    source_path = Path(source) if source else _find_source(root, uid)

    # Artifacts that exist but failed to load or validate, keyed by the label
    # their loader passed to _note -- which MUST match the input kwarg name _ready() checks
    # (so a None input is traced back to a broken file vs a genuinely absent
    # one). The source docx feeds two independent readers; they take separate
    # labels so a reader that fails alone is attributed to the right lint.
    unreadable: dict[str, str] = {}
    def _note(label, detail):
        unreadable[label] = detail

    views: dict[str, object] = {
        key: _load_json(paths[key], key, _note, _ARTIFACTS[key])
        for key in _JSON_ARTIFACTS}
    views["stage_4_as_repaired"] = _as_repaired(views["stage_4"], views["repair_changes"])
    # One read of the source docx feeds both views: the flat lines are the
    # block-tagged lines with the tag dropped.
    source_block_lines = (_try(lambda: iter_source_block_lines(str(source_path)), "source", _note)
                          if source_path else None)
    views["stage_errors"] = _load_stage_errors(stage_errors_path(root, uid), _note)
    views["prompt_log_fallbacks"] = prompt_log_fallback_served(prompt_log_dir)
    views["source_block_lines"] = source_block_lines
    views["source_lines"] = (None if source_block_lines is None
                             else [line for _, line in source_block_lines])
    views["candidates"] = (_try(lambda: iter_header_candidates(str(source_path)), "candidates", _note)
                           if source_path else None)
    views["blocks"] = (_try(lambda: read_docx_blocks(str(paths["stage_6_docx"])), "stage_6_docx", _note)
                       if paths["stage_6_docx"] else None)
    views["deleted_blocks"] = (_try(lambda: read_docx_blocks(str(paths["stage_6_docx"]), deleted=True),
                                    "stage_6_docx", _note)
                               if paths["stage_6_docx"] else None)
    views["subpoints"] = (_try(lambda: read_docx_subpoints(str(paths["stage_6_docx"]),
                                                           views["stage_6_report"]),
                               "stage_6_docx", _note)
                          if paths["stage_6_docx"] else None)
    views["deleted_as_written"] = as_written_deletions(views["deleted_blocks"],
                                                       subpoint_placements(views["stage_6_report"]))
    views["table_rows"] = (_try(lambda: read_docx_table_rows(str(paths["stage_6_docx"])), "stage_6_docx", _note)
                           if paths["stage_6_docx"] else None)
    views["review_text"] = (_try(lambda: read_docx_review_text(str(paths["stage_6_docx"])), "stage_6_docx", _note)
                            if model_review and paths["stage_6_docx"] else None)

    findings: list[dict] = []
    ready = partial(_ready, unreadable=unreadable, findings=findings)

    for spec in LINT_REGISTRY:
        inputs = {_VIEW_LABELS[view]: views[view] for view in spec.inputs}
        if ready(spec.lint_id, **inputs):
            _run_lint(spec.lint_id, spec.rule,
                      [views[view] for view in spec.inputs + spec.optional], findings)

    _run_hand_dispatched_gates(views, paths, uid, unreadable, findings, ready)
    review_cost = _run_model_review(model_review, views, findings, ready, review_caller)

    try:
        metrics = _build_metrics(views)
    except Exception:
        logger.exception("run_doctor: metrics computation crashed for %s", uid)
        metrics = {}

    return {
        "document_uid": uid,
        "root": str(root),
        "artifacts": {
            "source": str(source_path) if source_path else None,
            **{key: str(p) if p else None for key, p in paths.items()},
        },
        **findings_payload(findings),
        "metrics": metrics,
        "model_review": review_cost,
    }


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("root", help="run outputs root (contains the stage_* dirs)")
    parser.add_argument("uid", help="document uid (artifact filename prefix)")
    parser.add_argument("--source", help="source .docx (default: <root>[/uploads]/<uid>*.docx)")
    parser.add_argument("--out", help="report file (default: <root>/<uid>_doctor.json)")
    parser.add_argument("--prompt-logs", help="the run's prompt-log directory, for llm_fallback_served")
    parser.add_argument("--model-review", action="store_true",
                        help="also run lint 14bi, which calls a model (paid; AWS credentials needed)")
    args = parser.parse_args(argv)

    # Advisory pre-check only: fail fast with a clear message BEFORE the slow
    # docx parsing if the target is already unwritable. It is NOT the
    # correctness guarantee -- the file can still turn unwritable between here
    # and the write (TOCTOU), so the write below is wrapped in its own guard.
    out_path = Path(args.out) if args.out else Path(args.root) / f"{args.uid}_doctor.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() and not os.access(out_path, os.W_OK):
        parser.error(f"output path not writable: {out_path}")

    payload = run_doctor(Path(args.root), args.uid,
                         Path(args.source) if args.source else None,
                         Path(args.prompt_logs) if args.prompt_logs else None,
                         model_review=args.model_review)

    report_json = json.dumps(payload, indent=2)
    if len(report_json.encode("utf-8")) > MAX_REPORT_BYTES:
        logger.warning("doctor report exceeds %d bytes; truncating to %d "
                       "findings", MAX_REPORT_BYTES, MAX_REPORT_FINDINGS)
        payload["findings"] = payload["findings"][:MAX_REPORT_FINDINGS]
        payload["findings_truncated"] = True
        report_json = json.dumps(payload, indent=2)
    try:
        out_path.write_text(report_json, encoding="utf-8")
    except OSError as e:
        print(f"error: could not write report to {out_path}: {e}",
              file=sys.stderr)
        sys.exit(2)

    print(f"run doctor: {args.uid}")
    for f in payload["findings"]:
        print(f"  [{f['severity']}] {f['lint']}: {f['message']}")
        for line in f["evidence"][:3]:
            print(f"      - {line}")
    counts = payload["counts"]
    print(f"\n{counts['ERROR']} error(s), {counts['WARN']} warning(s), "
          f"{counts['INFO']} info -> {out_path}")
    sys.exit(1 if counts["ERROR"] or counts["WARN"] else 0)


if __name__ == "__main__":
    main()
