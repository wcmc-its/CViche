"""Stage 3b LLM classification passes (#522).

Moved verbatim from `stage_3b_entry_classifier.py`: the batch classification
loop (`classify_entries_batch` with its #604/#605 helpers `_BatchStats`,
`_build_taxonomy_ref_for_batch`, `_classify_one_batch`, and
`group_entries_by_hierarchy`) and the post-classification passes that follow
it in `run_stage_3b` (`validate_t_classifications`, `reconnect_fragments`,
`detect_duplicates`).

The LLM-calling post-passes move here WITH the batch loop, not just the loop
itself, so that every `call_llm` call site of the stage lives in one module
and a test that stubs the LLM patches exactly one attribute,
`stage3b.classify.call_llm` (#496). Do not import `call_llm` into another
stage3b module.
"""

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import NamedTuple, TypedDict

from ..core.retired_taxonomy_codes import live_taxonomy_code
from ..core.source_placement import (
    APPENDIX_TAXONOMY_PREFIX,
    MENTEE_CODE_PREFIX,
    duplicate_key,
    filed_twice_by_the_cv,
    source_placement,
)
from ..llm.bedrock import LLMTruncatedError
from ..llm.retry import LLMOutageError
from ..llm_client import call_llm, split_on_truncation
from ..log_redaction import redacted_error_label
from .context import TaxonomyContext
from .fragment_merge import SKIP_ORGANIZATION, merge_into_parent
from .header_pin import is_note_not_record
from .io import GROUP_YEAR_KEY, _safe_float, taxonomy_code_set
from .prompt import (
    _CLASSIFICATION_SYSTEM_PROMPT_TEMPLATE,
    _PER_CV_USER_PREFIX,
    _T_VALIDATION_SYSTEM_PROMPT_TEMPLATE,
    CLASSIFICATION_RULES_VERSION,
    build_taxonomy_codes_for_prompt,
    per_cv_context_str,
)

logger = logging.getLogger(__name__)

# call_llm kwarg that drops the Bedrock cachePoint for one call (#50). The
# stage default (llm_config.yaml enable_prompt_caching: true) applies otherwise.
_NO_PROMPT_CACHE = {"enable_prompt_caching": False}

# Entries per classification call (classify_entries_batch's batch_size).
CLASSIFY_BATCH_SIZE = 15

# Taxonomy code prefixes for duplicate-pair resolution (see docs/CODING_STANDARDS.md §8.2):
# an "M"-series classification (grants etc.) is preferred over the unclassified "T" (Appendix) fallback.
# APPENDIX_TAXONOMY_PREFIX (defined in `core/source_placement.py`, which stage 6
# reads too) is also that fallback code itself: `_classify_one_batch` assigns it
# when the taxonomy context suggests no code to fall back to (#608).
M_SERIES_TAXONOMY_PREFIX = "M"

# Sentinel for "this entry carries no hierarchy path". A module constant --
# not a repeated string literal -- so the producer (group_entries_by_hierarchy
# below) and every consumer (stage_3b_entry_classifier.py's _classify_group,
# validate_t_classifications and _classify_one_batch's except path below)
# agree exactly: a typo in a literal copy on either side would silently
# produce a one-element hierarchy instead of failing at import time.
NO_HIERARCHY_KEY = "(no hierarchy)"

# Codes the T-validation gate may never move a T entry to. M1 (Research
# Activities) is consumed only by the stage 4.5 research summary, which
# paraphrases it, so a T entry recoded M1 (a website, a project note) renders
# nowhere: RGUNJV 3038/3040 and BMAMWE 1282.. lost 8 records this way
# (AUTOPSY-s7ab-batch-2026-10-02 class 11). Such an entry keeps T and reaches
# the Appendix instead.
T_VALIDATION_FORBIDDEN_CODES = frozenset({"M1"})

# Stage 2 can cut a mentee list's row in two: the numbered start, then the
# unnumbered rest ("Scholar Award  Attending physician, ..."). T-validation
# moves the rest to a mentee code while its reasoning calls it a fragment;
# recoded on its own it became a mentee row, and stage 4 took the person an
# award is named after as the mentee (#1702). It joins its row instead.
# (`MENTEE_CODE_PREFIX` is defined in `core/source_placement.py`.)
_ROW_NUMBER_RE = re.compile(r"\s*(\d{1,3})[.)]")  # used with .match: anchored
_FRAGMENT_REASONING_RE = re.compile("fragment", re.IGNORECASE)
ROW_CONTINUATION_TAG = "[T-validation: continues the numbered row before it]"
# A line between mentee rows n and n + 1 can only be row n's, so it joins row
# n even past an award line coded N4 (YIXQFB 2413), and a bare organisation
# name there is no sub-heading (YIXQFB 2564: row 27's employer). The merge's
# organisation guard is waived for that line alone.
BRACKETED_ROW_WAIVES = frozenset({SKIP_ORGANIZATION})


@dataclass
class _BatchStats:
    """One batch's contribution to classify_entries_batch's accumulators.

    _classify_one_batch returns one of these instead of mutating outer
    accumulator variables; classify_entries_batch sums them across batches.
    Field names mirror the loop-local variables the inline code used to
    increment (#604).
    """
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    llm_batches: int = 0  # 1 if this batch attempted an LLM call, else 0
    observed_model: str | None = None  # model id the API actually served (#459)
    failed_batches: int = 0  # 1 if this batch's LLM call raised, else 0
    # Calls whose reply was cut off at the token cap: each was split in half
    # (_classify_splitting), or, for one entry, fell back (truncated_entries).
    truncated_calls: int = 0
    truncated_entries: int = 0  # entries whose one-entry call was still cut off

    def plus(self, other: _BatchStats) -> _BatchStats:
        """The two contributions summed; the later observed model wins."""
        mine, theirs = asdict(self), asdict(other)
        model = theirs.pop("observed_model") or mine.pop("observed_model")
        return _BatchStats(**{key: value + theirs[key] for key, value in mine.items()
                              if key != "observed_model"}, observed_model=model)


@dataclass(frozen=True)
class SharedSystemPrompt:
    """One group's view of the per-CV system prompt (#50): the system prompt
    every group of the CV sends, the user-message prefix naming this group,
    and whether to keep the cachePoint (False only when the whole CV is a
    single call, so a cache write would never be read)."""
    system_prompt: str
    user_prefix: str
    cache: bool


class ClassificationStats(TypedDict):
    """The stats dict `classify_entries_batch` returns and `run_stage_3b`
    aggregates across groups -- named so a caller (and a type checker) knows
    the keys up front instead of discovering them via a runtime KeyError.
    """
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost: float
    model: str | None
    classification_rules_version: str
    entries_classified: int
    llm_batches: int
    failed_batches: int
    llm_classified: int
    fallback_entries: int
    empty_entries: int
    invalid_code_entries: int
    truncated_calls: int
    truncated_entries: int


def _valid_taxonomy_codes(taxonomy: dict) -> set[str]:
    """The set of codes `taxonomy` actually defines.

    Every classification below comes from an LLM call made with
    ``response_format={"type": "json_object"}`` and no schema -- the model
    can echo back a code that isn't in taxonomy_v7.json at all (a
    hallucination, a typo, a code from an older taxonomy version). That is
    untrusted input; a code outside this set must not be persisted as a
    real classification.
    """
    return taxonomy_code_set(taxonomy)


def _normalize_confidence(value: object, default: float = 0.5) -> float:
    """Coerce an LLM-provided confidence to a float constrained to [0.0, 1.0].

    `_safe_float` only guarantees the value converts to *some* float (e.g. a
    stringified number); it does not guarantee that float is a valid
    probability. A value outside [0, 1] -- including NaN/inf, which compare
    false against any bound -- falls back to `default` instead of being
    persisted as a confidence, mirroring the clamp stage3b/io.py already
    applies to stage 3a's taxonomy_options (#558).
    """
    confidence = _safe_float(value, default)
    return confidence if 0.0 <= confidence <= 1.0 else default


