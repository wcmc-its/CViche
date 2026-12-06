"""
Tests for centralized LLM client: call_llm() function with config resolution,
retry logic, normalized response format, and cost calculation.

Covers requirements: LLM-01, LLM-02, LLM-04
"""
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest

# Add src/ to path so unified_pipeline.llm_client is importable
# From tests/ -> backend/ -> web_interface/ -> project_root/ -> src/
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / "src"))

from unified_pipeline.config import reload_config

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bedrock_config():
    """Return a config dict with bedrock as provider."""
    return {
        "provider": "bedrock",
        "model": "anthropic.claude-3-haiku-20240307-v1:0",
        "temperature": 0,
        "max_tokens": None,
        "retry_count": 3,
    }


def _make_bedrock_response(content="test response", input_tokens=100,
                           output_tokens=50, total_tokens=150,
                           stop_reason="end_turn"):
    """Create a mock Bedrock Converse response dict."""
    return {
        "output": {
            "message": {
                "role": "assistant",
                "content": [{"text": content}],
            },
        },
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": total_tokens,
        },
        "stopReason": stop_reason,
    }


@pytest.fixture(autouse=True)
def reset_state():
    """Reset config cache and Bedrock client before each test.

    The client cache lives in llm.bedrock (#496), not llm_client --
    resetting a same-named attribute on llm_client itself would rebind only
    that module's name, not the global `_get_bedrock_client` read via
    `global` in the module that actually owns it, leaving the real cache
    unreset.
    """
    reload_config()
    import unified_pipeline.llm.bedrock as bedrock_mod
    bedrock_mod._bedrock_client = None
    yield
    reload_config()
    bedrock_mod._bedrock_client = None


# ---------------------------------------------------------------------------
# Normalized response format (LLM-04)
# ---------------------------------------------------------------------------

def test_normalized_response_cost():
    """cost field is computed via calculate_cost() with correct provider and model."""
    from unified_pipeline.config import calculate_cost
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response(input_tokens=1000, output_tokens=500, total_tokens=1500)

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}])

    expected_cost = calculate_cost(1000, 500, model="anthropic.claude-3-haiku-20240307-v1:0",
                                   provider="bedrock")
    assert result["cost"] == pytest.approx(expected_cost)


def test_normalized_response_latency():
    """latency_ms field is a positive integer measuring elapsed time."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response()

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}])

    assert isinstance(result["latency_ms"], int)
    assert result["latency_ms"] >= 0


def test_normalized_response_bedrock():
    """Bedrock response has exactly the same required keys as OpenAI."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response(
        content="extracted text",
        input_tokens=200,
        output_tokens=80,
        total_tokens=280,
        stop_reason="end_turn",
    )

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}])

    expected_keys = {"content", "prompt_tokens", "completion_tokens", "total_tokens",
                     "cache_read_tokens", "cache_write_tokens",
                     "cost", "model", "provider", "finish_reason", "latency_ms"}
    assert set(result.keys()) == expected_keys
    assert result["content"] == "extracted text"
    assert result["prompt_tokens"] == 200
    assert result["completion_tokens"] == 80
    assert result["total_tokens"] == 280
    # Mock response has no cacheRead/cacheWrite fields -> 0.
    assert result["cache_read_tokens"] == 0
    assert result["cache_write_tokens"] == 0
    assert result["finish_reason"] == "stop"
    assert result["provider"] == "bedrock"


# ---------------------------------------------------------------------------
# Provider dispatch
# ---------------------------------------------------------------------------

def test_call_llm_unsupported_provider():
    """call_llm raises ValueError for unsupported provider."""
    from unified_pipeline.llm_client import call_llm

    unsupported_config = {
        "provider": "azure",
        "model": "gpt-4o-mini",
        "temperature": 0,
        "max_tokens": None,
        "retry_count": 3,
    }
    with patch("unified_pipeline.llm_client.get_stage_config", return_value=unsupported_config):
        with pytest.raises(ValueError, match="Unsupported provider"):
            call_llm("stage_2", [{"role": "user", "content": "test"}])


def test_call_llm_propagates_config_error():
    """An unknown stage's config error reaches the caller untouched."""
    from unified_pipeline.llm_client import call_llm

    with patch("unified_pipeline.llm_client.get_stage_config",
               side_effect=ValueError("unknown stage")):
        with pytest.raises(ValueError, match="unknown stage"):
            call_llm("invalid_stage", [{"role": "user", "content": "test"}])


def test_call_llm_missing_provider_raises_keyerror():
    """A stage config without 'provider' fails loud on the key lookup rather
    than falling through to the unsupported-provider path."""
    from unified_pipeline.llm_client import call_llm

    config = _bedrock_config()
    del config["provider"]
    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=config):
        with pytest.raises(KeyError, match="provider"):
            call_llm("stage_2", [{"role": "user", "content": "test"}])


# ---------------------------------------------------------------------------
# Message validation (#640)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("messages", "problem"), [
    pytest.param("hello", r" must be a list", id="a-string-not-a-list"),
    pytest.param({"role": "user", "content": "x"}, r" must be a list",
                 id="one-message-not-a-list"),
    pytest.param([], r" must not be empty", id="empty-list"),
    pytest.param(["hello"], r"\[0\] must be a mapping", id="item-not-a-mapping"),
    pytest.param([{"content": "x"}], r"\[0\] has role None", id="no-role"),
    pytest.param([{"role": "tool", "content": "x"}], r"\[0\] has role 'tool'",
                 id="unknown-role"),
    pytest.param([{"role": ["user"], "content": "x"}], r"\[0\] has role \['user'\]",
                 id="role-not-a-string"),
    pytest.param([{"role": "user"}], r"\[0\] \(role 'user'\) has no content",
                 id="no-content"),
    pytest.param([{"role": "user", "content": None}], r"\[0\] \(role 'user'\) has no content",
                 id="content-none"),
    pytest.param([{"role": "system", "content": "s"}, {"role": "user"}],
                 r"\[1\] \(role 'user'\) has no content", id="later-item-no-content"),
])
def test_call_llm_rejects_malformed_messages_before_any_provider_call(messages, problem):
    """Decided on #640: an empty or malformed message list raises ValueError
    locally, naming what is wrong. No prompt is logged and no provider client
    is reached."""
    from unified_pipeline.llm_client import call_llm

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm_client.log_prompt_before_call") as before, \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as get_client, \
         pytest.raises(ValueError, match=rf"^call_llm messages{problem}"):
        call_llm("stage_2", messages)

    assert before.call_count == 0
    assert get_client.call_count == 0


