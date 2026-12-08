# Doctor coverage contract

Which kinds of defect the run doctor can see, and how well it sees them held out. Asked for in #1588: the doctor grew one incident detector at a time, and nobody could say which kinds of defect it covers at all. `PRECISION.md`, beside this file, answers "how often is a lint right"; this file answers "what does no lint look at".

## How to read the matrix

- **Rows** are the defect type: missing (content the CV has and the document lacks), invented (content the document has and the CV lacks), wrong value, wrong place, duplicated, malformed (the content is there but broken: a raw line in a cell, prose cut into bullets, page furniture as a record), and privacy (protected or third-party personal data printed).
- **Columns** are the level: section, entry (a stage-2/3b entry: one heading's block, or one line of it), record (one record inside an entry), field (one value inside a record).
- **A covered cell** gives held-out recall as caught / verified findings in that cell, on the YUYVIG v2 labels (`_labels_yuyvig_v2`, 37 runs, 444 findings), and the lints that caught them. The runs are held out for every lint written before 2026-10-08 and for `source_line_coverage`, whose thresholds were fitted on the EBYSBC/s7ab/pilot farm. The doctor PRs merged on 2026-10-08 (`owner_attribution`, `citation_grounding`, `shattered_prose`, and #1607 and #1611's changes to `year_not_in_source`, `span_count` and `dedup_drops`) were written from these runs, so what they add is in-sample (`PRECISION.md`, YUY-HO). "Caught" is the YUY-HO definition in `PRECISION.md`: the YUYVIG verifier credited the dev-259 doctor (yes or partial), or a finding of origin/dev `8e29dd24`'s doctor names the finding's entry (`scripts/doctor_vs_autopsy.py`). The figure in brackets is the same without `source_line_coverage` (#1588), which this contract's PR adds; its gains are index matches and can credit a hit on the right entry for another reason.
- **BLIND** means held-out findings sit in the cell and no lint caught one, or no lint looks at the cell and an autopsy found the shape, or no held-out finding sits in the cell and the mutation harness's synthetic defects in it were all missed ("Mutation catch rates" below). Each BLIND cell has one sentence under "Not checked", for the reader of the document.
- **unmeasured** means a lint looks at the cell, but no held-out finding sits in it, so its held-out recall is unknown. The mutation harness measures these on a synthetic run instead; see "Mutation catch rates" below.
- **no class** means no autopsy class maps to the cell and no lint looks at it. It is not a blind spot anyone has seen; a defect of that shape would be one.

The level of a finding was assigned by the issue it cites, one cell per issue (the class map below); a finding marked NEW was read and placed by hand where its report names the shape, otherwise by the stage the verifier blamed (3b: wrong place / entry, 4: wrong value / field, 6: malformed / field, 2 and 1a: malformed / record). A cell is therefore approximate where one issue holds two shapes: #666 holds a few duplicates kept beside its distinct records dropped, and #985 a few header rows rendered as records beside its lost context.

## Matrix

| type | section | entry | record | field |
|---|---|---|---|---|
| missing | unmeasured: `section_lost`, `dead_sections`, `table_lost`, `segmentation` | BLIND: 0 / 1 synthetic mutation ([`MUTATIONS.md`](MUTATIONS.md)), no held-out finding; `unrendered_records` and `classified_unrendered` look at it, `segmentation` is not exercised there | 27 / 52 (22): `dedup_drops`, `identical_rendered_rows`, `multi_record_coverage`, `source_line_coverage`, `duplicate_records`, `group_header_context` | 32 / 80 (29): `junk_or_header_row`, `group_header_context`, `source_line_coverage`, `offschema_fields`, `under_extraction`, `multi_record_coverage` |
| invented | BLIND: 1 / 20, an incidental `python_repr_in_output`; `summary_unsupported_claim` caught none | BLIND | 2 / 6 (2): `owner_attribution` | 7 / 17 (4): `source_line_coverage`, `citation_grounding`, `date_cell_shape` |
| wrong value | no class | no class | unmeasured: `teaching_postcheck` | 29 / 81 (27): `role_consistency`, `span_count`, `year_not_in_source`, `date_cell_shape`, `identical_rendered_rows`, `grant_boundary`, `source_line_coverage`, `grant_facts` |
| wrong place | 1 / 1 (1): `segmentation_collapse` | 22 / 92 (20): `section_consistency`, `junk_or_header_row`, `stage6_render_warnings`, `source_line_coverage` | 7 / 18 (7): `stage6_render_warnings` (reroute and Appendix shapes), `section_consistency` | 12 / 17 (12): `contact_slot_lost`, `offschema_fields`, `junk_or_header_row`; `grant_facts` (`wrong_slot`) looks at it, not scored against these labels |
| duplicated | no class | no class | 4 / 7 (4): `duplicate_records`, `fanout_cell_residue`, `teaching_postcheck`, `section_consistency` | BLIND: 0 / 1 synthetic mutation ([`MUTATIONS.md`](MUTATIONS.md)), no held-out finding; `fanout_cell_residue` looks at it |
| malformed | BLIND: 0 / 2 | no class | 8 / 23 (8): `teaching_postcheck`, `multi_record_coverage`, `shattered_prose` | 3 / 25 (3): `section_lost`, `classified_unrendered`, `identical_rendered_rows` |
| privacy | no class | no class | no class | BLIND: 0 / 3; `protected_data_in_output` caught none |

All cells together: 155 of 444 (35%) with `source_line_coverage`, 140 without; HIGH 25 of 53 (20 without). Of the 4 cells no held-out finding sits in, the mutation harness measures three on synthetic defects: missing / section caught 1 of 1 and stays unmeasured; missing / entry and duplicated / field caught 0 of 1 each and are BLIND. Wrong value / record has no mutation yet and stays unmeasured.

`grant_facts` (#1588, `PRECISION.md` GF-1 and GF-2) reads three cells at the level of one fact, a grant's number or dollar amount: wrong value / field (`value_not_in_source`, a value on a grant's table that its entry does not state), missing / field (`value_missing`, a value the entry states that the document does not show) and wrong place / field (`wrong_slot`, #1672: an amount the entry states, on the costs row of the other kind, such as a yearly figure under "Total award:"). It moves no cell's count. In wrong value / field it names UVZNIC-01 (#1575), which `year_not_in_source` already caught, now without depending on the copied values carrying a year. In missing / field its held-out hits sit on entries no label names (24 of 25 true on reading). In-sample, on the EBYSBC/s7ab/pilot farm, it adds YYVHNN-01 and YYVHNN-05. In wrong place / field, `wrong_slot` was not scored against the YUYVIG v2 labels; on reading it is 190 of 190 true on the #1243 farm (in-sample) and 23 of 23 on the S3 runs with a source docx, 14 of 14 on the one held-out CV it fires on.

`cross_entry_value` (#1575, `PRECISION.md` CEV-1) reads wrong value / field: a stage-4 date's year, amount, effort, grant number, grant role or person that its own entry's text lacks and another entry of the same stage-4 call states. It moves no count here. On the YUYVIG runs it names UVZNIC-01 and UVZNIC-09, which `year_not_in_source` already caught, now also by the amount, effort, role and mentee, and it fires on one unlabelled entry (ECXGAT 832). It is written from these runs, so the YUYVIG figures are in-sample. In the mutation harness it catches `swap_pi_and_coi`, which no lint caught before.

`session_title_missing` (#1346, `PRECISION.md` STM-1) reads two cells: missing / field (a Q2 session whose quoted title no field holds and the document does not show) and malformed / field (an R Title cell that is the raw source line, year included). It moves no count here: it was not scored against the YUYVIG v2 labels. On the YUYVIG runs it fires on 17 R rows and 1 Q2 entry, 17 of them true on reading.
`group_credit_dropped` (#1661, `PRECISION.md` GCD-1) reads missing / field: a group, consortium or study team that a citation's source byline credits and its rendered line leaves out or garbles. It moves no count here: its recall on the YUYVIG labels is not measured, and the NECRGC labels it catches (AOJEQD-01, QVAQGQ-10) are the ones it was written from.

`institution_cleaned_name` (#1257, `PRECISION.md` INST-1) reads missing / field (`qualifier_dropped`, `source_place_replaced`: words of the CV's institution or its city that the stage-5b name drops and the entry's row lacks) and malformed / field (`placeholder_name`, `address_in_cell`: an "Unknown" or a street address printed in the institution cell). It moves no count here: the YUYVIG v2 labels it reads by (SXPHOG-17) carry no entry index.

`dedup_drops` and `dedup_merged` read fewer drops since #2178 (2026-11-21). Two kinds of drop are no longer findings: one stage 6 writes as a tracked deletion after its kept entry, which is in the docx struck through and restored by Reject, and one it removes as bare field labels (#2183), which holds no value to lose. So some of what `dedup_drops` is credited with in the missing / entry cell above is now a loss the render shows, not one it hides. That cell's counts are from before that change and are not re-scored here (`PRECISION.md`, 2026-11-21).

`renderer_row_missing` (#534, `PRECISION.md` RRR-1) reads missing / entry, from stage 6's own bookkeeping rather than from the document's text: an entry a section was given that no row or Appendix line accounts for. A dedup decision excuses none: stage 6 dedups before it records what each section is given. It is linted on Honors, Memberships, Mentoring, Service, Licensure and Board Certification only. It moves no count here: it was not scored against the YUYVIG v2 labels, and the mutation harness has no receipt-wiping mutation yet.

`mentee_field_incomplete` (#1941, `PRECISION.md` MFI-1) reads missing / field, but of the submitter's input rather than a CViche defect: a mentee table field the WCM template asks for that the document leaves blank or "N/A", whether the CV gave none or a stage lost it. It moves no count here: no YUYVIG label is a template field the CV left empty.

`fanned_mentee_records` (#2067, `PRECISION.md` FMR-1) reads invented / entry: one mentee rendered as two or more mentee tables because stage 4 split a later job, training post or award off the mentee's line (HFQYOM CAZIMU-02). It moves no count here: it was not scored against the YUYVIG labels.

Privacy / field scope, decided in #1864 (2026-10-15): a congregation named inside a body record other than a membership (I) row is not protected data. That covers a membership or role stated in an honor, appointment, education or leadership row, and a congregation named as the venue of a talk or teaching session (K4, K5, R). Such text renders, and `protected_data_in_output` does not scan body sections for it by design. A miss there is not a blind spot in this cell. The census behind the decision found the membership shape 0 times in 206 labelled runs, and the venue shape 11 times.

## Mutation catch rates

[`MUTATIONS.md`](MUTATIONS.md), beside this file, is generated by `doctor/mutation_harness.py`. It injects one known defect at a time into a clean synthetic run (dropped record, shifted year, swapped PI and co-I, an entry in the wrong section, a truncated author list, #1575's values copied across entries, #1573's third-party paper as the owner's, and others), renders it with the real stage 6, and records which lint catches each. It reports the catch rate per cell of the matrix above. These are not held-out recall: each cell has one to four hand-made defects on a 13-entry CV, so a rate says whether the doctor can see that shape at all, not how often it does on real runs. `test_doctor_mutation_harness.py` runs it in CI: a cell whose rate falls below the recorded one fails, and a cell at 0% is reported, not failed. A cell with no held-out finding whose mutations were all missed is marked BLIND in the matrix on this synthetic evidence alone: missing / entry and duplicated / field, one hand-made defect each, both missed. A real run may differ either way; a held-out finding in the cell would replace the synthetic rate.

## Class map

Every autopsy class, by cell. EBYSBC's are `E1`..`E36` (`docs/analysis/AUTOPSY-EBYSBC-batch-2026-10-02.md`), s7ab's `s7ab-1`..`s7ab-21`, YUYVIG's `Y1`..`Y29` (its "Defect classes" table, in rank order), and NDMRSO's new classes `ND1`..`ND15`. The pilot, RCBKFG, X6, OIEPQD and EOAHMI autopsies file their classes under these ids or the issues below. The autopsy documents are local; a class is cited here by id only. E36 (the harness's own input conversion) is not a pipeline defect and has no cell.

| cell | classes | issues the YUYVIG findings cite |
|---|---|---|
| missing / section | none seen | |
| missing / entry | ND5 | |
| missing / record | E1, E4, E6, E27, s7ab-3, s7ab-4, s7ab-4b, s7ab-11, s7ab-17, s7ab-18, Y8, Y10, Y20, Y21, Y28, ND8, ND13 | #1243, #666, #1572, #1435, #1254, #1252 |
| missing / field | E3, E8, E12, E13, E14, E22, E23, s7ab-2, s7ab-5, s7ab-8, s7ab-12, s7ab-16, Y1, Y5, Y18, ND3 | #985, #1205, #817, #530, #1259, #212, #1576 |
| invented / section | Y4 | #1554 |
| invented / entry | s7ab-10 (a note rendered as a pending grant) | |
| invented / record | Y23 | #1573, #1251 |
| invented / field | E26, E33, Y15, Y22 | #1445, #1570 |
| wrong value / record | E20, s7ab-20, ND14 | |
| wrong value / field | E5, E9, E15, E19, E30, E31, E32, s7ab-1, s7ab-9, s7ab-13, s7ab-15, Y2, Y3, Y17, Y29, ND10 | #1403, #1245, #1342, #1257, #1226, #1571, #1575, #1584, #1578 |
| wrong place / section | E17, s7ab-6 | #916 |
| wrong place / entry | E11, s7ab-10, s7ab-14, Y9, Y11, Y12, Y13, Y14, Y24 | #312, #1580, #1577, #1344, #1581, #1415, #534, #1574, #1413 |
| wrong place / record | E7, E18, Y16, Y25 | #1579, #1428, #1439, #1438, #1436 |
| wrong place / field | E25, Y7 | #1222 |
| duplicated / record | E10, E16, E28, s7ab-19, Y19, ND2 | #446, #1433 |
| duplicated / field | E34 | |
| malformed / section | a YUYVIG finding marked NEW (a section's broken sort, HXBPCT-16) | #1582 |
| malformed / record | E24, E29, s7ab-7, Y26, ND7, ND12 | #1345, #1551, #1414, #1583, #986, #983, #1187 |
| malformed / field | E21, E35, Y6 | #1346, #829 |
| privacy / field | E2, s7ab-21, Y27, ND1 | #847 |

How to re-measure: score both arms with `scripts/doctor_vs_autopsy.py --json` over the YUYVIG farm (`PRECISION.md`, "How to re-measure"), then place each label finding in its cell by the issue map above and count a finding caught as defined under "How to read the matrix". The cell script used for this table was a one-off (local, beside the labels' converters); a PR that moves a cell re-runs it and updates the cell.

## Not checked

What the document's reader is told the doctor did not check, one sentence per BLIND cell. Faculty read these sentences, so each starts with "CViche", not "The doctor". `doctor/blind_spots.py` reads these bullets for the review copy's "not checked" group of its review notes (#1589); keep the shape "- `<type> / <level>`: <sentence>." and add or remove a bullet in the PR that changes a cell.

- `missing / entry`: CViche can miss a whole entry left out of a section when the rest of the section is there.
- `invented / section`: CViche doesn't check whether the research summary's claims are supported by your CV.
- `invented / entry`: CViche cannot see an entry it made up from a note or comment in your CV.
- `duplicated / field`: CViche doesn't check for the same detail, such as a title, repeated within one entry.
- `malformed / section`: CViche doesn't check the order of entries within a section.
- `privacy / field`: CViche cannot reliably see other people's personal details, such as a family member's name, printed in the document.