def _entry_text(entry: dict) -> str:
    """Coerce an entry's "text" field to a string.

    `entry.get("text", "")` only substitutes when the key is ABSENT -- an
    entry with an explicit `"text": None` (or any other non-string value)
    survives that default and reaches a bare `.strip()` call, raising
    AttributeError. Two call sites in `_classify_one_batch` need this check
    and sit outside its try/except, so a malformed entry there must degrade
    (treated the same as empty text) instead of crashing the whole batch.
    """
    text = entry.get("text")
    return text if isinstance(text, str) else ""


def _hierarchy_path(hierarchy: object, default: str) -> str:
    """Render an entry's "hierarchy" field as a " > "-joined path.

    Mirrors the str()-coercion `group_entries_by_hierarchy` already applies:
    hierarchy is normally a list of strings, but a bare `" > ".join(...)`
    raises TypeError on a None/absent hierarchy or a non-string element. Two
    call sites in `_classify_one_batch` build this same path outside its
    try/except (one of them INSIDE the except handler, where raising would
    mask the original exception being handled), so malformed hierarchy there
    must degrade to `default` instead.
    """
    if not hierarchy:
        return default
    return " > ".join(str(h) for h in hierarchy) or default


def _build_taxonomy_ref_for_batch(
    taxonomy_context: TaxonomyContext,
    taxonomy: dict,
) -> tuple[list[str], str]:
    """Resolve the suggested codes and taxonomy reference text shared by every
    batch in one classify_entries_batch call.

    Returns:
        Tuple of (all_suggested_codes, taxonomy_ref)
    """
    # Get ALL suggested codes from ALL hierarchy levels for taxonomy filtering
    # This ensures we don't miss codes suggested at parent levels
    all_suggested_codes = taxonomy_context.get_all_suggested_codes()
    # Drop non-string/empty codes here (not just for c[0] below): this is also the
    # list _classify_one_batch indexes at [0] as an unvalidated fallback taxonomy_code.
    all_suggested_codes = [c for c in all_suggested_codes if isinstance(c, str) and c]
    relevant_families = set(c[0] for c in all_suggested_codes) if all_suggested_codes else None

    # Build taxonomy reference with disambiguation info for all suggested codes
    # Cap is checked before the H/T add: up to 5 source families, plus H/T (7 max, #608).
    if relevant_families and len(relevant_families) <= 5:
        # Include suggested families plus a few common alternatives
        relevant_families.update(['H', 'T'])  # Always include honors and other
        # Pass ALL suggested codes so they get full disambiguation notes
        taxonomy_ref = build_taxonomy_codes_for_prompt(
            taxonomy,
            relevant_codes_or_families=list(relevant_families),
            context_codes=all_suggested_codes
        )
    else:
        # Full taxonomy, but still include disambiguation for suggested codes
        taxonomy_ref = build_taxonomy_codes_for_prompt(
            taxonomy,
            context_codes=all_suggested_codes
        )

    return all_suggested_codes, taxonomy_ref


def build_per_cv_prompts(
    groups: dict[str, tuple[TaxonomyContext, int]],
    taxonomy: dict,
    batch_size: int = CLASSIFY_BATCH_SIZE,
) -> dict[str, SharedSystemPrompt]:
    """The per-CV layout (#50): one system prompt for all of a CV's groups.

    ``groups`` maps each hierarchy key to its context and entry count, in the
    order the groups are numbered. The system prompt carries every group's
    context and the full code list, with disambiguation notes for every code
    any group suggests, so it is byte-identical across groups and Bedrock
    reads it from cache after the first call. Returns each key's view.
    """
    suggested: list[str] = []
    for context, _count in groups.values():
        for code in context.get_all_suggested_codes():
            if isinstance(code, str) and code and code not in suggested:
                suggested.append(code)
    system_prompt = _CLASSIFICATION_SYSTEM_PROMPT_TEMPLATE.format(
        context_str=per_cv_context_str([c.format_context_string() for c, _ in groups.values()]),
        taxonomy_ref=build_taxonomy_codes_for_prompt(taxonomy, context_codes=suggested),
    )
    calls = sum(-(-count // batch_size) for _context, count in groups.values())
    return {
        key: SharedSystemPrompt(
            system_prompt=system_prompt,
            user_prefix=_PER_CV_USER_PREFIX.format(group_number=group_number),
            cache=calls > 1,
        )
        for group_number, key in enumerate(groups, 1)
    }


def _index_classifications_by_position(classifications: list[dict], batch_start: int) -> dict[int, dict]:
    """Build an index -> raw-classification-object lookup for one batch's
    LLM response (pulled out of _classify_one_batch as a pure move, #810).

    Runs OUTSIDE _classify_one_batch's try/except, so anything raised here
    escapes classify_entries_batch and run_stage_3b entirely: the
    orchestrator fails the whole web run, while the CLI prints "Warning:
    Stage N failed" and lets every later stage run on unclassified entries.
    The response is requested as a bare json_object with no schema, so an
    object without "index" (KeyError) or a non-dict element (TypeError) is a
    real possibility. Skip those loudly instead -- they fall back to the
    default code, which is what a missing classification already does
    (#521).
    """
    class_by_idx = {}
    malformed = 0
    for c in classifications:
        if isinstance(c, dict) and "index" in c:
            class_by_idx[c["index"]] = c
        else:
            malformed += 1
    if malformed:
        logger.warning(
            "Stage 3b: skipped %d malformed classification object(s) in the "
            "batch at offset %d; those entries fall back to the default code",
            malformed, batch_start
        )
    return class_by_idx


def _call_classifier(messages: list[dict], cache_system_prompt: bool) -> dict:
    """The one classification LLM call of a batch.

    cache_system_prompt=False drops the Bedrock cachePoint for this call.
    classify_entries_batch passes it for a group that fits in ONE batch: its
    system prompt (group context + taxonomy_ref) is never re-sent within the
    group, so the cache write's 1.25x premium buys no read (#50).
    """
    return call_llm(
        stage="stage_3b",
        messages=messages,
        response_format={"type": "json_object"},
        temperature=0.1,
        max_tokens=2000,
        **({} if cache_system_prompt else _NO_PROMPT_CACHE),
    )


def _classify_one_batch(
    batch_entries: list[dict],
    batch_start: int,
    all_suggested_codes: list[str],
    system_prompt: str,
    valid_codes: set[str],
    cache_system_prompt: bool = True,
    user_prefix: str = "",
) -> tuple[list[dict], _BatchStats]:
    """Classify a single batch against a system prompt built once by the caller.

    Returns this batch's own results list and its own stats contribution --
    it never appends to a shared list or mutates an outer accumulator, so
    classify_entries_batch can extend/sum the return values after the call.

    call_llm() below is called with no `model` argument at all: stage_3b's
    model is pinned per-stage in llm_config.yaml (Haiku 4.5, both more
    accurate and ~2.9x cheaper than gpt-5.1 -- #459). Every function here
    used to take a `model` parameter that was never forwarded; it was
    removed rather than wired up, since an argument that cannot affect
    behaviour is worse than none (#644 review). `observed_model`/
    stats["model"] is what actually served the call -- trust that for audit.
    """
    stats = _BatchStats()

    # Skip empty entries; _entry_text degrades malformed "text" (outside try/except below).
    entries_with_text = [(i, e) for i, e in enumerate(batch_entries) if _entry_text(e).strip()]

    if not entries_with_text:
        # All empty - assign parent code with low confidence
        results = []
        for entry in batch_entries:
            primary = all_suggested_codes[0] if all_suggested_codes else APPENDIX_TAXONOMY_PREFIX
            results.append({
                **entry,
                "taxonomy_code": primary,
                "taxonomy_confidence": 0.0,
                "classification_source": "empty_entry"
            })
        return results, stats

    # Build entries list for user message (include per-entry hierarchy)
    entries_lines = []
    for i, e in entries_with_text:
        # _hierarchy_path degrades malformed hierarchy too (also outside try/except).
        hierarchy_path = _hierarchy_path(e.get("hierarchy"), "unknown")
        entries_lines.append(f"[{i}] (Section: {hierarchy_path}) {e['text'][:500]}")
    entries_text = "\n".join(entries_lines)

    user_message = user_prefix + f"""Classify these {len(entries_with_text)} entries:

{entries_text}

Return ONLY valid JSON with the classifications array."""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message}
    ]

    # Call LLM
    stats.llm_batches = 1
    try:
        llm_result = _call_classifier(messages, cache_system_prompt)

        # Parse response
        content = llm_result["content"]
        result = json.loads(content)
        classifications = result.get("classifications", [])
        # `.get(..., [])` only substitutes when the key is absent -- an
        # explicit `"classifications": null` (or any non-list value) survives
        # that default and reaches the "for c in classifications" loop below,
        # which is deliberately outside this try/except (see comment there)
        # so it can't be caught as a batch failure. Coerce here so a
        # malformed container degrades the same way a malformed element
        # already does: a loud skip, not an uncaught TypeError that crashes
        # the whole run.
        if not isinstance(classifications, list):
            logger.warning(
                "Stage 3b: response's \"classifications\" was %s, not a list "
                "(batch at offset %d); treating as empty -- every entry in "
                "this batch falls back to the default code",
                type(classifications).__name__, batch_start
            )
            classifications = []

        # Track tokens/cost
        stats.input_tokens = llm_result["prompt_tokens"]
        stats.output_tokens = llm_result["completion_tokens"]
        stats.cost = llm_result["cost"]
        stats.observed_model = llm_result.get("model")

    except LLMOutageError:
        # A provider outage (#810) is not a batch-level parse/validation
        # failure -- it means every remaining call is likely to fail the same
        # way, so defaulting this batch's codes and continuing would spend
        # stages 4-6 on entries nobody actually classified. Fail the run
        # instead (unlike the generic except below).
        raise
    except LLMTruncatedError:
        # Not a failure of this batch's entries: the reply ran out of room.
        # _classify_splitting sends each half of the batch instead.
        raise
    except Exception:
        # Every entry in this batch falls back to the default code below;
        # the caller aggregates failed_batches and fails the run if NO
        # batch ever produced a real classification (#61).
        stats.failed_batches = 1
        # _hierarchy_path INSIDE the except handler: raising here would mask
        # the original exception, not just fail to log it.
        hierarchy_path = _hierarchy_path(batch_entries[0].get("hierarchy"), NO_HIERARCHY_KEY)
        logger.exception(
            "Stage 3b batch classification failed; %d entries fall back to "
            "default codes (batch at offset %d, hierarchy: %s)",
            len(entries_with_text), batch_start, hierarchy_path
        )
        classifications = []

    # Build index lookup for classifications (runs OUTSIDE the try/except
    # above -- see _index_classifications_by_position's docstring for why).
    class_by_idx = _index_classifications_by_position(classifications, batch_start)
    return _batch_results(batch_entries, class_by_idx, batch_start, all_suggested_codes,
                          valid_codes), stats