@pytest.mark.parametrize("messages", [
    pytest.param([{"role": "user", "content": "x"}], id="user-only"),
    pytest.param([{"role": "system", "content": "s"}, {"role": "user", "content": "x"}],
                 id="system-then-user"),
    pytest.param([{"role": "user", "content": "x"}, {"role": "assistant", "content": "y"},
                  {"role": "user", "content": "z"}], id="multi-turn"),
])
def test_call_llm_sends_every_message_shape_a_caller_uses(messages):
    """The shapes the call sites send (string content; system, user and
    assistant roles) still reach the provider, once."""
    from unified_pipeline.llm_client import call_llm

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm_client.log_prompt_before_call", return_value="0" * 12), \
         patch("unified_pipeline.llm_client.log_prompt_response"), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as get_client:
        get_client.return_value.converse.return_value = _make_bedrock_response()
        result = call_llm("stage_2", messages)

    assert result["content"] == "test response"
    assert get_client.return_value.converse.call_count == 1


def test_call_llm_leaves_list_content_to_the_provider_adapter():
    """List (multimodal) content is not malformed: validation lets it through,
    and the Bedrock adapter refuses it as it always has (#265)."""
    from unified_pipeline.llm_client import call_llm

    content = [{"type": "text", "text": "segment this"}]
    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm_client.log_prompt_before_call", return_value="0" * 12), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client"), \
         pytest.raises(NotImplementedError, match="multimodal"):
        call_llm("stage_2", [{"role": "user", "content": content}])


# ---------------------------------------------------------------------------
# Bedrock provider (BED-01, TEST-01)
# ---------------------------------------------------------------------------

def test_call_llm_bedrock():
    """call_llm returns normalized dict for Bedrock provider."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response()

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}])

    assert isinstance(result, dict)
    assert result["content"] == "test response"
    assert result["provider"] == "bedrock"
    assert result["model"] == "anthropic.claude-3-haiku-20240307-v1:0"
    assert result["prompt_tokens"] == 100
    assert result["completion_tokens"] == 50
    assert result["total_tokens"] == 150
    assert result["finish_reason"] == "stop"  # mapped from end_turn
    assert "cost" in result
    assert "latency_ms" in result


def test_call_llm_bedrock_params():
    """call_llm passes modelId and temperature to Bedrock Converse API."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response()

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        call_llm("stage_2", [{"role": "user", "content": "classify"}],
                 response_format={"type": "json_object"})

        call_kwargs = mock_client.converse.call_args
        passed = call_kwargs.kwargs if call_kwargs.kwargs else call_kwargs[1]
        assert passed["modelId"] == "anthropic.claude-3-haiku-20240307-v1:0"
        assert passed["inferenceConfig"]["temperature"] == 0.0


def test_call_llm_bedrock_temperature():
    """call_llm passes temperature from config to Bedrock."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response()
    cfg = _bedrock_config()
    cfg["temperature"] = 0.7

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=cfg), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        call_llm("stage_2", [{"role": "user", "content": "test"}])

        call_kwargs = mock_client.converse.call_args
        passed = call_kwargs.kwargs if call_kwargs.kwargs else call_kwargs[1]
        assert passed["inferenceConfig"]["temperature"] == 0.7


def test_call_llm_bedrock_kwargs_override():
    """kwargs override config values for Bedrock calls."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response()

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}],
                          model="anthropic.claude-3-5-sonnet-20241022-v2:0",
                          temperature=0.5)

        call_kwargs = mock_client.converse.call_args
        passed = call_kwargs.kwargs if call_kwargs.kwargs else call_kwargs[1]
        assert passed["modelId"] == "anthropic.claude-3-5-sonnet-20241022-v2:0"
        assert passed["inferenceConfig"]["temperature"] == 0.5
        assert result["model"] == "anthropic.claude-3-5-sonnet-20241022-v2:0"


def test_call_llm_bedrock_system_message_separation():
    """Bedrock call separates system messages into the system parameter."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response()

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        messages = [
            {"role": "system", "content": "You are a classifier"},
            {"role": "user", "content": "Classify this"},
        ]
        call_llm("stage_2", messages)

        call_kwargs = mock_client.converse.call_args
        passed = call_kwargs.kwargs if call_kwargs.kwargs else call_kwargs[1]
        # System messages should be in system param, not in messages
        assert "system" in passed
        assert passed["system"][0]["text"] == "You are a classifier"
        # Only user message should be in messages
        assert len(passed["messages"]) == 1
        assert passed["messages"][0]["role"] == "user"
        assert passed["messages"][0]["content"] == [{"text": "Classify this"}]


def test_call_llm_bedrock_stop_reason_mapping():
    """Bedrock stopReason values are mapped to OpenAI finish_reason equivalents.
    A max_tokens reply raises (#2241); the result it carries is mapped too."""
    from unified_pipeline.llm.bedrock import LLMTruncatedError
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response(stop_reason="max_tokens")

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        with pytest.raises(LLMTruncatedError) as caught:
            call_llm("stage_2", [{"role": "user", "content": "test"}])

    assert caught.value.result["finish_reason"] == "length"  # mapped from max_tokens


def test_call_llm_bedrock_retry_on_throttle():
    """call_llm retries on Bedrock ThrottlingException and succeeds."""
    from botocore.exceptions import ClientError

    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response()

    throttle_error = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
        "Converse",
    )

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client, \
         patch("unified_pipeline.llm_client.time.sleep"):
        mock_client = MagicMock()
        mock_client.converse.side_effect = [
            throttle_error,
            throttle_error,
            mock_response,
        ]
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}])

    assert result["content"] == "test response"
    assert mock_client.converse.call_count == 3


