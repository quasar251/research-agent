"""``create_chat_completion`` argument building: per-call overrides and limits.

Two separate real-world constraints meet in this function:

* ``llm_kwargs`` / ``LLM_KWARGS`` are the documented per-provider escape hatch
  and must win over the temperature it computes itself, or a provider that
  accepts exactly one temperature (Moonshot's kimi-k3 rejects anything but 1)
  cannot be used at all;
* ``max_tokens`` has to pass straight through uncapped -- the old hard 32k
  ceiling silently truncated long report generations -- while absurd values are
  still rejected before a provider is ever built, so a typo fails fast instead
  of billing a doomed request.
* the DeepSeek-only ``thinking`` switch must stay invisible to every other
  provider: ``extra_body={"thinking": ...}`` sent to OpenAI or Anthropic is at
  best ignored, and ``deepseek-reasoner`` cannot honour it at all.
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.utils.llm import create_chat_completion


async def _provider_kwargs(monkeypatch, *, env=None, **call_kwargs):
    """Call ``create_chat_completion`` and return the kwargs handed to ``get_llm``."""
    if env is not None:
        monkeypatch.setenv("LLM_KWARGS", env)
    else:
        monkeypatch.delenv("LLM_KWARGS", raising=False)

    provider = MagicMock()
    provider.get_chat_response = AsyncMock(return_value="ok")
    with patch("backend.utils.llm.get_llm", return_value=provider) as mock_get_llm:
        await create_chat_completion(
            messages=[{"role": "user", "content": "Generate a report"}],
            model="kimi-k3",
            llm_provider="openai",
            **call_kwargs,
        )
    return mock_get_llm.call_args.kwargs


# --- llm_kwargs escape hatch --------------------------------------------- #

@pytest.mark.asyncio
async def test_llm_kwargs_temperature_overrides_the_computed_one(monkeypatch):
    kwargs = await _provider_kwargs(
        monkeypatch, temperature=0.35, llm_kwargs={"temperature": 1}
    )
    assert kwargs["temperature"] == 1


@pytest.mark.asyncio
async def test_env_llm_kwargs_temperature_overrides_the_computed_one(monkeypatch):
    kwargs = await _provider_kwargs(
        monkeypatch, temperature=0.35, env=json.dumps({"temperature": 1})
    )
    assert kwargs["temperature"] == 1


@pytest.mark.asyncio
async def test_computed_temperature_still_applies_without_an_override(monkeypatch):
    kwargs = await _provider_kwargs(monkeypatch, temperature=0.35)
    assert kwargs["temperature"] == 0.35


@pytest.mark.asyncio
async def test_llm_kwargs_still_override_other_computed_fields(monkeypatch):
    kwargs = await _provider_kwargs(
        monkeypatch, max_tokens=4000, llm_kwargs={"max_tokens": 64_000}
    )
    assert kwargs["max_tokens"] == 64_000


# --- max_tokens ----------------------------------------------------------- #

@pytest.mark.asyncio
async def test_large_max_tokens_passes_through_uncapped():
    provider = MagicMock()
    provider.get_chat_response = AsyncMock(side_effect=["ok-64000", "ok-128000"])

    with patch("backend.utils.llm.get_llm", return_value=provider) as mock_get_llm:
        for max_tokens, expected in ((64_000, "ok-64000"), (128_000, "ok-128000")):
            result = await create_chat_completion(
                messages=[{"role": "user", "content": "Generate a report"}],
                model="claude-sonnet-4-6",
                max_tokens=max_tokens,
                llm_provider="anthropic",
            )
            assert result == expected

    assert [
        call.kwargs["max_tokens"] for call in mock_get_llm.call_args_list
    ] == [64_000, 128_000]


@pytest.mark.asyncio
async def test_absurd_max_tokens_is_rejected_before_building_a_provider():
    with patch("backend.utils.llm.get_llm") as mock_get_llm:
        with pytest.raises(ValueError, match="env vars|typos"):
            await create_chat_completion(
                messages=[{"role": "user", "content": "Generate a report"}],
                model="claude-sonnet-4-6",
                max_tokens=1_000_000,
                llm_provider="anthropic",
            )

    mock_get_llm.assert_not_called()


# --- DeepSeek thinking switch -------------------------------------------- #

async def _thinking_kwargs(monkeypatch, *, model, llm_provider, **call_kwargs):
    monkeypatch.delenv("LLM_KWARGS", raising=False)
    provider = MagicMock()
    provider.get_chat_response = AsyncMock(return_value="ok")
    with patch("backend.utils.llm.get_llm", return_value=provider) as mock_get_llm:
        await create_chat_completion(
            messages=[{"role": "user", "content": "Return JSON"}],
            model=model,
            llm_provider=llm_provider,
            **call_kwargs,
        )
    return mock_get_llm.call_args.kwargs


@pytest.mark.asyncio
async def test_thinking_false_disables_it_for_deepseek(monkeypatch):
    kwargs = await _thinking_kwargs(
        monkeypatch, model="deepseek-flash", llm_provider="deepseek", thinking=False
    )
    assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}


@pytest.mark.asyncio
async def test_thinking_true_enables_it_explicitly(monkeypatch):
    kwargs = await _thinking_kwargs(
        monkeypatch, model="deepseek-flash", llm_provider="deepseek", thinking=True
    )
    assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}


@pytest.mark.asyncio
async def test_no_thinking_argument_leaves_the_request_untouched(monkeypatch):
    # Default None: every pre-existing caller keeps sending exactly what it
    # used to. No field, no behaviour change.
    kwargs = await _thinking_kwargs(
        monkeypatch, model="deepseek-flash", llm_provider="deepseek"
    )
    assert "extra_body" not in kwargs


@pytest.mark.asyncio
async def test_thinking_is_never_sent_to_another_provider(monkeypatch):
    # ``thinking`` is a DeepSeek field; OpenAI/Anthropic reject or ignore it.
    kwargs = await _thinking_kwargs(
        monkeypatch, model="kimi-k3", llm_provider="openai", thinking=False
    )
    assert "extra_body" not in kwargs


@pytest.mark.asyncio
async def test_thinking_is_never_sent_to_deepseek_reasoner(monkeypatch):
    # deepseek-reasoner *is* a reasoning model: the switch cannot turn it off.
    kwargs = await _thinking_kwargs(
        monkeypatch, model="deepseek-reasoner", llm_provider="deepseek", thinking=False
    )
    assert "extra_body" not in kwargs


@pytest.mark.asyncio
async def test_deepseek_model_via_openai_compatible_proxy_is_recognised(monkeypatch):
    # Reached through a proxy the provider name says "openai", so the model
    # name has to carry the decision.
    kwargs = await _thinking_kwargs(
        monkeypatch, model="deepseek/deepseek-flash", llm_provider="openai", thinking=False
    )
    assert kwargs["extra_body"] == {"thinking": {"type": "disabled"}}


@pytest.mark.asyncio
async def test_llm_kwargs_extra_body_still_wins(monkeypatch):
    # The documented escape hatch keeps the last word, as for temperature.
    kwargs = await _thinking_kwargs(
        monkeypatch,
        model="deepseek-flash",
        llm_provider="deepseek",
        thinking=False,
        llm_kwargs={"extra_body": {"thinking": {"type": "enabled"}}},
    )
    assert kwargs["extra_body"] == {"thinking": {"type": "enabled"}}