def _batch_results(
    batch_entries: list[dict],
    class_by_idx: dict,
    batch_start: int,
    all_suggested_codes: list[str],
    valid_codes: set[str],
) -> list[dict]:
    """Each entry of the batch with its classification from ``class_by_idx``
    (keyed by position in ``batch_entries``); an entry it lacks falls back to
    the default code, and an empty entry is marked empty_entry."""
    results = []
    for orig_idx, entry in enumerate(batch_entries):
        # _entry_text again: re-walks ALL of batch_entries, so a malformed
        # "text" would crash this unguarded .strip() too.
        if not _entry_text(entry).strip():
            # Empty entry
            primary = all_suggested_codes[0] if all_suggested_codes else APPENDIX_TAXONOMY_PREFIX
            results.append({
                **entry,
                "taxonomy_code": primary,
                "taxonomy_confidence": 0.0,
                "classification_source": "empty_entry"
            })
        else:
            # class_by_idx is keyed by the ORIGINAL index within
            # batch_entries: the prompt labels each entry "[{i}]" using the
            # i carried in entries_with_text, which came from
            # enumerate(batch_entries), and the model echoes those labels
            # back as "index". Looking up a POSITION within entries_with_text
            # instead only agrees when nothing was filtered out -- and stage 2
            # emits empty "break" entries throughout the list on purpose
            # (filter_extraction_noise keeps them; "breaks are legitimately
            # empty"). One break in a batch shifted every later entry, so an
            # entry was persisted with its neighbour's code and confidence,
            # indistinguishable downstream from a correct classification (#520).
            c = class_by_idx.get(orig_idx)
            if c is not None:
                fallback_code = all_suggested_codes[0] if all_suggested_codes else APPENDIX_TAXONOMY_PREFIX
                code = live_taxonomy_code(c.get("code"))
                # isinstance-guard before the set membership check: `code`
                # is untrusted LLM output and could be any JSON type (e.g. a
                # list), which would raise TypeError: unhashable type on
                # `in valid_codes` instead of degrading to the fallback.
                # No `code and`: an omitted key is falsy, skipped this check,
                # and persisted "llm" as the source. Mirrors `new_code_rejected`.
                code_rejected = not isinstance(code, str) or code not in valid_codes
                if code_rejected:
                    # The LLM answered with a code that doesn't exist in
                    # taxonomy_v7.json (or isn't a string at all) --
                    # untrusted model output, not trustworthy enough to
                    # persist as a real classification.
                    logger.warning(
                        "Stage 3b: LLM returned unknown taxonomy code %r for "
                        "entry %d (batch at offset %d); falling back to the "
                        "default code", code, orig_idx, batch_start
                    )
                    code = None
                results.append({
                    **entry,
                    # Coalesce an explicit-null/empty/unknown LLM code to the
                    # fallback, and clamp confidence to [0, 1], so the
                    # persisted values never crash downstream .startswith /
                    # < 0.7 and never store a hallucinated code as if it were
                    # a real classification.
                    "taxonomy_code": code or fallback_code,
                    "taxonomy_confidence": _normalize_confidence(c.get("confidence"), 0.5),
                    "classification_reasoning": c.get("reasoning"),
                    # A rejected code is a degraded result, not a clean LLM
                    # classification -- tagging it "llm" would make this
                    # fallback indistinguishable from success in the artifact
                    # (CODING_STANDARDS.md #5.3/#5.10: "accept anyway" isn't
                    # a silent option; the degradation has to be visible
                    # somewhere other than a log line).
                    "classification_source": "llm_invalid_code" if code_rejected else "llm"
                })
            else:
                # Fallback to primary code
                primary = all_suggested_codes[0] if all_suggested_codes else APPENDIX_TAXONOMY_PREFIX
                results.append({
                    **entry,
                    "taxonomy_code": primary,
                    "taxonomy_confidence": 0.5,
                    "classification_source": "fallback"
                })

    return results


def _one_text_entry_each(batch_entries: list[dict], batch_start: int) -> list[list[tuple[int, dict]]]:
    """The batch's (offset, entry) pairs in runs that each hold one entry with
    text and the empty entries around it. Splitting runs, not entries, halves
    what the prompt lists: an empty entry is never in it, so a half that
    differed only by empty entries would re-send the same prompt."""
    runs: list[list[tuple[int, dict]]] = []
    for offset, entry in enumerate(batch_entries, start=batch_start):
        holds_text = bool(_entry_text(entry).strip())
        if not runs or (holds_text and any(_entry_text(e).strip() for _, e in runs[-1])):
            runs.append([])
        runs[-1].append((offset, entry))
    return runs


