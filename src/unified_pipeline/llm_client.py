"""
Centralized LLM client for CV parsing pipeline.

Provides call_llm() as the single entry point for all LLM API calls.
Pipeline stages should use this instead of direct SDK calls.

Supports:
- Config-driven model selection (via llm_config.yaml)
- Normalized response format (same dict shape across call sites)
- Built-in retry with exponential backoff on transient errors
- Automatic cost calculation per call
- Lazy client initialization (no import-time side effects)
- AWS Bedrock, the only supported provider (#953)

Usage:
    from unified_pipeline.llm_client import call_llm

    result = call_llm(
        stage="stage_3b",
        messages=[{"role": "user", "content": "Classify this entry..."}],
        response_format={"type": "json_object"},
    )
    print(result["content"])   # LLM response text
    print(result["cost"])      # Cost in USD
    print(result["provider"])  # "bedrock"

The provider-specific call/parse logic lives in unified_pipeline.llm
(bedrock.py, retry.py, #496) -- this module is the thin facade every
pipeline stage imports, plus the config resolution and cost/provenance
tracking that don't belong to the provider adapter. A handful of private
names are re-imported here (not called locally) solely because
web_interface/backend/tests/test_llm_client.py still reaches for them at
this path -- see that file before renaming or dropping any of them.
"""

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from unified_pipeline.config import get_stage_config
from unified_pipeline.core.prompt_logger import (
    log_prompt_before_call,
    log_prompt_response,
)
from unified_pipeline.llm.bedrock import (
    DEFAULT_MAX_TOKENS,
    LLMTruncatedError,
    _handle_bedrock,
    _schema_tool_config,
    _strip_markdown_fences,
    _translate_messages,
)
from unified_pipeline.llm.retry import (
    _call_with_retry,
    _get_llm_timeout_seconds,
    _get_max_concurrent_llm_calls,
    _llm_call_semaphore,
)

logger = logging.getLogger(__name__)

# `import time` is otherwise unused here: it exists so
# `unified_pipeline.llm_client.time` still resolves for
# test_llm_client.py's `mod.time` / `patch("...llm_client.time.sleep")`
# references. The real time.sleep() call lives in llm.retry now, but since
# `time` is a single shared module object, patching .sleep through either
# name patches the same global attribute.


@dataclass
class LlmUsage:
    """Running cost and token totals for the call_llm results a caller feeds it.

    Stages that keep no cost of their own (1a's segmentation calls, stage 6)
    take one of these and ``add`` every call_llm result, so the driver reports
    what the client actually priced instead of an estimate (#1177). Thread-safe:
    stage code may call from pool threads.
    """

    cost: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    #: Results added whose reply was cut off at the token cap (finish_reason
    #: "length"): a keep_truncated result, or a LLMTruncatedError's.
    truncated_calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def token_totals(self) -> dict:
        """The token counts under the key names stage metadata uses."""
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
        }

    def add(self, llm_result: dict) -> None:
        """Fold one call_llm result into the totals."""
        with self._lock:
            self.cost += llm_result.get("cost", 0.0)
            self.prompt_tokens += llm_result.get("prompt_tokens", 0)
            self.completion_tokens += llm_result.get("completion_tokens", 0)
            self.cache_read_tokens += llm_result.get("cache_read_tokens", 0)
            self.cache_write_tokens += llm_result.get("cache_write_tokens", 0)
            self.truncated_calls += int(llm_result.get("finish_reason") == TRUNCATED_FINISH_REASON)


#: The finish_reason a result carries when its reply was cut off at a token
#: limit: STOP_REASON_MAP's value for both TRUNCATED_STOP_REASONS.
TRUNCATED_FINISH_REASON = "length"


# Keys call_llm consumes itself; everything else in **kwargs is forwarded to the
# provider SDK untouched.
_EXPLICIT_KWARGS = frozenset({
    "provider", "model", "temperature", "max_tokens", "retry_count", "stage",
    "enable_prompt_caching", "cancel_check", "keep_truncated",
})