def test_call_llm_bedrock_retry_exhausted():
    """call_llm raises ClientError when all Bedrock retries are exhausted.

    ModelTimeoutException, not ThrottlingException: since #912 a throttle is
    outage-class and waits out CVICHE_LLM_OUTAGE_BUDGET_SECONDS instead.
    """
    from botocore.exceptions import ClientError

    from unified_pipeline.llm_client import call_llm

    throttle_error = ClientError(
        {"Error": {"Code": "ModelTimeoutException", "Message": "Model timed out"}},
        "Converse",
    )

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client, \
         patch("unified_pipeline.llm_client.time.sleep"):
        mock_client = MagicMock()
        mock_client.converse.side_effect = [
            throttle_error, throttle_error, throttle_error, throttle_error,
        ]
        mock_get_client.return_value = mock_client

        with pytest.raises(ClientError):
            call_llm("stage_2", [{"role": "user", "content": "test"}])

    assert mock_client.converse.call_count == 4


def test_call_llm_bedrock_no_retry_on_access_denied():
    """call_llm raises AccessDeniedException immediately without retrying."""
    from botocore.exceptions import ClientError

    from unified_pipeline.llm_client import call_llm

    access_error = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "Not authorized"}},
        "Converse",
    )

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client, \
         patch("unified_pipeline.llm_client.time.sleep"):
        mock_client = MagicMock()
        mock_client.converse.side_effect = access_error
        mock_get_client.return_value = mock_client

        with pytest.raises(ClientError):
            call_llm("stage_2", [{"role": "user", "content": "test"}])

    assert mock_client.converse.call_count == 1


# ---------------------------------------------------------------------------
# JSON validation + retry (D-05, D-07)
# ---------------------------------------------------------------------------

def test_bedrock_json_valid_passthrough():
    """Valid JSON response passes through without retry."""
    from unified_pipeline.llm_client import call_llm

    valid_json = '{"category": "publications", "count": 5}'
    mock_response = _make_bedrock_response(content=valid_json)

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}],
                          response_format={"type": "json_object"})

    assert result["content"] == valid_json
    # Should only call converse once (no retry needed)
    assert mock_client.converse.call_count == 1


def test_bedrock_json_invalid_triggers_retry():
    """Invalid JSON response triggers one retry with stronger prompt hint."""
    from unified_pipeline.llm_client import call_llm

    invalid_json = "Here is the JSON: {bad}"
    valid_json = '{"category": "publications"}'
    first_response = _make_bedrock_response(content=invalid_json)
    retry_response = _make_bedrock_response(content=valid_json)

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.side_effect = [first_response, retry_response]
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}],
                          response_format={"type": "json_object"})

    assert result["content"] == valid_json
    # Should call converse twice (initial + retry)
    assert mock_client.converse.call_count == 2


def test_bedrock_json_second_failure_returns_as_is():
    """If retry also produces invalid JSON, return content as-is."""
    from unified_pipeline.llm_client import call_llm

    invalid_json_1 = "not json at all"
    invalid_json_2 = "still not json"
    first_response = _make_bedrock_response(content=invalid_json_1)
    retry_response = _make_bedrock_response(content=invalid_json_2)

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.side_effect = [first_response, retry_response]
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}],
                          response_format={"type": "json_object"})

    # Should return the retry content (not raise), per D-05
    assert result["content"] == invalid_json_2
    assert mock_client.converse.call_count == 2

# ---------------------------------------------------------------------------
# Markdown-fence stripping (Bedrock json_schema / json_object responses)
# ---------------------------------------------------------------------------

def test_strip_markdown_fences_plain_json_unchanged():
    """Content without fences is returned unchanged."""
    from unified_pipeline.llm_client import _strip_markdown_fences
    assert _strip_markdown_fences('{"x": 1}') == '{"x": 1}'


def test_strip_markdown_fences_json_lang_tag():
    """```json … ``` block is unwrapped to its inner content."""
    from unified_pipeline.llm_client import _strip_markdown_fences
    fenced = '```json\n{"x": 1}\n```'
    assert _strip_markdown_fences(fenced) == '{"x": 1}'


def test_strip_markdown_fences_bare_fences():
    """``` … ``` without a language tag also unwraps."""
    from unified_pipeline.llm_client import _strip_markdown_fences
    fenced = '```\n{"x": 1}\n```'
    assert _strip_markdown_fences(fenced) == '{"x": 1}'


def test_strip_markdown_fences_with_surrounding_whitespace():
    """Leading/trailing whitespace around the fence block is tolerated."""
    from unified_pipeline.llm_client import _strip_markdown_fences
    fenced = '   \n```json\n{"x": 1}\n```\n  '
    assert _strip_markdown_fences(fenced) == '{"x": 1}'


def test_strip_markdown_fences_preserves_inline_fences():
    """A response with inline (not whole-block) fences is left intact."""
    from unified_pipeline.llm_client import _strip_markdown_fences
    inline = 'Here is some text with ```inline``` fences in the middle.'
    assert _strip_markdown_fences(inline) == inline


def test_bedrock_json_schema_fenced_response_is_stripped():
    """Claude wraps JSON in markdown fences even when told not to.
    When response_format is json_schema (or json_object), the Bedrock path
    must strip the fence so callers can json.loads() the content directly.
    Without this, every parser that uses json_schema would crash with
    JSONDecodeError on the leading backtick."""
    from unified_pipeline.llm_client import call_llm

    fenced = '```json\n{"section_id": "orcid_id", "confidence": 0.99}\n```'
    mock_response = _make_bedrock_response(content=fenced)

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        result = call_llm(
            "stage_2",
            [{"role": "user", "content": "classify"}],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "x", "strict": True, "schema": {}},
            },
        )

    # Content must be the inner JSON, not the fenced wrapper.
    assert result["content"] == '{"section_id": "orcid_id", "confidence": 0.99}'
    # And it must round-trip through json.loads(), which is what parsers do.
    import json as _json
    parsed = _json.loads(result["content"])
    assert parsed["section_id"] == "orcid_id"
    # No retry should have fired -- the content was valid after stripping.
    assert mock_client.converse.call_count == 1


def test_bedrock_json_object_fenced_response_is_stripped():
    """Same fence-stripping applies to json_object responses (regression:
    previously the retry path fired and the second response was returned
    as-is, which could itself still be fenced)."""
    from unified_pipeline.llm_client import call_llm

    fenced = '```json\n{"x": 1}\n```'
    mock_response = _make_bedrock_response(content=fenced)

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}],
                          response_format={"type": "json_object"})

    assert result["content"] == '{"x": 1}'
    assert mock_client.converse.call_count == 1