def _classify_splitting(
    batch_entries: list[dict],
    batch_start: int,
    all_suggested_codes: list[str],
    system_prompt: str,
    valid_codes: set[str],
    cache_system_prompt: bool = True,
    user_prefix: str = "",
) -> tuple[list[dict], _BatchStats]:
    """_classify_one_batch, except that a reply cut off at the token cap is
    answered by classifying each half of the batch on its own, down to one
    entry (split_on_truncation): the same entries are never re-sent at the
    same cap. One entry still cut off (or each one, once both halves of a
    split are cut off) takes the failed-batch path: it falls back to the
    default code and counts in failed_batches and truncated_entries. Empty
    entries go with a neighbour (_one_text_entry_each). Every cut-off call
    counts in llm_batches and truncated_calls, and its cost in cost."""
    cut_off = _BatchStats()

    def classify(part: Sequence[list[tuple[int, dict]]]) -> tuple[list[dict], _BatchStats]:
        pairs = [pair for chunk in part for pair in chunk]
        return _classify_one_batch(
            [entry for _, entry in pairs], pairs[0][0], all_suggested_codes, system_prompt,
            valid_codes, cache_system_prompt=cache_system_prompt, user_prefix=user_prefix)

    def on_truncated(error: LLMTruncatedError) -> None:
        nonlocal cut_off
        cut_off = cut_off.plus(_BatchStats(
            input_tokens=error.result["prompt_tokens"], output_tokens=error.result["completion_tokens"],
            cost=error.result["cost"], llm_batches=1, observed_model=error.result.get("model"),
            truncated_calls=1))
        logger.warning("Stage 3b: classification reply cut off at the token cap (%s); "
                       "splitting the batch", error.stop_reason)

    def on_single_truncated(part: Sequence[list[tuple[int, dict]]],
                            _error: LLMTruncatedError) -> tuple[list[dict], _BatchStats]:
        [chunk] = part
        offset = chunk[0][0]
        logger.warning("Stage 3b: the reply for the entry at offset %d alone was cut off; "
                       "it falls back to the default code", offset)
        return (_batch_results([entry for _, entry in chunk], {}, offset, all_suggested_codes, valid_codes),
                _BatchStats(failed_batches=1, truncated_entries=1))

    outcomes = split_on_truncation(
        _one_text_entry_each(batch_entries, batch_start), classify,
        on_truncated=on_truncated, on_single_truncated=on_single_truncated)
    stats = cut_off
    results: list[dict] = []
    for part_results, part_stats in outcomes:
        results.extend(part_results)
        stats = stats.plus(part_stats)
    return results, stats


def classify_entries_batch(
    entries: list[dict],
    taxonomy_context: TaxonomyContext,
    taxonomy: dict,
    batch_size: int = CLASSIFY_BATCH_SIZE,
    shared_prompt: SharedSystemPrompt | None = None,
) -> tuple[list[dict], ClassificationStats]:
    """
    Classify a batch of entries with the same taxonomy context.

    Args:
        entries: List of entry dicts with 'text' field
        taxonomy_context: Shared taxonomy context for these entries
        taxonomy: Full taxonomy reference
        batch_size: Max entries per LLM call
        shared_prompt: This group's view of the per-CV system prompt
            (build_per_cv_prompts, #50). None sends the group's own prompt.

    Returns:
        Tuple of (classified_entries, stats)
    """
    if batch_size <= 0:
        # range(0, len(entries), batch_size) raises ValueError("range() arg 3
        # must not be zero") for 0, and silently returns an empty range for
        # negative batch_size (every entry skipped, no error at all) -- fail
        # loudly and specifically instead of either.
        raise ValueError("batch_size must be greater than zero")

    all_results = []
    total_input_tokens = 0
    total_output_tokens = 0
    total_cost = 0.0
    llm_batches = 0  # batches that attempted an LLM call
    observed_model = None  # model id the API actually served (#459)
    failed_batches = 0  # batches whose LLM call raised (entries fell back)
    truncated_calls = 0  # calls cut off at the token cap (see _BatchStats)
    truncated_entries = 0

    all_suggested_codes, taxonomy_ref = _build_taxonomy_ref_for_batch(taxonomy_context, taxonomy)
    valid_codes = _valid_taxonomy_codes(taxonomy)
    # Group context + taxonomy_ref: the same for every batch, so built once (#608).
    system_prompt = _CLASSIFICATION_SYSTEM_PROMPT_TEMPLATE.format(
        context_str=taxonomy_context.format_context_string(), taxonomy_ref=taxonomy_ref
    )

    # A group that fits in one batch never re-sends its system prompt, so a
    # cache write would be paid (1.25x) and never read (#50).
    cache_system_prompt = len(entries) > batch_size
    user_prefix = ""
    if shared_prompt is not None:
        system_prompt = shared_prompt.system_prompt
        cache_system_prompt = shared_prompt.cache
        user_prefix = shared_prompt.user_prefix

    # Process in batches
    for batch_start in range(0, len(entries), batch_size):
        batch_entries = entries[batch_start:batch_start + batch_size]

        batch_results, batch_stats = _classify_splitting(
            batch_entries, batch_start, all_suggested_codes,
            system_prompt, valid_codes, cache_system_prompt=cache_system_prompt,
            user_prefix=user_prefix,
        )
        all_results.extend(batch_results)
        total_input_tokens += batch_stats.input_tokens
        total_output_tokens += batch_stats.output_tokens
        total_cost += batch_stats.cost
        llm_batches += batch_stats.llm_batches
        failed_batches += batch_stats.failed_batches
        truncated_calls += batch_stats.truncated_calls
        truncated_entries += batch_stats.truncated_entries
        observed_model = batch_stats.observed_model or observed_model

    stats: ClassificationStats = {
        "input_tokens": total_input_tokens,
        "output_tokens": total_output_tokens,
        "total_tokens": total_input_tokens + total_output_tokens,
        "cost": total_cost,
        # What actually served the calls. This function used to also accept a
        # `model` parameter no orchestrator ever passed a non-default value
        # for, so recording IT stamped 100/100 corpus artifacts with a model
        # the run never used (#459) -- and 3b is the one deliberately on
        # Haiku, which is exactly the comparison the field exists for. That
        # dead parameter was removed rather than forwarded (#644 review).
        "model": observed_model,
        # Which revision of the classification policy (prompt.py's
        # CLASSIFICATION_RULES_VERSION) produced this run's classifications --
        # a rules change should be identifiable in artifacts the same way a
        # model change already is via "model" above.
        "classification_rules_version": CLASSIFICATION_RULES_VERSION,
        "entries_classified": len(all_results),
        "llm_batches": llm_batches,
        "failed_batches": failed_batches,
        "llm_classified": sum(1 for r in all_results if r.get("classification_source") == "llm"),
        "fallback_entries": sum(1 for r in all_results if r.get("classification_source") == "fallback"),
        "empty_entries": sum(1 for r in all_results if r.get("classification_source") == "empty_entry"),
        # A hallucinated/unknown taxonomy code the LLM answered with, rejected
        # and coalesced to the fallback code (#5.10) -- counted separately
        # from "llm" (clean) and "fallback" (the whole batch's call failed)
        # so this specific degradation mode is visible in the artifact.
        "invalid_code_entries": sum(1 for r in all_results if r.get("classification_source") == "llm_invalid_code"),
        # Replies cut off at the token cap, each answered by splitting its
        # batch; and the entries still cut off alone, which fell back.
        "truncated_calls": truncated_calls,
        "truncated_entries": truncated_entries,
    }

    return all_results, stats


