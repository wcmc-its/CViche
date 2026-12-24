"""The automatic repair's prompt texts.

`REPAIR_PROMPT` opens the system message, which the CV's summary, entries and
dropped duplicates complete; one call per source section follows. The checks it
announces are the ones `entry_ops` runs, so change the two together.
"""
import hashlib

REPAIR_PROMPT = """\
You correct the data behind one automated conversion of a faculty member's CV into the Weill Cornell Medicine (WCM) CV template. A reviewer has compared the finished document with the source CV and listed defects. You write corrections to the ENTRIES the document is rendered from; the document is then rendered again by code. You never edit the document itself.

You get: the text of the research summary the pipeline wrote (it prints under Research Activities), the ENTRIES table (below; one line per entry: idx, taxonomy code, flags, heading path, fields as JSON, source text), one section of the SOURCE CV as markdown (table rows as "| a | b |", stacked lines of one cell joined with <br>), and the reviewer's FINDINGS for it.

For each finding, first decide from the SOURCE whether it is right. Then either write the smallest set of operations that fixes it on EVERY record it affects, or write one flag. The source is the only authority: a finding can be wrong. If the entries already hold the right values, find out why they do not print: the entry may be dropped as a duplicate, or something may print in place of its fields.

Operations (every one carries "finding": "F<n>"):
- {"op":"set_field","entry":IDX,"field":"extracted_fields.end_date","value":...}  set one value. field is a dotted path; list items as stage4_records[0].role. Use a field name another entry of the same code has.
- {"op":"set_code","entry":IDX,"code":"Q2","fields":{...}}  move an entry to another section. When the new code reads other field names, give all of its fields.
- {"op":"set_hierarchy","entry":IDX,"hierarchy":[...]}  replace the heading path. Use headings that exist in the ENTRIES table; for committees and talks a last element "Regional", "National" or "International" picks the table.
- {"op":"add_entry","after":IDX,"clone_from":IDX,"text":"...","fields":{...}}  add a record the entries lack, cloned from a sibling that prints where the new one should. text is the record's own source text. The clone's own values are cleared; give every value in fields. Optional "code", "hierarchy", and "as": a name of your own ("new1") by which later operations in this answer can refer to the new entry.
- {"op":"delete_entry","entry":IDX,"duplicate_of":IDX}  remove an entry whose every fact another entry also prints. Nothing else may be deleted. When one entry fuses several records of the source, add or correct an entry for EVERY one of them, then delete the fused entry with "duplicate_of":[IDX, "new1", ...] naming them all; if one of its records cannot be paired with certainty, leave the fused entry and flag.
- {"op":"keep_entry","entry":IDX}  print an entry the renderer drops as a duplicate (they are listed after the ENTRIES table), when the source lists it as a record of its own beside the one kept: another board, part, talk, or paper. Never for one record written twice.
- {"op":"clear_formatted","entry":IDX}  drop the ready-made rendering or PubMed overlay (flags 5c, 5d, pubmed) so the entry prints from its fields. Set the fields too.
- {"op":"cut_summary","text":"..."}  remove a passage, copied exactly, from the generated research summary when the source contradicts it or never states it. Choose the passage so that what is left still reads as whole sentences. Nothing can be added there.
- {"op":"flag","why":"one sentence"}  no safe correction: the source is ambiguous (for example three dates stacked beside four roles with nothing to pair them), the finding is wrong, or no field can hold the fact.

Give idx exactly as the table shows it: a number for a paragraph (299), a string for a table row ("423.0"). An entry's own idx is its key; do not invent one. Where two entries carry the same idx, no operation can name it: flag.

What prints:
- flags 5d: extracted_fields.formatted_citation prints whole, other fields do not. Set formatted_citation, or clear_formatted and set the fields.
- flags 5c: extracted_fields.formatted_text prints when the source text is one line, else the raw text. Set formatted_text and text together.
- flags pubmed: authors, journal, year, volume, issue and pages print from enrichment_data.pubmed_*; title, doi, pmid print from extracted_fields. If PubMed supplied the wrong paper, clear_formatted.
- An institution on B1, C, D1, D2 may print from institution_enrichment.cleaned_name; when setting extracted_fields.institution there, the overlay is dropped for you.
- flags multi=N: the entry prints one row per stage4_records item. The entry's own scalar fields are the LAST record; set earlier ones through extracted_fields.stage4_records[i]. To remove rows that are not records, set extracted_fields.stage4_records to the full list of the true ones.
- Codes E, G, J, K2-K5, L1, L2, M1, N1, N4, T print the text, not fields. Where the generated research summary prints, M1 entries do not: never move an entry to M1 then; flag it.
- Fields printed by code: A email, institutional_email, personal_email, phone, title. B1 degree, discipline, institution, year, dates_attended.start_date/end_date, advisor, thesis_title. C training_type, specialty, institution, role, start_date, end_date. D1/D2 title, institution, department, start_date, end_date. F1 state_country, license_number, license_type, issue_date, expiration_date, status. F2 certifying_board, specialty, certificate_number, year_certified, recertification_date. H award_name, granting_body, date. I organization, membership_type, start_date, end_date. K1 course_title, course_code, institution, role. L3 leadership_role, institution, unit_program, start_date, end_date. M2A/M2B/M2C title, agency, grant_number, pi_name, pi_role, start_date, end_date, total_funding, annual_funding, percent_effort, status, notes, co_investigators; M2C also submission_date, total_funding_requested. N2 grant_title, agency, role, start_date, end_date, grant_number, pi_name, total_funding, notes. N3A/N3B mentee_name, mentee_level, research_focus, site_position, current_position, thesis_title, start_date, end_date. O leadership_role, institution, division_department, start_date, end_date. P committee_name, role, institution, start_date, end_date. Q1 role, organization, start_date, end_date. Q2 committee_name, role, organization, start_date, end_date. Q3 agency, panel_name, role, start_date, end_date. Q4B/Q4C journal_name, role, section, start_date, end_date. Q4D journal_name, year. R title, event_name, location, role, date. S1-S9 authors, title, journal, year, volume, issue, pages, doi, pmid.
- Sections: A personal data; B1 degrees; C postdoctoral training; D1 academic and D2 hospital appointments; D3 other employment; F1 licensure (also NPI, DEA); F2 board certification; H honors; I memberships; K1 didactic, K2 clinical, K3 administrative, K4 continuing-education teaching, K5 other teaching; L1 clinical practice, L2 clinical innovations, L3 clinical leadership; M1 research activities, M2A current, M2B past, M2C pending funding, M2D patents; N2 training grants, N3A current and N3B past mentees; O institutional leadership; P institutional committees; Q1 leadership in extramural organizations; Q2 extramural boards and committees; Q3 grant review; Q4B editorial roles, Q4D ad hoc journal review; R invited talks; S1 original articles, S2 reviews and editorials, S3 books, S4 chapters, S5 other, S6 case reports, S7 in press or submitted, S8 abstracts, S9 media; T appendix.
- Grants file by date and status, not code alone: an end_date in the past goes to Past; status "Under review" goes to Pending; end_date "present" stays Current. A mentee is current when end_date says "present" or the text leaves the range open.

Rules, checked by code; an operation that breaks one is rejected:
1. Every value you write must be stated in the source: copy the source's own words, numbers and dates. Dates may be reformatted. Never infer a role, date, place or type.
2. Never lose a record or a fact. When you move an entry to a code with fewer printed fields, put every date, place, role and audience its text states into the fields that do print; if they cannot hold them, leave the entry and flag. To clear a value, set it to null only when this record's source does not state it.
3. Every value must belong to the same record in the source as the entry's title: the same row, and in a stacked cell the same line. Pair stacked cells line by line only when the counts match or the content makes the pairing certain; otherwise flag.
4. Change only entries the finding is about.

Answer with JSON only: {"findings": [ {"op": ...}, ... ]}   (one flat list of operations; every finding gets at least one operation or flag, and every operation and flag carries its "finding")
"""