def _resolve_call_config(stage: str, kwargs: dict) -> dict:
    """Merge the stage's YAML config with per-call kwarg overrides."""
    config = get_stage_config(stage)
    return {
        # For provider-layer log lines (e.g. the #1174 content-filter fallback).
        "stage": stage,
        "provider": kwargs.get("provider", config["provider"]),
        "model": kwargs.get("model", config["model"]),
        "temperature": kwargs.get("temperature", config["temperature"]),
        "max_tokens": kwargs.get("max_tokens", config["max_tokens"]),
        "retry_count": kwargs.get("retry_count", config["retry_count"]),
        "enable_prompt_caching": kwargs.get(
            "enable_prompt_caching", config.get("enable_prompt_caching", False)
        ),
        # Raises to cancel; never returns True. Forwarded to
        # llm.retry._call_with_retry so a cancel fires between retry
        # attempts, not just before the call is first dispatched.
        "cancel_check": kwargs.get("cancel_check"),
        # True: a reply cut off at the token cap is returned, not raised.
        "keep_truncated": kwargs.get("keep_truncated", False),
        "extra_kwargs": {k: v for k, v in kwargs.items() if k not in _EXPLICIT_KWARGS},
    }


# The roles a message may carry. The Bedrock adapter lifts "system" into the
# Converse system block and sends the rest as turns (_translate_messages);
# Converse accepts no turn role but "user" and "assistant".
_MESSAGE_ROLES = frozenset({"system", "user", "assistant"})


def _validate_messages(messages: object) -> None:
    """Raise ValueError for a message list the provider cannot accept (#640).

    Only what is broken for every caller: not a list, an empty list, an item
    that is not a mapping, a role outside _MESSAGE_ROLES, or no content. The
    content's type is left to the adapter: list (multimodal) content is a
    shape, which _translate_messages refuses on its own terms (#265).
    """
    if not isinstance(messages, list):
        raise ValueError(f"call_llm messages must be a list, got {type(messages).__name__}")
    if not messages:
        raise ValueError("call_llm messages must not be empty")
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            raise ValueError(
                f"call_llm messages[{index}] must be a mapping, got {type(message).__name__}")
        role = message.get("role")
        if not isinstance(role, str) or role not in _MESSAGE_ROLES:
            raise ValueError(
                f"call_llm messages[{index}] has role {role!r}; "
                f"expected one of {sorted(_MESSAGE_ROLES)}")
        if message.get("content") is None:
            raise ValueError(f"call_llm messages[{index}] (role {role!r}) has no content")


_PROVIDER_HANDLERS = {
    "bedrock": _handle_bedrock,
}


# Which models actually served this process's calls, counted at call_llm's
# single exit point.
#
# run_full_pipeline stamped a hardcoded "Model: gpt-5.1" on every run while the
# work ran on Bedrock Sonnet/Haiku (#444). The deeper problem is that there is
# no single model to print: llm_config.yaml resolves per stage, and stage_3b is
# deliberately on Haiku for accuracy and cost. Counting what was actually called
# is a measurement rather than a second assertion that can drift from reality
# the way the first one did -- it is also the only variant immune to a stale
# deployment CVICHE_LLM_MODEL and to the model= kwarg in prompt_ab_tester.
#
# Process-local and never reset: a CLI run is one pipeline. The web backend
# runs many pipelines per process, so it must not read this as per-run.
_MODELS_USED = Counter()
_MODELS_USED_LOCK = threading.Lock()


def models_used() -> dict:
    """Model id -> completed calls, for this process. Empty before any call."""
    with _MODELS_USED_LOCK:
        return dict(_MODELS_USED)