def group_entries_by_hierarchy(entries: list[dict]) -> dict[str, list[dict]]:
    """
    Group entries by their hierarchy path (for batching).

    Returns dict mapping hierarchy_key -> list of entries
    """
    groups = {}

    for entry in entries:
        hierarchy = entry.get("hierarchy", [])
        # str()-coerce each element: hierarchy is normally a list of strings,
        # but " > ".join() raises TypeError on a non-string element (e.g. a
        # stray int), which would otherwise crash the whole classification
        # run over a single malformed hierarchy entry.
        key = " > ".join(str(h) for h in hierarchy) if hierarchy else NO_HIERARCHY_KEY

        if key not in groups:
            groups[key] = []
        groups[key].append(entry)

    return groups


def _parse_t_validation_response(content: str) -> list:
    """Parse the T-validation LLM response into its list of reclassifications."""
    # Handle both array and object responses
    result = json.loads(content)
    if isinstance(result, dict):
        # If wrapped in an object, try to find the array
        if "results" in result:
            reclassifications = result["results"]
        elif "entries" in result:
            reclassifications = result["entries"]
        elif "classifications" in result:
            reclassifications = result["classifications"]
        else:
            # An unrecognized wrapper shape is malformed, not a puzzle to
            # guess at: reaching for "the first dict value" made an
            # unexpected response shape look like a valid one instead of
            # a visible, logged failure.
            logger.warning(
                "Stage 3b T-validation: response object has none of "
                "results/entries/classifications (keys=%s); treating as "
                "no reclassifications", list(result.keys())
            )
            reclassifications = []
    else:
        reclassifications = result

    if not isinstance(reclassifications, list):
        logger.warning(
            "Stage 3b T-validation: reclassifications was %s, not a "
            "list; treating as none", type(reclassifications).__name__
        )
        reclassifications = []
    return reclassifications


def _opening_line(entries: list[dict]) -> tuple[dict | None, str | None]:
    """The CV's first entry (lowest element index) and its text, or (None, None)."""
    if not entries:
        return None, None
    first = min(entries, key=lambda e: _safe_float(e.get("element_idx_start"), float("inf")))
    return first, first.get("text")


def _row_number(text: object) -> int | None:
    """The row number a mentee-list line opens with ("30.", "7)"), or None."""
    match = _ROW_NUMBER_RE.match(str(text))
    return int(match.group(1)) if match else None


def _nearest_numbered(entries: list[dict], idx: int, step: int) -> int | None:
    """Index of the nearest line from `idx` in direction `step` (-1 or 1)
    that opens with a row number; None when the list or the hierarchy ends first."""
    hierarchy = entries[idx].get("hierarchy")
    other = idx + step
    while 0 <= other < len(entries) and entries[other].get("hierarchy") == hierarchy:
        if _row_number(entries[other].get("text")) is not None:
            return other
        other += step
    return None


def _bracketing_mentee_row(entries: list[dict], idx: int) -> int | None:
    """Index of mentee row n when entry `idx` sits between row n and row n + 1
    of the same list, else None."""
    before = _nearest_numbered(entries, idx, -1)
    after = _nearest_numbered(entries, idx, 1)
    if before is None or after is None:
        return None
    row = entries[before]
    next_number = _row_number(row.get("text")) + 1
    is_mentee_row = str(row.get("taxonomy_code")).startswith(MENTEE_CODE_PREFIX)
    return before if is_mentee_row and _row_number(entries[after].get("text")) == next_number else None


def _mentee_row_of(entries: list[dict], idx: int, reasoning: str) -> tuple[int, frozenset[str]] | None:
    """The numbered mentee row recoded entry `idx` continues, by the
    reasoning's own word "fragment", with the merge guards to waive; None
    when it continues none.

    The row is the one `idx` sits inside (`_bracketing_mentee_row`), else
    the numbered row right before it. For entry 0 that "row" is the last
    entry; `merge_into_parent` refuses that pairing (no parent)."""
    entry = entries[idx]
    if not (
        _FRAGMENT_REASONING_RE.search(reasoning)
        and entry["taxonomy_code"].startswith(MENTEE_CODE_PREFIX)
        and _row_number(entry.get("text", "")) is None
    ):
        return None
    bracketing = _bracketing_mentee_row(entries, idx)
    if bracketing is not None:
        return bracketing, BRACKETED_ROW_WAIVES
    row = entries[idx - 1]
    if (
        str(row.get("taxonomy_code")).startswith(MENTEE_CODE_PREFIX)
        and entry.get("hierarchy") == row.get("hierarchy")
        and _row_number(row.get("text")) is not None
    ):
        return idx - 1, frozenset()
    return None


def _fold_into_mentee_row(entries: list[dict], idx: int, reasoning: str) -> None:
    """Merge a mentee row's continuation into the row (#1702), in place.

    Tagged a `previous` fragment, as `reconnect_fragments` would tag it, so
    stage 4 skips it and extracts the row from the whole text. A fragment
    `merge_into_parent` refuses keeps its recode and no tag: a tag on text
    that never reached the row would drop the line (#1365 R2)."""
    found = _mentee_row_of(entries, idx, reasoning)
    if found is None:
        return
    row_idx, waive = found
    fragment_tags = {
        "is_fragment": True,
        "fragment_of": row_idx,
        "fragment_reasoning": f"{ROW_CONTINUATION_TAG} {reasoning}",
    }
    entries[idx].update(fragment_tags)
    if merge_into_parent(entries, idx, waive) is not None:
        for key in fragment_tags:
            del entries[idx][key]


def validate_t_classifications(
    entries: list[dict],
    taxonomy: dict
) -> tuple[list[dict], dict]:
    """
    T-validation gate: Re-evaluate any entries classified as T (miscellaneous).

    T should be used in <2% of cases. This gate takes all T classifications
    and asks the LLM to reconsider with the FULL taxonomy and strong guidance
    that T is an absolute last resort.

    Args:
        entries: List of classified entries (some may have taxonomy_code="T")
        taxonomy: Full taxonomy reference

    Returns:
        Tuple of (updated_entries, stats) where T entries may be reclassified.
        `entries` itself is never mutated -- a fresh list of copies is built
        and returned instead (see the "Apply reclassifications" comment
        below), so a caller holding onto its original list is unaffected by
        this call.
    """
    # Find entries classified as exactly "T" (miscellaneous)
    # NOTE: We only review "T", not T-family codes like T1 (Community Engagement)
    # which are valid specific classifications
    # A T the header pin set is final, and a bare URL, a pointer-only line or the
    # repeated running header is a note, not a record: neither is offered for
    # reclassification (#312, EBYSBC E11).
    opening_entry, opening_line = _opening_line(entries)
    t_entries = [
        (i, e) for i, e in enumerate(entries)
        if e.get("taxonomy_code") == "T" and "pre_pin_code" not in e and not (
            e is not opening_entry and is_note_not_record(e.get("text", ""), opening_line))
    ]

    if not t_entries:
        return entries, {"t_entries_reviewed": 0, "t_entries_reclassified": 0, "cost": 0.0}

    # Build FULL taxonomy reference for maximum context
    taxonomy_ref = build_taxonomy_codes_for_prompt(taxonomy)

    # Build the validation prompt -- the template lives in prompt.py
    # (the #601 hoist pattern applied here too), not inline, so it reads
    # and is tested the same way the main classification prompt is.
    system_prompt = _T_VALIDATION_SYSTEM_PROMPT_TEMPLATE.format(taxonomy_ref=taxonomy_ref)
    valid_codes = _valid_taxonomy_codes(taxonomy)

    # Apply reclassifications to copies, never the caller's own entries:
    # this is untrusted LLM output, and a caller shouldn't be able to
    # observe a half-applied mutation of its own list on partial failure.
    updated_entries = [dict(e) for e in entries]
    spend = _PassSpend()
    try:
        reclassified_count = sum(split_on_truncation(
            t_entries,
            lambda part: _t_validate_part(part, system_prompt, valid_codes, updated_entries, spend),
            on_truncated=spend.add_truncated,
            on_single_truncated=spend.leave_cut_off_entry,  # it keeps T
        ))
    except LLMOutageError:  # provider down past the outage budget (#810): fail the run, don't degrade
        raise
    except Exception as exc:
        logger.error("Stage 3b T-validation failed: %s", redacted_error_label(exc),
                     extra={"t_entries_reviewed": len(t_entries)})
        logger.debug("Stage 3b T-validation failed", exc_info=True)  # the traceback ends in str(e) (§4.7)
        # Nothing was applied: a part's reclassifications land only in
        # updated_entries, which is dropped here, so the caller's original
        # entries -- never mutated -- come back untouched on any failure.
        # The calls already billed (cut-off ones, answered parts) still count.
        return entries, {
            "t_entries_reviewed": len(t_entries),
            "t_entries_reclassified": 0,
            **spend.stats(),
            "error": str(exc),
        }
    return updated_entries, {
        "t_entries_reviewed": len(t_entries),
        "t_entries_reclassified": reclassified_count,
        **spend.stats(),
    }