def test_bedrock_json_schema_appends_json_only_hint():
    """Bedrock has no native structured-output mode, so a 'respond with
    valid JSON only' hint is appended to the system message whenever a
    JSON response is requested. Regression: the hint previously only
    fired for json_object, leaving json_schema callers unguarded."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response(content='{"x": 1}')

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        call_llm(
            "stage_2",
            [
                {"role": "system", "content": "You classify CVs."},
                {"role": "user", "content": "Classify this entry."},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "x", "strict": True, "schema": {}},
            },
        )

        passed = mock_client.converse.call_args.kwargs
        system_text = passed["system"][0]["text"]
        assert "valid JSON only" in system_text, (
            f"json_schema requests should append the JSON-only hint to the "
            f"Bedrock system message; got: {system_text!r}"
        )
# ---------------------------------------------------------------------------
# Lazy initialization
# ---------------------------------------------------------------------------

def test_bedrock_client_lazy_init():
    """Importing llm_client does not create a Bedrock client. First Bedrock call does."""
    import unified_pipeline.llm.bedrock as bedrock_mod
    import unified_pipeline.llm_client as mod

    # After import (and reset in fixture), client should be None
    assert bedrock_mod._bedrock_client is None

    mock_response = _make_bedrock_response()
    mock_client = MagicMock()
    mock_client.converse.return_value = mock_response

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("boto3.client", return_value=mock_client):

        mod.call_llm("stage_2", [{"role": "user", "content": "test"}])
        assert bedrock_mod._bedrock_client is not None


# ---------------------------------------------------------------------------
# Plan 02 integration: LLMUsage provider column
# ---------------------------------------------------------------------------

def test_llm_usage_provider_column():
    """LLMUsage model has a provider column with server_default='openai'."""
    # This test verifies Plan 02 output is present
    backend_path = str(Path(__file__).parent.parent)
    if backend_path not in sys.path:
        sys.path.insert(0, backend_path)

    from sqlalchemy import inspect as sa_inspect

    from app.models import LLMUsage

    # Check the column exists
    mapper = sa_inspect(LLMUsage)
    column_names = [c.key for c in mapper.mapper.column_attrs]
    assert "provider" in column_names

    # Check server_default
    provider_col = LLMUsage.__table__.columns["provider"]
    assert provider_col.server_default is not None
    assert "openai" in str(provider_col.server_default.arg)


# ---------------------------------------------------------------------------
# Load hardening: per-pod concurrency cap + retry backoff jitter
# ---------------------------------------------------------------------------

def test_max_concurrent_llm_calls_env_override(monkeypatch):
    import unified_pipeline.llm_client as mod
    monkeypatch.setenv("CVICHE_MAX_CONCURRENT_LLM_CALLS", "3")
    assert mod._get_max_concurrent_llm_calls() == 3
    # Non-positive or garbage falls back to the default (never wedge to zero).
    monkeypatch.setenv("CVICHE_MAX_CONCURRENT_LLM_CALLS", "0")
    assert mod._get_max_concurrent_llm_calls() == 8
    monkeypatch.setenv("CVICHE_MAX_CONCURRENT_LLM_CALLS", "garbage")
    assert mod._get_max_concurrent_llm_calls() == 8


def test_retry_backoff_uses_equal_jitter(monkeypatch):
    """Backoff waits land in [base/2, base] (equal jitter) so concurrent
    throttled callers don't retry in lockstep."""
    import random

    from botocore.exceptions import ClientError

    import unified_pipeline.llm_client as mod

    sleeps = []
    monkeypatch.setattr(mod.time, "sleep", lambda s: sleeps.append(s))
    # Pin the jitter a quarter of the way up [0, base/2], so a constant wait
    # (base, or base/2) fails instead of landing on an inclusive bound.
    monkeypatch.setattr(random, "uniform", lambda lo, hi: lo + (hi - lo) * 0.25)
    # If the error below ever turns outage-class, fail fast instead of spinning
    # against the real-clock 1800s outage budget with sleep mocked.
    monkeypatch.setenv("CVICHE_LLM_OUTAGE_BUDGET_SECONDS", "0.01")

    # Not ThrottlingException: outage-class since #912, on its own backoff.
    throttle = ClientError({"Error": {"Code": "ModelTimeoutException"}}, "Converse")

    def always_throttled():
        raise throttle

    with pytest.raises(ClientError):
        mod._call_with_retry(always_throttled, retry_count=3)

    # retry_count=3 -> sleeps before attempts 1,2,3 with exponential bases 1,2,4;
    # each wait is base/2 + uniform(0, base/2) = 0.625 * base under the pin.
    assert sleeps == [0.625, 1.25, 2.5]


def test_call_semaphore_released_on_success_and_failure(monkeypatch):
    """The in-flight-call slot must be returned whether the call succeeds or
    raises, so a pod can't slowly leak its way to a deadlock."""
    from botocore.exceptions import ClientError

    import unified_pipeline.llm_client as mod

    sem = mod._llm_call_semaphore
    initial = sem._value  # available permits (CPython BoundedSemaphore)

    result, api_seconds = mod._call_with_retry(lambda: "ok", retry_count=0)
    assert result == "ok"
    assert api_seconds >= 0  # timed the call itself (#274)
    assert sem._value == initial  # released after success

    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    non_retryable = ClientError({"Error": {"Code": "ValidationException"}}, "Converse")

    def fails():
        raise non_retryable

    with pytest.raises(ClientError):
        mod._call_with_retry(fails, retry_count=2)
    assert sem._value == initial  # released after failure too


# ---------------------------------------------------------------------------
# maxTokens runaway-generation floor
# (docs/analysis/HANDOFF-runaway-generation-maxtokens-2026-06-17.md)
# ---------------------------------------------------------------------------

def test_bedrock_floors_maxtokens_when_none():
    """When neither call site nor config sets max_tokens, _call_bedrock must
    still send a bounded maxTokens (the DEFAULT_MAX_TOKENS floor) instead of
    omitting it -- an omitted maxTokens lets Bedrock apply the model's ~64K
    default ceiling, the runaway tail this floor exists to bound."""
    from unified_pipeline.llm_client import DEFAULT_MAX_TOKENS, call_llm

    cfg = _bedrock_config()
    assert cfg["max_tokens"] is None  # precondition: nothing caps this call

    mock_response = _make_bedrock_response()
    with patch("unified_pipeline.llm_client.get_stage_config", return_value=cfg), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        call_llm("stage_2", [{"role": "user", "content": "runaway"}])

        passed = mock_client.converse.call_args.kwargs
        # The key is ALWAYS present...
        assert "maxTokens" in passed["inferenceConfig"]
        # ...floored at the conservative default...
        assert passed["inferenceConfig"]["maxTokens"] == DEFAULT_MAX_TOKENS
        # ...and well under the ~64K model default it replaces.
        assert passed["inferenceConfig"]["maxTokens"] < 64000