def format_models_used() -> str:
    """One-line provenance summary, busiest model first."""
    counts = models_used()
    if not counts:
        return "none (no LLM calls recorded)"
    return ", ".join(
        f"{model} ({n} call{'' if n == 1 else 's'})"
        for model, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def call_llm(stage: str, messages: list, response_format=None, **kwargs) -> dict:
    """Centralized LLM call with config resolution, retries, and cost tracking.

    Args:
        stage: Pipeline stage identifier (e.g., "stage_3b", "stage_4")
        messages: List of message dicts [{"role": "user", "content": "..."}]
        response_format: Optional response format (e.g., {"type": "json_object"})
        **kwargs: Override config values -- model, temperature, max_tokens, etc.

    Returns:
        Normalized response dict with keys:
        - content (str): LLM response text
        - prompt_tokens (int): Total input token count (uncached + cache
          read + cache write). With Bedrock caching on, the SDK's own
          `inputTokens` is the uncached portion only, so this is
          synthesized to keep downstream token tracking intact.
        - completion_tokens (int): Output token count
        - total_tokens (int): prompt_tokens + completion_tokens
        - cache_read_tokens (int): Input tokens served from prompt cache
          (priced at 0.1x input). 0 when caching is off or not supported.
        - cache_write_tokens (int): Input tokens written to prompt cache
          (priced at 1.25x input). 0 when caching is off or not supported.
        - cost (float): Cost in USD
        - model (str): Model used
        - provider (str): Provider used ("bedrock")
        - finish_reason (str): Why generation stopped
        - latency_ms (int): API response time in milliseconds -- the time the
          provider call itself took. Retry backoff sleeps, failed attempts and
          time queued on the concurrency semaphore are excluded by design, so
          this is safe to aggregate in cost/perf dashboards (#274). On the
          Bedrock JSON-repair path it is the sum of both live calls.

    Raises:
        ValueError: If messages is empty or malformed (_validate_messages),
            or provider is not supported
        botocore.exceptions.ClientError: On non-retryable Bedrock errors or
            exhausted retries
        LLMTruncatedError: The reply was cut off at the token cap. It is
            logged and counted like a returned call first; its ``result``
            carries the partial text and what the call cost. Not raised with
            ``keep_truncated=True``: the result is returned instead, its
            finish_reason TRUNCATED_FINISH_REASON and its content the partial
            reply. That is for a caller that makes one call, not a batch it
            could split (split_on_truncation), and whose handling of a partial
            reply is already the outcome it wants.
    """
    # First: a structurally broken message list (see _validate_messages)
    # never reaches the prompt log or an API (#640). Content type is left to
    # the adapter.
    _validate_messages(messages)
    cfg = _resolve_call_config(stage, kwargs)

    handler = _PROVIDER_HANDLERS.get(cfg["provider"])
    if handler is None:
        # Before log_prompt_before_call: a provider we can't dispatch to never
        # reaches an API, so logging a prompt for it would leave an orphan entry
        # that no response ever closes.
        raise ValueError(
            f"Unsupported provider: {cfg['provider']}. "
            f"Supported providers: {', '.join(sorted(_PROVIDER_HANDLERS))}."
        )

    log_id = log_prompt_before_call(
        messages=messages,
        model=cfg["model"],
        purpose=stage,
        temperature=cfg["temperature"],
        response_format=response_format,
        max_tokens=cfg["max_tokens"],
        context={"provider": cfg["provider"]},
        caller_file="llm_client.py",
        # Everything else the handler sends or acts on, so the log is the whole
        # invocation (#1911). cancel_check is a callable, not a call option.
        extra_parameters={
            "enable_prompt_caching": cfg["enable_prompt_caching"],
            "retry_count": cfg["retry_count"],
            **cfg["extra_kwargs"],
        },
    )

    try:
        result = handler(messages, response_format, cfg)
    except LLMTruncatedError as e:
        # A cut-off reply was billed like any other: log it and count its
        # model exactly as a returned call, then let the caller decide.
        _record_response(log_id, stage, cfg, e.result)
        if not cfg["keep_truncated"]:
            raise
        logger.warning("LLM reply for %s was cut off (stopReason=%s); returning the partial reply",
                       stage, e.stop_reason)
        return e.result
    _record_response(log_id, stage, cfg, result)
    return result


def _record_response(log_id: object, stage: str, cfg: dict, result: dict) -> None:
    """Log one call's response and count the model that served it.

    The single exit point. Previously this block was copy-pasted into all three
    return branches, so a change to the logging signature had to land in three
    places and missing one silently dropped the log (#273).
    """
    log_prompt_response(
        log_id=log_id,
        response=result,
        purpose=stage,
        elapsed_time=result["latency_ms"] / 1000.0,
    )
    # Record what actually served the call, not what was configured (#444).
    with _MODELS_USED_LOCK:
        _MODELS_USED[result.get("model") or cfg["model"]] += 1


def _middle(items: Sequence) -> int:
    """split_on_truncation's default split point: half way."""
    return len(items) // 2


def split_on_truncation[Item, Outcome](
    items: Sequence[Item],
    call: Callable[[Sequence[Item]], Outcome],
    *,
    on_truncated: Callable[[LLMTruncatedError], None],
    on_single_truncated: Callable[[Sequence[Item], LLMTruncatedError], Outcome],
    split_at: Callable[[Sequence[Item]], int] = _middle,
) -> list[Outcome]:
    """``call(items)``, and when its reply is cut off, ``call`` on each half of
    ``items`` instead, down to one item: the same batch is never re-sent at the
    same cap. Returns one outcome per call that answered, in item order.

    ``on_truncated`` gets every LLMTruncatedError, so the caller adds the cut
    call's billed ``result`` to its totals. One item that is still cut off
    gets the caller's ``on_single_truncated([item], error)`` instead -- its
    failure path, which returns an outcome or raises.

    Splitting stops when both halves of a split are still cut off: a reply
    that runs away whatever the batch's size (a repetition loop) would
    otherwise make 2n - 1 calls for n items, each billed up to the cap. Every
    item of both halves then takes ``on_single_truncated`` one at a time. So
    a batch cut off at every size makes 3 calls. Otherwise only one half of a
    split is split again, so a batch makes at most 1 + 2 * d calls, d being
    the number of splits from the batch down to one item: ceil(log2 n) for
    half-way splits. An uneven ``split_at`` makes d larger, up to n - 1
    (stage 2's record-aligned split: 19 calls for a 50-line batch).

    ``split_at(part)`` is where a part splits, 0 < split_at(part) < len(part);
    half way by default.
    """
    def attempt(part: Sequence[Item]) -> tuple[list[Outcome], LLMTruncatedError | None]:
        try:
            return [call(part)], None
        except LLMTruncatedError as e:
            on_truncated(e)
            return [], e

    def fall_back(part: Sequence[Item], error: LLMTruncatedError) -> list[Outcome]:
        return [on_single_truncated(part[i:i + 1], error) for i in range(len(part))]

    def split(part: Sequence[Item], error: LLMTruncatedError) -> list[Outcome]:
        """The outcomes for ``part``, whose own call was cut off with ``error``."""
        if len(part) <= 1:
            return fall_back(part, error)
        middle = split_at(part)
        if not 0 < middle < len(part):
            raise ValueError(f"split_at gave {middle} for {len(part)} items: a half would be empty")
        halves = (part[:middle], part[middle:])
        answers = [attempt(half) for half in halves]
        if all(cut is not None for _, cut in answers):
            logger.warning("Both halves of a cut-off batch were cut off again; its %d items "
                           "take the failure path without further splitting", len(part))
            return [outcome for half, (_, cut) in zip(halves, answers, strict=True)
                    for outcome in fall_back(half, cut)]
        return [outcome for half, (outcomes, cut) in zip(halves, answers, strict=True)
                for outcome in (outcomes if cut is None else split(half, cut))]

    outcomes, cut = attempt(items)
    return outcomes if cut is None else split(items, cut)