@dataclass
class _PassSpend:
    """Tokens and cost over the calls of one second pass (T-validation,
    fragment reconnection), and its replies cut off at the token cap: each
    answered by splitting the pass's entries in half, or, for one entry,
    leaving it as it was (truncated_entries)."""
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    truncated_calls: int = 0
    truncated_entries: int = 0

    def add(self, llm_result: dict) -> None:
        self.input_tokens += llm_result["prompt_tokens"]
        self.output_tokens += llm_result["completion_tokens"]
        self.cost += llm_result["cost"]

    def add_truncated(self, error: LLMTruncatedError) -> None:
        """split_on_truncation's on_truncated: bill the cut-off call."""
        self.add(error.result)
        self.truncated_calls += 1
        logger.warning("Stage 3b second pass: reply cut off at the token cap (%s); "
                       "splitting its entries", error.stop_reason)

    def leave_cut_off_entry(self, part: Sequence[tuple[int, dict]], _error: LLMTruncatedError) -> int:
        """split_on_truncation's on_single_truncated: the one entry whose reply
        is still cut off is left as it was, as every entry is when the pass
        fails. Returns 0: nothing changed."""
        [(idx, _entry)] = part
        self.truncated_entries += 1
        logger.warning("Stage 3b second pass: the reply for entry %d alone was cut off; "
                       "it is left as it was", idx)
        return 0

    def stats(self) -> dict:
        """The pass's token, cost and cut-off keys; the cut-off ones only when
        a reply was cut off."""
        cut_off = ({"truncated_calls": self.truncated_calls, "truncated_entries": self.truncated_entries}
                   if self.truncated_calls else {})
        return {"input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "cost": self.cost, **cut_off}


def _t_validate_part(
    t_entries: Sequence[tuple[int, dict]],
    system_prompt: str,
    valid_codes: set[str],
    updated_entries: list[dict],
    spend: _PassSpend,
) -> int:
    """One T-validation call over ``t_entries`` ((index, entry) pairs into
    ``updated_entries``), its reclassifications applied to
    ``updated_entries``. Returns how many it reclassified. Raises on any
    failure, before applying anything."""
    # Format entries for review
    entries_text = []
    for idx, entry in t_entries:
        text = entry.get("text", "")[:500]  # Truncate long entries
        hierarchy = " > ".join(entry.get("hierarchy", [])) or NO_HIERARCHY_KEY
        original_reasoning = entry.get("classification_reasoning", "none provided")
        entries_text.append(f"""
Entry {idx}:
  Hierarchy: {hierarchy}
  Text: {text}
  Original reasoning for T: {original_reasoning}
""")

    user_prompt = f"""Review these {len(t_entries)} entries that were classified as T (Miscellaneous).
For each one, determine if T is correct or if a more specific code should be used.

{chr(10).join(entries_text)}

Respond with a JSON array of objects, one per entry:
[
  {{"entry_index": N, "new_code": "XX", "confidence": 0.XX, "reasoning": "..."}},
  ...
]
"""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]
    llm_result = call_llm(
        stage="stage_3b",
        messages=messages,
        response_format={"type": "json_object"},
        temperature=0.1
    )
    spend.add(llm_result)
    reclassifications = _parse_t_validation_response(llm_result["content"])

    reclassified_count = 0
    malformed = 0
    # Only an entry the prompt offered may be moved: the model never saw the
    # notes kept back above, so an index naming one is not an answer about it.
    offered_indices = {i for i, _ in t_entries}
    for reclass in reclassifications:
        if not isinstance(reclass, dict):
            malformed += 1
            continue

        entry_idx = reclass.get("entry_index")
        # bool is a subclass of int (isinstance(True, int) is True), so a
        # boolean entry_index must be excluded explicitly or it would
        # pass this check and index entries[True]/entries[False].
        if (not isinstance(entry_idx, int) or isinstance(entry_idx, bool)
                or entry_idx not in offered_indices):
            malformed += 1
            continue

        raw_new_code = live_taxonomy_code(reclass.get("new_code")) or "T"
        # isinstance-guard before the set membership check: `new_code` is
        # untrusted LLM output and could be any JSON type, which would
        # raise TypeError: unhashable type on `in valid_codes` instead of
        # degrading to "T".
        new_code_rejected = not isinstance(raw_new_code, str) or raw_new_code not in valid_codes
        kept_t_tag = "T-validation confirmed"
        if new_code_rejected:
            logger.warning(
                "Stage 3b T-validation: LLM returned unknown taxonomy "
                "code %r for entry %d; keeping T", raw_new_code, entry_idx
            )
            new_code = "T"
            kept_t_tag = "T-validation: unknown code rejected, kept T"
        elif raw_new_code in T_VALIDATION_FORBIDDEN_CODES:
            logger.info(
                "Stage 3b T-validation: %s is not a T-validation target "
                "(entry %d); keeping T", raw_new_code, entry_idx
            )
            new_code = "T"
            kept_t_tag = f"T-validation: {raw_new_code} not allowed, kept T"
        else:
            new_code = raw_new_code
        confidence = _normalize_confidence(reclass.get("confidence"), 0.5)
        reasoning = reclass.get("reasoning", "")
        if not isinstance(reasoning, str):
            reasoning = ""

        old_code = updated_entries[entry_idx].get("taxonomy_code")
        if old_code == "T" and new_code != "T":
            updated_entries[entry_idx]["taxonomy_code"] = new_code
            updated_entries[entry_idx]["taxonomy_confidence"] = confidence
            updated_entries[entry_idx]["classification_reasoning"] = f"[T-validation reclassified from T] {reasoning}"
            updated_entries[entry_idx]["t_validation_applied"] = True
            _fold_into_mentee_row(updated_entries, entry_idx, reasoning)
            reclassified_count += 1
        elif old_code == "T" and new_code == "T":
            # T was confirmed for real, or the LLM proposed a code that
            # doesn't exist in the taxonomy (or one in
            # T_VALIDATION_FORBIDDEN_CODES) and got coerced back to T --
            # these are different outcomes (one is agreement, the other
            # is a rejected proposal) and must read differently in
            # the artifact, not both as "confirmed" (#5.3/#5.10: a
            # rejected result silently relabelled as a clean one is the
            # exact failure those rules exist to catch).
            updated_entries[entry_idx]["classification_reasoning"] = f"[{kept_t_tag}] {reasoning}"
            updated_entries[entry_idx]["t_validation_applied"] = True

    if malformed:
        logger.warning(
            "Stage 3b T-validation: skipped %d malformed reclassification "
            "object(s)", malformed
        )
    return reclassified_count