def test_bedrock_explicit_maxtokens_overrides_floor():
    """An explicit call-site max_tokens= is respected verbatim -- the floor
    only fills in the None case, it never clobbers a tighter explicit cap."""
    from unified_pipeline.llm_client import call_llm

    mock_response = _make_bedrock_response()
    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        call_llm("stage_4", [{"role": "user", "content": "extract"}],
                 max_tokens=500)

        passed = mock_client.converse.call_args.kwargs
        assert passed["inferenceConfig"]["maxTokens"] == 500


def test_bedrock_config_maxtokens_respected():
    """A per-stage YAML max_tokens (surfaced via config) is passed through and
    is not overridden by the floor."""
    from unified_pipeline.llm_client import call_llm

    cfg = _bedrock_config()
    cfg["max_tokens"] = 8000

    mock_response = _make_bedrock_response()
    with patch("unified_pipeline.llm_client.get_stage_config", return_value=cfg), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = mock_response
        mock_get_client.return_value = mock_client

        call_llm("stage_2", [{"role": "user", "content": "test"}])

        passed = mock_client.converse.call_args.kwargs
        assert passed["inferenceConfig"]["maxTokens"] == 8000


# ---------------------------------------------------------------------------
# #46: Bedrock json_schema enforced via forced Converse toolConfig
# ---------------------------------------------------------------------------

_GRANT_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "agency": {"type": "string"}},
    "required": ["title", "agency"],
    "additionalProperties": False,
}
_JSON_SCHEMA_RF = {
    "type": "json_schema",
    "json_schema": {"name": "grant_record", "strict": True, "schema": _GRANT_SCHEMA},
}


def _make_bedrock_tool_response(tool_input, name="grant_record",
                                input_tokens=100, output_tokens=50,
                                total_tokens=150):
    """Mock a Converse response where the model called a forced tool."""
    return {
        "output": {"message": {"role": "assistant", "content": [
            {"toolUse": {"toolUseId": "tu_1", "name": name, "input": tool_input}},
        ]}},
        "usage": {"inputTokens": input_tokens, "outputTokens": output_tokens,
                  "totalTokens": total_tokens},
        "stopReason": "tool_use",
    }


def test_bedrock_json_schema_sends_forced_toolconfig():
    """json_schema on the Bedrock path forces a single-tool call whose
    inputSchema IS the caller's schema (not just a prompt hint)."""
    from unified_pipeline.llm_client import call_llm

    resp = _make_bedrock_tool_response({"title": "T", "agency": "NIH"})
    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = resp
        mock_get_client.return_value = mock_client

        result = call_llm("parser_grants",
                          [{"role": "system", "content": "Parse grants."},
                           {"role": "user", "content": "..."}],
                          response_format=_JSON_SCHEMA_RF)

    passed = mock_client.converse.call_args.kwargs
    tc = passed["toolConfig"]
    assert tc["toolChoice"] == {"tool": {"name": "grant_record"}}
    spec = tc["tools"][0]["toolSpec"]
    assert spec["name"] == "grant_record"
    assert spec["inputSchema"] == {"json": _GRANT_SCHEMA}
    # The "respond with valid JSON only" hint must NOT be appended when the
    # schema is enforced via the tool (it contradicts a forced tool call).
    assert all("Respond with valid JSON only" not in s["text"]
               for s in passed.get("system", []))
    # content is the tool input re-serialized, so callers' json.loads() works.
    import json as _json
    assert _json.loads(result["content"]) == {"title": "T", "agency": "NIH"}
    assert result["finish_reason"] == "tool_calls"


def test_bedrock_json_schema_hard_fails_when_tool_not_used():
    """A forced tool that didn't fire means the schema wasn't enforced -- raise,
    never silently parse free text."""
    from unified_pipeline.llm_client import call_llm

    # stopReason != tool_use and a text block instead of toolUse.
    resp = {
        "output": {"message": {"role": "assistant",
                               "content": [{"text": "{\"title\": \"T\"}"}]}},
        "usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
        "stopReason": "end_turn",
    }
    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = resp
        mock_get_client.return_value = mock_client

        with pytest.raises(RuntimeError, match="tool call did not fire"):
            call_llm("parser_grants", [{"role": "user", "content": "x"}],
                     response_format=_JSON_SCHEMA_RF)


def test_bedrock_json_schema_tool_block_without_input_hard_fails():
    """A toolUse block that carries no `input` counts as the tool not firing."""
    from unified_pipeline.llm_client import call_llm

    resp = _make_bedrock_tool_response({})
    del resp["output"]["message"]["content"][0]["toolUse"]["input"]
    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = resp
        mock_get_client.return_value = mock_client

        with pytest.raises(RuntimeError, match="tool_input=missing"):
            call_llm("parser_grants", [{"role": "user", "content": "x"}],
                     response_format=_JSON_SCHEMA_RF)


def test_bedrock_json_object_still_uses_prompt_hint_not_toolconfig():
    """json_object (non-schema) callers keep the prompt-hint path -- no
    toolConfig -- so the fallback is unchanged."""
    from unified_pipeline.llm_client import call_llm

    resp = _make_bedrock_response(content='{"ok": true}', stop_reason="end_turn")
    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = resp
        mock_get_client.return_value = mock_client

        call_llm("stage_2", [{"role": "system", "content": "Do it."}],
                 response_format={"type": "json_object"})

    passed = mock_client.converse.call_args.kwargs
    assert "toolConfig" not in passed
    assert any("Respond with valid JSON only" in s["text"]
               for s in passed["system"])


def test_schema_tool_config_falls_back_for_non_object_schema():
    """Non-object top-level schema (Converse inputSchema requires object) ->
    None, so the caller uses the prompt-hint path instead."""
    from unified_pipeline.llm_client import _schema_tool_config
    assert _schema_tool_config(
        {"type": "json_schema",
         "json_schema": {"name": "x", "schema": {"type": "array"}}}) is None
    assert _schema_tool_config({"type": "json_object"}) is None
    assert _schema_tool_config(None) is None
    ok = _schema_tool_config(_JSON_SCHEMA_RF)
    assert ok["toolChoice"] == {"tool": {"name": "grant_record"}}


