"""Stage 4 submodules, split by separation of concerns (#498).

`stage_4_field_extractor.py` remains the entry point and the public import
surface; these modules hold the implementation it calls into.

    schemas.py     per-code field schemas, descriptions, taxonomy labels
    extraction.py  LLM prompts, batch dispatch, and the recovery pass
    coercion.py    value coercion and normalisation of extracted fields
    owner_name.py  CV owner name extraction, owner-location inference, and
                   the header/footer owner-contact entry (#1655)
    error_codes.py the error strings written onto an entry; imports nothing,
                   so the scorer can read them without loading `extraction`
    year_groups.py re-dates "MM-DD:" lines from their "YYYY:" group
                   heading; imports nothing
    grounding.py   removes the values a group reply gave one entry from
                   another entry's text (#1575); imports nothing
    source_dates.py holds a stored date to what the entry's own line and
                   its table header state (#1342); imports no stage-4
                   module, and `core/` for the open-year reader it shares
                   with stage 6
    template_answers.py fills a blank field with the answer beside a
                   template label the source wrapped over two lines (#2068);
                   imports no stage-4 module, and `core/` for the label reader

Dependencies run one way and must keep doing so. `extraction` imports from
`schemas`, `coercion`, `owner_name`, `error_codes`, `year_groups`,
`grounding`, `source_dates` and `template_answers`; those import nothing from each other, except that `coercion`
reads a mistyped year the way `grounding` does (#1840), so `grounding` must
keep importing nothing. Nothing here may import `stage_4_field_extractor`
-- that module imports these, so a back-edge is an import cycle and fails at
load, not at extraction.
"""