def reconnect_fragments(
    entries: list[dict]
) -> tuple[list[dict], dict]:
    """
    Reconnect fragment entries (classified as T) to their adjacent entries.

    Some entries are fragments of larger entries that got split during extraction:
    - Orphaned location lines: "University, Columbus, OH"
    - Orphaned budget lines: "$1,326,480, Ohio Department of Medicaid"
    - Continuation lines without context

    This function identifies likely fragments and determines if they belong
    with the previous or next entry.

    Args:
        entries: List of classified entries (sorted by element_idx_start)

    Returns:
        Tuple of (updated_entries, stats) where fragments are annotated.
        Only annotated: `fragment_merge.merge_fragment_text` folds their text
        into the parent at the end of stage 3b (#1256).
    """
    # Find T entries that look like fragments (short, low confidence)
    fragment_candidates = []
    for i, entry in enumerate(entries):
        if entry.get("taxonomy_code") != "T":
            continue

        text = entry.get("text", "").strip()
        confidence = entry.get("taxonomy_confidence", 1.0)

        # Fragment signals:
        # - Very short text (< 100 chars)
        # - Low confidence (< 0.7)
        # - Contains only: location, dollar amount, institution name, or partial info
        is_short = len(text) < 100
        is_low_conf = _safe_float(confidence, 1.0) < 0.7

        # Check for fragment patterns
        import re
        is_location_only = bool(re.match(r'^[A-Z][a-z]+,?\s+[A-Z]{2}$', text))  # "Columbus, OH"
        is_dollar_only = bool(re.match(r'^\$[\d,]+', text)) and 'PI' not in text and 'Co-I' not in text
        is_institution_fragment = (
            len(text.split()) <= 5 and
            any(kw in text for kw in ['University', 'College', 'Institute', 'Center', 'Hospital']) and
            not any(kw in text for kw in ['Professor', 'Director', 'Chair', 'Fellow'])
        )

        if is_short and (is_low_conf or is_location_only or is_dollar_only or is_institution_fragment):
            # Need adjacent entries to compare
            prev_entry = entries[i - 1] if i > 0 else None
            next_entry = entries[i + 1] if i < len(entries) - 1 else None

            if prev_entry or next_entry:
                fragment_candidates.append({
                    "index": i,
                    "entry": entry,
                    "prev_entry": prev_entry,
                    "next_entry": next_entry
                })

    if not fragment_candidates:
        return entries, {"fragments_reviewed": 0, "fragments_reconnected": 0, "cost": 0.0}

    spend = _PassSpend()
    reconnected = [0]  # per part, as each part's decisions are applied
    try:
        split_on_truncation(
            fragment_candidates,
            lambda part: reconnected.append(_reconnect_part(part, entries, spend)),
            on_truncated=spend.add_truncated,
            on_single_truncated=lambda part, error: _left_alone(spend, part, error),
        )
    except LLMOutageError:  # provider down past the outage budget (#810): fail the run, don't degrade
        raise
    except Exception as e:
        logger.error(
            "Stage 3b fragment reconnection failed: %s", redacted_error_label(e),
            extra={"fragments_reviewed": len(fragment_candidates)},
        )
        logger.debug("Stage 3b fragment reconnection failed", exc_info=True)  # the traceback ends in str(e) (§4.7)
        # Report reconnections already applied to entries before the error,
        # and the calls already billed.
        return entries, {"fragments_reviewed": len(fragment_candidates), "fragments_reconnected": sum(reconnected),
                         **spend.stats(), "error": str(e)}
    return entries, {
        "fragments_reviewed": len(fragment_candidates),
        "fragments_reconnected": sum(reconnected),
        **spend.stats(),
    }


def _left_alone(spend: _PassSpend, part: Sequence[dict], error: LLMTruncatedError) -> None:
    """Fragment reconnection's on_single_truncated: the candidate is left as it was."""
    [candidate] = part
    spend.leave_cut_off_entry([(candidate["index"], candidate["entry"])], error)


_FRAGMENT_SYSTEM_PROMPT = """You are analyzing CV entries to identify fragments that belong with adjacent entries.

Some CV entries get incorrectly split during extraction, creating orphaned fragments like:
- Location-only lines: "University, Columbus, OH"
- Budget-only lines: "$1,326,480, Ohio Department of Medicaid"
- Partial institution names without roles

For each fragment, determine if it belongs with the PREVIOUS entry, NEXT entry, or is STANDALONE.

DECISION CRITERIA:
1. If the fragment completes information from the previous entry (e.g., location for a position, budget for a grant) → PREVIOUS
2. If the fragment introduces the next entry (e.g., header-like content) → NEXT
3. If the fragment is genuinely standalone or unclear → STANDALONE

Respond with JSON:
{
  "fragments": [
    {"index": N, "belongs_to": "previous|next|standalone", "reasoning": "brief explanation"}
  ]
}
"""


def _reconnect_part(candidates: Sequence[dict], entries: list[dict], spend: _PassSpend) -> int:
    """One fragment-reconnection call over ``candidates``, its decisions
    applied to ``entries`` in place. Returns how many it reconnected. Raises
    on any failure; a reply that parses has its decisions applied in full."""
    # Format fragments for review
    fragments_text = []
    for fc in candidates:
        idx = fc["index"]
        entry = fc["entry"]
        prev_entry = fc["prev_entry"]
        next_entry = fc["next_entry"]

        prev_text = prev_entry.get("text", "")[:200] if prev_entry else "(none)"
        prev_code = prev_entry.get("taxonomy_code", "?") if prev_entry else "?"
        next_text = next_entry.get("text", "")[:200] if next_entry else "(none)"
        next_code = next_entry.get("taxonomy_code", "?") if next_entry else "?"
        frag_text = entry.get("text", "")

        fragments_text.append(f"""
Fragment at index {idx}:
  Text: "{frag_text}"

  Previous entry [{prev_code}]: "{prev_text}"
  Next entry [{next_code}]: "{next_text}"
""")

    user_prompt = f"""Analyze these {len(candidates)} fragments and determine where they belong:

{chr(10).join(fragments_text)}
"""

    messages = [
        {"role": "system", "content": _FRAGMENT_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt}
    ]
    llm_result = call_llm(
        stage="stage_3b",
        messages=messages,
        response_format={"type": "json_object"},
        temperature=0.1
    )
    spend.add(llm_result)
    result = json.loads(llm_result["content"])
    fragment_decisions = result.get("fragments", [])

    # Apply reconnections
    reconnected_count = 0
    for decision in fragment_decisions:
        if not isinstance(decision, dict):
            continue
        idx = decision.get("index")
        belongs_to = decision.get("belongs_to", "standalone")
        reasoning = decision.get("reasoning", "")
        if not isinstance(reasoning, str):
            reasoning = ""

        # bool is a subclass of int (isinstance(True, int) is True), so a
        # boolean index must be excluded explicitly or it would pass this
        # check and index entries[True]/entries[False].
        valid_idx = (isinstance(idx, int) and not isinstance(idx, bool)
                     and 0 <= idx < len(entries))
        if valid_idx:
            entry = entries[idx]

            if belongs_to == "previous" and idx > 0:
                prev_entry = entries[idx - 1]
                entry["fragment_of"] = idx - 1
                entry["fragment_reasoning"] = reasoning
                entry["taxonomy_code"] = prev_entry.get("taxonomy_code", "T")
                entry["taxonomy_confidence"] = 0.3  # Low confidence for fragments
                entry["is_fragment"] = True
                reconnected_count += 1

            elif belongs_to == "next" and idx < len(entries) - 1:
                next_entry = entries[idx + 1]
                entry["fragment_of"] = idx + 1
                entry["fragment_reasoning"] = reasoning
                entry["taxonomy_code"] = next_entry.get("taxonomy_code", "T")
                entry["taxonomy_confidence"] = 0.3
                entry["is_fragment"] = True
                reconnected_count += 1

            elif belongs_to == "standalone":
                entry["fragment_reasoning"] = f"[Confirmed standalone] {reasoning}"
    return reconnected_count


#: An entry text that opens a year group: a four-digit year, an optional
#: colon, then whitespace or the end of the text ("2019 <venue>", "2019:",
#: "2019"). A year that starts a range ("2019 - 2021", "2019/20") is the
#: entry's own date span, not a group heading (#1435).
_YEAR_GROUP_OPENER_RE = re.compile(r"\s*((?:19|20)\d{2})(?!\s*[-–—/]):?(?:\s|$)")