# ---------------------------------------------------------------------------
# Single logging exit point (#273)
# ---------------------------------------------------------------------------

def test_call_llm_logs_response_exactly_once_per_provider_path():
    """Every provider path logs the response exactly once.

    log_prompt_response used to be copy-pasted into all three return branches
    (OpenAI, Bedrock forced-tool, Bedrock text), so adding a fourth exit meant
    remembering a fourth copy -- and forgetting silently dropped the log. There
    is now one exit point; this pins it for both remaining (Bedrock) paths.
    """
    from unified_pipeline.llm_client import call_llm

    schema_fmt = {
        "type": "json_schema",
        "json_schema": {"name": "grant_record",
                        "schema": {"type": "object", "properties": {}}},
    }

    paths = []

    # 1. Bedrock text/json_object path
    with patch("unified_pipeline.llm_client.get_stage_config", return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client, \
         patch("unified_pipeline.llm_client.log_prompt_response") as logged:
        mock_get_client.return_value.converse.return_value = _make_bedrock_response()
        call_llm("stage_2", [{"role": "user", "content": "hi"}])
        paths.append(("bedrock-text", logged.call_count))

    # 2. Bedrock forced-tool json_schema path (#46)
    tool_response = {
        "output": {"message": {"content": [
            {"toolUse": {"name": "grant_record", "input": {"title": "x"}}},
        ]}},
        "stopReason": "tool_use",
        "usage": {"inputTokens": 100, "outputTokens": 50, "totalTokens": 150},
    }
    with patch("unified_pipeline.llm_client.get_stage_config", return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client, \
         patch("unified_pipeline.llm_client.log_prompt_response") as logged:
        mock_get_client.return_value.converse.return_value = tool_response
        call_llm("stage_2", [{"role": "user", "content": "hi"}],
                 response_format=schema_fmt)
        paths.append(("bedrock-tool", logged.call_count))

    assert paths == [("bedrock-text", 1), ("bedrock-tool", 1)]


def test_call_llm_unsupported_provider_logs_no_orphan_prompt():
    """An undispatchable provider must not leave a prompt log with no response.

    The raise now happens before log_prompt_before_call, so there is no dangling
    entry that nothing ever closes.
    """
    from unified_pipeline.llm_client import call_llm

    bad_cfg = {"provider": "azure", "model": "gpt-4o-mini", "temperature": 0,
               "max_tokens": None, "retry_count": 3}

    with patch("unified_pipeline.llm_client.get_stage_config", return_value=bad_cfg), \
         patch("unified_pipeline.llm_client.log_prompt_before_call") as before, \
         patch("unified_pipeline.llm_client.log_prompt_response") as after:
        with pytest.raises(ValueError, match="Unsupported provider"):
            call_llm("stage_2", [{"role": "user", "content": "test"}])

    assert before.call_count == 0
    assert after.call_count == 0


def test_call_llm_logs_every_call_option_the_handler_receives():
    """#1911: the prompt log names the whole invocation, not four fields of it.

    enable_prompt_caching changes the request the provider receives (a
    cachePoint block) and retry_count how many it may receive; neither was in
    the log before.
    """
    from unified_pipeline.llm_client import call_llm

    cfg = {**_bedrock_config(), "enable_prompt_caching": True, "retry_count": 2}
    with patch("unified_pipeline.llm_client.get_stage_config", return_value=cfg), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client, \
         patch("unified_pipeline.llm_client.log_prompt_before_call", return_value="0" * 12) as before, \
         patch("unified_pipeline.llm_client.log_prompt_response"):
        mock_get_client.return_value.converse.return_value = _make_bedrock_response()
        call_llm("stage_2", [{"role": "user", "content": "hi"}],
                 top_p=0.5, cancel_check=lambda: None)

    extra = before.call_args.kwargs["extra_parameters"]
    assert extra["enable_prompt_caching"] is True
    assert extra["retry_count"] == 2
    assert extra["top_p"] == 0.5  # a pass-through kwarg the handler forwards
    assert "cancel_check" not in extra


# ---------------------------------------------------------------------------
# latency_ms excludes retry backoff (#274)
# ---------------------------------------------------------------------------

def test_call_with_retry_excludes_backoff_from_api_seconds(monkeypatch):
    """api_seconds must time the API call, not the wait to get one through.

    The bug (#274): start_time was captured before _call_with_retry, which
    sleeps internally during backoff -- so a call that retried twice reported
    ~35s latency even when every attempt took milliseconds. Moving start_time
    to just before the dispatch (the fix as originally proposed) would NOT
    have fixed this, since the sleeps happen inside the call being timed.
    """
    from botocore.exceptions import ClientError

    import unified_pipeline.llm_client as mod

    # The backoff must burn REAL time, or a wall-clock implementation would pass
    # this test too. Stand in a short real sleep for the 1s/2s the code asks for
    # (grab the true sleep first -- mod.time IS the time module, so patching it
    # would otherwise make this recurse).
    real_sleep = time.sleep
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        real_sleep(0.05)

    monkeypatch.setattr(mod.time, "sleep", fake_sleep)

    throttle = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise throttle
        return "ok"

    result, api_seconds = mod._call_with_retry(flaky, retry_count=3)

    assert result == "ok"
    assert calls["n"] == 3        # two failures, then success
    assert sum(slept) >= 1.0      # the code asked for real backoff (1s + 2s bases)
    # Two backoffs actually burned ~0.10s of wall time. The successful call is a
    # no-op lambda, so a correct api_seconds is ~0 -- well under the backoff.
    # Timing the whole retry loop instead would report >= 0.10 here.
    assert api_seconds < 0.05


# ---------------------------------------------------------------------------
# Retry hardening (review follow-ups on #46)
# ---------------------------------------------------------------------------

def test_call_with_retry_rejects_negative_retry_count():
    """A negative retry_count must raise ValueError, not `raise None`.

    range(retry_count + 1) is empty for retry_count < 0, so the loop body never
    runs and execution falls through to `raise last_error` with last_error
    still None -- surfacing as a bare TypeError that names nothing useful.
    """
    from unified_pipeline.llm_client import _call_with_retry

    with pytest.raises(ValueError, match="retry_count must be >= 0"):
        _call_with_retry(lambda: "never called", retry_count=-1)


def test_bedrock_json_retry_backs_off_on_throttle():
    """A throttle on the stronger-hint JSON retry is retried, not raised.

    The retry used to call _call_bedrock bare (semaphore only), bypassing
    _call_with_retry -- so a ThrottlingException on that one call propagated
    immediately instead of backing off.
    """
    from botocore.exceptions import ClientError

    from unified_pipeline.llm_client import call_llm

    throttle = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
        "Converse",
    )
    valid_json = '{"category": "publications"}'

    with patch("unified_pipeline.llm_client.get_stage_config",
               return_value=_bedrock_config()), \
         patch("unified_pipeline.llm_client.time.sleep"), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.side_effect = [
            _make_bedrock_response(content="not json at all"),  # triggers retry
            throttle,                                           # retry throttled
            _make_bedrock_response(content=valid_json),         # backoff succeeds
        ]
        mock_get_client.return_value = mock_client

        result = call_llm("stage_2", [{"role": "user", "content": "test"}],
                          response_format={"type": "json_object"})

    assert result["content"] == valid_json
    assert mock_client.converse.call_count == 3


# ---------------------------------------------------------------------------
# _translate_messages multimodal guard (review #244 #5 / issue #265)
# ---------------------------------------------------------------------------

def test_translate_messages_wraps_string_content():
    """A plain string message becomes a Converse {"text": <str>} block."""
    from unified_pipeline.llm_client import _translate_messages
    system, msgs = _translate_messages([{"role": "user", "content": "hello"}])
    assert msgs == [{"role": "user", "content": [{"text": "hello"}]}]


def test_translate_messages_rejects_multimodal_list_content():
    """List (image_url) content must fail loud, not silently wrap as
    {"text": <list>} -- which botocore later rejects with ParamValidationError.
    pdf_vision sends exactly this shape on the (default) Bedrock path."""
    from unified_pipeline.llm_client import _translate_messages
    multimodal = [
        {"type": "text", "text": "segment this"},
        {"type": "image_url",
         "image_url": {"url": "data:image/jpeg;base64,AAAA", "detail": "low"}},
    ]
    with pytest.raises(NotImplementedError, match="multimodal"):
        _translate_messages([{"role": "user", "content": multimodal}])


def _converse_kwargs_for(model):
    """Run one plain call_llm against `model` and return the converse kwargs."""
    from unified_pipeline.llm_client import call_llm

    cfg = _bedrock_config()
    cfg["model"] = model
    with patch("unified_pipeline.llm_client.get_stage_config", return_value=cfg), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client:
        mock_client = MagicMock()
        mock_client.converse.return_value = _make_bedrock_response()
        mock_get_client.return_value = mock_client
        call_llm("stage_2", [{"role": "user", "content": "test"}])
        return mock_client.converse.call_args.kwargs


@pytest.mark.parametrize("model", ["us.anthropic.claude-sonnet-5", "anthropic.claude-sonnet-5"])
def test_bedrock_sonnet_5_omits_temperature_and_disables_thinking(model):
    """Sonnet 5 400s on any sampling parameter and thinks unless told not to."""
    passed = _converse_kwargs_for(model)
    assert "temperature" not in passed["inferenceConfig"]
    assert passed["inferenceConfig"]["maxTokens"] > 0
    assert passed["additionalModelRequestFields"] == {"thinking": {"type": "disabled"}}


@pytest.mark.parametrize("model", [
    "us.anthropic.claude-sonnet-4-6",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "us.anthropic.claude-sonnet-5-5",
])
def test_bedrock_other_models_keep_temperature_and_no_thinking_field(model):
    """Every model outside the no-sampling set keeps the old request shape."""
    passed = _converse_kwargs_for(model)
    assert passed["inferenceConfig"]["temperature"] == 0.0
    assert "additionalModelRequestFields" not in passed


# ---------------------------------------------------------------------------
# LlmUsage: the per-caller cost accumulator (#1177)
# ---------------------------------------------------------------------------

def test_llm_usage_sums_every_result_it_is_given():
    from unified_pipeline.llm_client import LlmUsage

    usage = LlmUsage()
    usage.add({"cost": 0.5, "prompt_tokens": 10, "completion_tokens": 4,
               "cache_read_tokens": 3, "cache_write_tokens": 1})
    usage.add({"cost": 0.25, "prompt_tokens": 20, "completion_tokens": 6})  # no cache keys

    assert usage.cost == pytest.approx(0.75)
    assert usage.token_totals() == {"prompt_tokens": 30, "completion_tokens": 10,
                                    "cache_read_tokens": 3, "cache_write_tokens": 1}


def test_llm_usage_is_exact_under_concurrent_adds():
    import threading

    from unified_pipeline.llm_client import LlmUsage

    usage = LlmUsage()
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        for _ in range(500):
            usage.add({"cost": 1.0, "prompt_tokens": 1})

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert usage.cost == 4000.0
    assert usage.prompt_tokens == 4000



# ---------------------------------------------------------------------------
# #2241: a reply cut off at the token cap
# ---------------------------------------------------------------------------

def _call_truncated(**kwargs):
    """call_llm on a Bedrock reply cut off at max_tokens; returns (outcome,
    log_prompt_response mock, models_used delta). outcome is the result, or
    the raised LLMTruncatedError."""
    from unified_pipeline.llm.bedrock import LLMTruncatedError
    from unified_pipeline.llm_client import call_llm, models_used

    before = models_used().get(_bedrock_config()["model"], 0)
    with patch("unified_pipeline.llm_client.get_stage_config", return_value=_bedrock_config()), \
         patch("unified_pipeline.llm.bedrock._get_bedrock_client") as mock_get_client, \
         patch("unified_pipeline.llm_client.log_prompt_response") as logged:
        mock_get_client.return_value.converse.return_value = _make_bedrock_response(
            content="cut sho", stop_reason="max_tokens")
        try:
            outcome = call_llm("stage_2", [{"role": "user", "content": "hi"}], **kwargs)
        except LLMTruncatedError as e:
            outcome = e
    return outcome, logged, models_used().get(_bedrock_config()["model"], 0) - before


def test_call_llm_logs_and_counts_a_truncated_reply_before_raising():
    from unified_pipeline.llm.bedrock import LLMTruncatedError

    error, logged, counted = _call_truncated()

    assert isinstance(error, LLMTruncatedError)
    assert logged.call_count == 1
    assert logged.call_args.kwargs["response"] is error.result  # cost and tokens in the prompt log
    assert error.result["cost"] > 0
    assert counted == 1


def test_call_llm_keep_truncated_returns_the_partial_reply(caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="unified_pipeline.llm_client"):
        result, logged, counted = _call_truncated(keep_truncated=True)

    assert (result["content"], result["finish_reason"]) == ("cut sho", "length")
    assert logged.call_count == 1
    assert counted == 1
    assert any("stage_2" in r.getMessage() and "max_tokens" in r.getMessage() for r in caplog.records)
    assert all("cut sho" not in r.getMessage() for r in caplog.records)


def test_keep_truncated_is_not_forwarded_to_the_provider():
    from unified_pipeline.llm_client import _resolve_call_config

    with patch("unified_pipeline.llm_client.get_stage_config", return_value=_bedrock_config()):
        cfg = _resolve_call_config("stage_2", {"keep_truncated": True})

    assert cfg["keep_truncated"] is True
    assert "keep_truncated" not in cfg["extra_kwargs"]


def test_llm_usage_counts_truncated_results():
    from unified_pipeline.llm_client import LlmUsage

    usage = LlmUsage()
    usage.add({"cost": 0.1, "finish_reason": "stop"})
    usage.add({"cost": 0.2, "finish_reason": "length"})
    usage.add({"cost": 0.3})

    assert usage.truncated_calls == 1
    assert usage.cost == pytest.approx(0.6)


def _truncation(n_items):
    from unified_pipeline.llm.bedrock import LLMTruncatedError

    return LLMTruncatedError("cut", stop_reason="max_tokens",
                             result={"content": "", "cost": float(n_items)})


def _splitting_run(items, cut, **kwargs):
    """split_on_truncation over a stub call whose reply is cut off when
    `cut(part)` holds."""
    from unified_pipeline.llm_client import split_on_truncation

    calls, cut_off, singles = [], [], []

    def call(part):
        calls.append(list(part))
        if cut(part):
            raise _truncation(len(part))
        return [item * 10 for item in part]

    outcomes = split_on_truncation(
        items, call, on_truncated=lambda e: cut_off.append(e.cost),
        on_single_truncated=lambda part, e: singles.append(list(part)) or ["fallback"], **kwargs)
    return outcomes, calls, cut_off, singles


def _above(cap):
    return lambda part: len(part) > cap


def _holding(item):
    """Cut off whenever the part holds `item`: one entry whose reply runs away."""
    return lambda part: item in part


def test_split_on_truncation_returns_one_call_when_nothing_is_cut_off():
    outcomes, calls, cut_off, singles = _splitting_run([1, 2, 3], _above(3))

    assert outcomes == [[10, 20, 30]]
    assert (calls, cut_off, singles) == ([[1, 2, 3]], [], [])


def test_split_on_truncation_halves_until_each_part_fits():
    outcomes, calls, cut_off, singles = _splitting_run(
        list(range(1, 9)), lambda part: 8 in part and len(part) > 1)

    assert outcomes == [[10, 20, 30, 40], [50, 60], [70], [80]]  # every item, in order
    assert calls == [[1, 2, 3, 4, 5, 6, 7, 8], [1, 2, 3, 4], [5, 6, 7, 8], [5, 6], [7, 8], [7], [8]]
    assert cut_off == [8.0, 4.0, 2.0]  # every cut-off call reaches on_truncated
    assert singles == []


def test_split_on_truncation_never_resends_the_same_items():
    _outcomes, calls, _cut_off, _singles = _splitting_run(list(range(7)), _holding(6))

    sent = [tuple(call) for call in calls]
    assert len(sent) == len(set(sent))


def test_split_on_truncation_gives_one_item_still_cut_off_to_the_failure_path():
    outcomes, calls, cut_off, singles = _splitting_run([1, 2, 3, 4], _holding(4))

    assert outcomes == [[10, 20], [30], ["fallback"]]
    assert singles == [[4]]
    assert calls == [[1, 2, 3, 4], [1, 2], [3, 4], [3], [4]]
    assert cut_off == [4.0, 2.0, 1.0]


def test_split_on_truncation_stops_when_both_halves_are_still_cut_off():
    """A reply cut off whatever the batch's size (a repetition loop) costs
    three calls, not 2n - 1: every item then takes the failure path."""
    items = list(range(50))
    outcomes, calls, cut_off, singles = _splitting_run(items, lambda part: True)

    assert calls == [items, items[:25], items[25:]]
    assert cut_off == [50.0, 25.0, 25.0]
    assert singles == [[item] for item in items]
    assert outcomes == [["fallback"]] * 50


def test_split_on_truncation_stops_below_the_top_when_both_halves_are_cut_off():
    outcomes, calls, _cut_off, singles = _splitting_run(
        list(range(1, 9)), lambda part: bool({5, 8} & set(part)))

    assert calls == [[1, 2, 3, 4, 5, 6, 7, 8], [1, 2, 3, 4], [5, 6, 7, 8], [5, 6], [7, 8]]
    assert singles == [[5], [6], [7], [8]]
    assert outcomes == [[10, 20, 30, 40]] + [["fallback"]] * 4


def test_split_on_truncation_splits_where_split_at_says():
    outcomes, calls, _cut_off, _singles = _splitting_run(
        [1, 2, 3, 4, 5], _above(3), split_at=lambda part: 1)

    assert calls == [[1, 2, 3, 4, 5], [1], [2, 3, 4, 5], [2], [3, 4, 5]]
    assert outcomes == [[10], [20], [30, 40, 50]]


@pytest.mark.parametrize("bad", [0, 3])
def test_split_on_truncation_refuses_a_split_with_an_empty_half(bad):
    with pytest.raises(ValueError, match="empty"):
        _splitting_run([1, 2, 3], _above(1), split_at=lambda part: bad)


def test_split_on_truncation_lets_other_errors_through():
    from unified_pipeline.llm_client import split_on_truncation

    def call(_part):
        raise ValueError("not a truncation")

    with pytest.raises(ValueError):
        split_on_truncation([1, 2], call, on_truncated=lambda e: None,
                            on_single_truncated=lambda part, e: None)
