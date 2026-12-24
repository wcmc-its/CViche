"""Post-render repairs: fix in the finished WCM document what the Run Doctor
can locate.

Two repairs live here. The first fixes what a lint finds and the fix for which
is unambiguous (#1389, Phase A):

    protected_data.py  remove protected personal data the render still carries

It runs at the end of stage 6 (`stage_6_word_template.run_stage6`,
behind its `repair_protected_data` flag), so both drivers get it and the
document a driver uploads is the repaired one. It re-runs the lint it acts
on and reports what is left; it never claims a fix the lint does not see.

The second, the automatic repair, corrects the entries the document was
rendered from and renders again, for what the doctor's model review found:

    auto_repair.py     the loop: ask the model, check, render, take back what
                       did harm (`repair_cv`)
    prompts.py         what the model is asked
    findings.py        the doctor's findings as the model reads them
    entry_ops.py       the corrections it may make, and the checks each passes
    facts.py           what counts as stated by the source CV
    employer_place.py  a place written into an employer's name
    render_checks.py   what a corrected render lost or moved
    docx_text.py       a Word document as text

It runs in the web app only, between the doctor and "complete"
(`web_interface/backend/app/pipeline/run_repair.py`); the CLI never runs the
doctor, so never this. The caller hands it the renderer and the model call.

Dependencies run one way: this package may import `unified_pipeline.doctor`
(the lint vocabulary it acts on) and `unified_pipeline.stage6` (the policy
those lints share), never `stage_6_word_template`, `run_doctor`,
`quality_score` or anything under `web_interface/`. `run_stage6` imports it
lazily, at call time, so the edge from `stage_6_word_template` is not a
load-time cycle through `doctor/lints/extraction.py`, which imports it.
"""