#: A hierarchy level that is nothing but a year ("2019", "2019:"): a year
#: heading stage 1b kept as a level of its own (#1435).
_YEAR_HEADING_LEVEL_RE = re.compile(r"\s*((?:19|20)\d{2})\s*:?\s*")

#: Any four-digit year in an entry's own text (#1435).
_ANY_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


class _YearGroup(NamedTuple):
    """Where an undated entry sits in a year-grouped list (#1435): the
    section (its hierarchy without a bare-year level) and the group's year."""

    section: tuple[str, ...]
    year: str


def _undated_year_groups(entries: list[dict]) -> list[_YearGroup | None]:
    """The year group of each entry, or None, index-aligned with `entries`.

    Some CVs list talks under years and write the year once: on the group's
    first line ("2019 <venue>") or as a heading level of its own. The other
    lines of the group carry no date, so the same venue visited in two years
    is two identical lines and the year is the only thing that separates
    them. A group runs from a year-opened entry over the following entries
    of the same section until the next year-opened entry. Only an entry
    with no year in its own text gets a group: a dated twin carries its own
    dates. `entries` must be in document order within each section.
    """
    open_year: dict[tuple[str, ...], str] = {}
    groups: list[_YearGroup | None] = []
    for entry in entries:
        levels = tuple(str(level) for level in entry.get("hierarchy") or [])
        heading = _YEAR_HEADING_LEVEL_RE.fullmatch(levels[-1]) if levels else None
        section = levels[:-1] if heading else levels
        text = entry.get("text")
        text = text if isinstance(text, str) else ""
        opener = _YEAR_GROUP_OPENER_RE.match(text)
        if opener:
            open_year[section] = opener.group(1)
        year = heading.group(1) if heading else open_year.get(section)
        has_own_year = _ANY_YEAR_RE.search(text) is not None
        groups.append(_YearGroup(section, year) if year and not has_own_year else None)
    return groups


def _in_different_year_groups(first: _YearGroup | None, second: _YearGroup | None) -> bool:
    """True when two entries are undated lines of one section filed under two
    different years: two events, not one written twice (#1435). A pair in
    two sections, or with an entry outside any year group, is compared as
    before."""
    return (first is not None and second is not None
            and first.section == second.section and first.year != second.year)


def detect_duplicates(entries: list[dict]) -> tuple[list[dict], list[dict]]:
    """
    Detect and flag duplicate entries: entries whose text is the same once
    case, punctuation and whitespace are ignored (`duplicate_key`).

    Duplicates occur when the same content appears under multiple CV sections
    (e.g., grants listed under both "Other Publications" and "Grant Support").

    A flagged entry is filtered out by stage 4 before extraction and never
    reaches the output, so a false positive is a silent content loss. That
    is why this is key EQUALITY and not a similarity ratio: it used to flag
    any pair at >= 0.9 SequenceMatcher similarity, and sibling records that
    share a long template differ by exactly the word or year that identifies
    them -- "Best Junior ... Award" (2019) vs "Best Senior ... Award" (2020),
    "... Airway Workshop" vs "... Suture Workshop" -- so the second one of
    each vanished (#945). A near-duplicate that differs by a real letter or
    digit (a citation re-typed with an extra initial, a template label left
    in) is now kept and rendered: a visible repeat the CV owner can delete,
    instead of a silent drop they never see. For the same reason, two
    identical undated lines filed under two different years of one section
    are not duplicates (`_undated_year_groups`, #1435), and neither are two
    identical lines the CV lists under two different codes that both render,
    or in two mentee rosters (`filed_twice_by_the_cv`, #1435, #2154).

    Args:
        entries: List of classified entries

    Returns:
        Tuple of (deduplicated_entries, duplicate_info)
        - deduplicated_entries: Entries with duplicates marked
        - duplicate_info: List of detected duplicate pairs
    """
    # Candidates for comparison: entries with enough text to be meaningfully
    # compared (skip near-empty fragments). The key is computed once per
    # candidate here rather than repeatedly inside the comparison loop below.
    candidates = []
    for idx, entry in enumerate(entries):
        text = entry.get("text", "")
        # `.get(..., "")` only substitutes when "text" is ABSENT -- an entry
        # with an explicit `"text": None` (or any other non-string value)
        # survives that default and reaches `len(text)` below, raising
        # TypeError. Such an entry has no content to meaningfully compare,
        # so it is simply excluded from duplicate detection, the same as an
        # entry that is merely too short.
        if not isinstance(text, str) or len(text) < 20:  # Skip very short/non-string entries
            continue
        candidates.append((idx, entry, duplicate_key(text)))
    year_groups = _undated_year_groups(entries)

    # Find duplicates
    duplicate_pairs = []
    seen_duplicates = set()  # Track which indices have been marked as duplicates

    # Every eligible pair is compared. O(n^2), but each comparison is a
    # plain string equality, so even the largest CV in the corpus (~1,150
    # candidates) costs milliseconds.
    for i, (idx1, entry1, key1) in enumerate(candidates):
        for idx2, entry2, key2 in candidates[i + 1:]:
            if idx1 in seen_duplicates and idx2 in seen_duplicates:
                continue

            if key1 == key2 and _in_different_year_groups(year_groups[idx1], year_groups[idx2]):
                # Kept apart only by the group year, which their text does
                # not carry: hand it to stage 4 so each renders dated (#1435).
                entry1[GROUP_YEAR_KEY] = year_groups[idx1].year
                entry2[GROUP_YEAR_KEY] = year_groups[idx2].year
            if (key1 == key2
                    and not _in_different_year_groups(year_groups[idx1], year_groups[idx2])
                    and not filed_twice_by_the_cv(source_placement(entry1), source_placement(entry2))):
                # A duplicate pair is recorded once per (idx1, idx2)
                # comparison that matches -- the loop above only *skips* a
                # pair when BOTH sides are already marked duplicate, so one
                # entry CAN appear in more than one recorded pair (e.g.
                # three identical entries A/B/C produce pairs (A,B) and
                # (A,C), both B and C marked duplicate, A left as the
                # surviving original).
                duplicate_pairs.append({
                    "entry1_idx": idx1,
                    "entry2_idx": idx2,
                    # Always 1.0 now (key equality); kept so the
                    # meta.duplicate_pairs artifact keeps its shape.
                    "similarity": 1.0,
                    "entry1_hierarchy": entry1.get("hierarchy", []),
                    "entry2_hierarchy": entry2.get("hierarchy", []),
                    "entry1_code": entry1.get("taxonomy_code"),
                    "entry2_code": entry2.get("taxonomy_code"),
                    "text_preview": entry1.get("text", "")[:100]
                })

                # Mark the second one as duplicate (keep the first)
                # Prefer M2 classification over T
                code1 = entry1.get("taxonomy_code") or ""
                code2 = entry2.get("taxonomy_code") or ""

                if code1.startswith(APPENDIX_TAXONOMY_PREFIX) and code2.startswith(M_SERIES_TAXONOMY_PREFIX):
                    # Second one is better classified, mark first as duplicate
                    seen_duplicates.add(idx1)
                elif code2.startswith(APPENDIX_TAXONOMY_PREFIX) and code1.startswith(M_SERIES_TAXONOMY_PREFIX):
                    # First one is better classified, mark second as duplicate
                    seen_duplicates.add(idx2)
                else:
                    # Default: mark second as duplicate
                    seen_duplicates.add(idx2)

    # Mark duplicates in entries
    for idx, entry in enumerate(entries):
        if idx in seen_duplicates:
            entry["is_duplicate"] = True
            entry["duplicate_note"] = "This entry appears elsewhere in the CV with the same content"

    return entries, duplicate_pairs