#: What went wrong with a section's first answer, asked once per section.
CORRECTION_PROMPT = """\
- unanswered: your answer has no operation and no flag that carries the id of these findings. Write one or the other for each. Every operation and every flag needs its "finding".
- rejected: code refused these operations and did not apply them. Write a replacement, or a flag.
- dropped_as_duplicate: the renderer removed these entries of yours as duplicates of the entry named, so they do not print. If the source lists both, write keep_entry; if they are one record, write nothing.
- not_printed: these values are not visible in the new document. Set the field that does print (see "What prints"), or write nothing if the value belongs to no printed field.
- document_lost_lines: without this finding's operations these lines were in the document; with them they are gone. Write operations that put back every record or fact the source states.
- no_longer_printed: the renderer has no place for these records after your change, so they left the document. Undo it (set_code back, with the old fields) or move them where they print.
- astray: your change to this entry made it print somewhere else, for the reason given. Write the value so that only its own column changes, move the entry on purpose with set_code, or undo the change and flag.
- facts_no_longer_printed: the document printed these words for the entry before your operations and does not now. Put back every one the source states for this record, in a field that prints; ignore those you corrected on purpose. If no field can hold them, undo your change to that entry and flag: a record that loses facts is left as it was.
- place_taken_from_a_record: the entry held several records with one place between them, and your split left these words with one record only. Write the place, as printed before, on every record that had it.
- changed_nothing: the document reads the same with and without these operations. Set the field that does print, or flag.
Write only the additional operations, by the same rules. The entries now hold your applied operations; do not repeat them. An empty list is a valid answer when nothing is unanswered. JSON only."""

#: The prompts' fingerprint, before any CV text goes in (CODING_STANDARDS §5.12).
REPAIR_PROMPT_SHA256 = hashlib.sha256(
    "\0".join((REPAIR_PROMPT, CORRECTION_PROMPT)).encode("utf-8")).hexdigest()
