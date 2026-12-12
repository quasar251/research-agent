"""LLM utilities for Researcher.

This module provides utility functions for interacting with various
LLM providers through a unified interface.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from langchain_core.output_parsers import PydanticOutputParser
from langchain_core.prompts import PromptTemplate

from backend.llm_provider.generic.base import (
    NO_SUPPORT_TEMPERATURE_MODELS,
    SUPPORT_REASONING_EFFORT_MODELS,
    ReasoningEfforts,
)

from ..prompts import PromptFamily
from .costs import calculate_llm_cost
from .validators import Subtopics


def supports_thinking_toggle(llm_provider: str | None, model: str | None) -> bool:
    """Whether this model accepts DeepSeek's ``thinking`` request field.

    ``thinking`` is DeepSeek-specific: sending it to another provider is either
    rejected or silently ignored, so the switch is only injected for DeepSeek.
    The one exception is ``deepseek-reasoner`` — thinking is that model's whole
    point (it cannot be turned off), so a request carrying the field would at
    best be meaningless and at worst be rejected.

    Matched on provider name *or* model name, because a DeepSeek model can also
    be reached through an OpenAI-compatible proxy (``openai``/``openrouter``
    with a ``deepseek/...`` model id).
    """
    name = (model or "").lower()
    if "reasoner" in name:
        return False
    return llm_provider == "deepseek" or "deepseek" in name


def get_llm(llm_provider: str, **kwargs):
    """Get an LLM provider instance.

    Args:
        llm_provider: The name of the LLM provider (e.g., 'openai', 'anthropic').
        **kwargs: Additional keyword arguments passed to the provider.

    Returns:
        A GenericLLMProvider instance configured for the specified provider.
    """
    from backend.llm_provider import GenericLLMProvider
    return GenericLLMProvider.from_provider(llm_provider, **kwargs)


async def create_chat_completion(
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = 0.4,
        max_tokens: int | None = 4000,
        llm_provider: str | None = None,
        stream: bool = False,
        websocket: Any | None = None,
        llm_kwargs: dict[str, Any] | None = None,
        cost_callback: callable = None,
        reasoning_effort: str | None = ReasoningEfforts.Medium.value,
        thinking: bool | None = None,
        **kwargs
) -> str:
    """Create a chat completion using the OpenAI API
    Args:
        messages (list[dict[str, str]]): The messages to send to the chat completion.
        model (str, optional): The model to use. Defaults to None.
        temperature (float, optional): The temperature to use. Defaults to 0.4.
        max_tokens (int, optional): The max tokens to use. Defaults to 4000.
        llm_provider (str, optional): The LLM Provider to use.
        stream (bool): Whether to stream the response. Defaults to False.
        websocket (WebSocket): The websocket used in the current request,
        llm_kwargs (dict[str, Any], optional): Additional LLM keyword arguments. Defaults to None.
        cost_callback: Callback function for updating cost.
        reasoning_effort (str, optional): Reasoning effort for OpenAI's reasoning models. Defaults to 'low'.
        thinking (bool, optional): DeepSeek only. ``False`` disables the model's
            chain-of-thought for this call, ``True`` requests it, ``None`` leaves
            the provider default (thinking on for ``deepseek-flash``). Ignored for
            every non-DeepSeek model and for ``deepseek-reasoner``; see
            :func:`supports_thinking_toggle`.
        **kwargs: Additional keyword arguments.
    Returns:
        str: The response from the chat completion.
    """
    # validate input
    if model is None:
        raise ValueError("Model cannot be None")
    # Sanity guard against absurd values (e.g., env var typos). The actual
    # per-model output limits are enforced by the upstream provider.
    if max_tokens is not None and max_tokens > 200_000:
        raise ValueError(
            f"max_tokens={max_tokens} exceeds the largest output limit of "
            "any currently available model (128k as of late 2025). "
            "Check your FAST_TOKEN_LIMIT / SMART_TOKEN_LIMIT / "
            "STRATEGIC_TOKEN_LIMIT env vars for typos."
        )

    # Get the provider from supported providers
    provider_kwargs = {'model': model}

    if model in SUPPORT_REASONING_EFFORT_MODELS:
        provider_kwargs['reasoning_effort'] = reasoning_effort

    if model not in NO_SUPPORT_TEMPERATURE_MODELS:
        provider_kwargs['temperature'] = temperature
    else:
        # These models enforce their default temperature, but output limits
        # still apply (langchain-openai maps max_tokens to the API's
        # max_completion_tokens). Note that for reasoning models the limit
        # covers reasoning tokens too, so budgets need extra headroom.
        provider_kwargs['temperature'] = None
    provider_kwargs['max_tokens'] = max_tokens

    # DeepSeek thinking switch. ``deepseek-flash`` thinks by default, and those
    # reasoning tokens are billed and add latency, so mechanical calls (JSON
    # extraction, source filtering, "is this enough") opt out while writing and
    # planning keep it. ``None`` = do not touch the request at all, preserving
    # the previous behaviour for every caller that does not ask.
    if thinking is not None and supports_thinking_toggle(llm_provider, model):
        provider_kwargs['extra_body'] = {
            "thinking": {"type": "enabled" if thinking else "disabled"}
        }

    # Caller/env overrides win over the computed defaults above. Applied last on purpose: before this the
    # unconditional ``provider_kwargs['temperature'] = ...`` clobbered a temperature passed through
    # ``llm_kwargs`` or ``LLM_KWARGS`` — the documented escape hatch — so providers that accept exactly one
    # temperature (Moonshot kimi-k3 answers 400 "only 1 is allowed for this model" to 0.35) could not be used.
    if llm_kwargs:
        provider_kwargs.update(llm_kwargs)
    elif os.environ.get("LLM_KWARGS"):
        import json
        try:
            provider_kwargs.update(json.loads(os.environ["LLM_KWARGS"]))
        except json.JSONDecodeError:
            pass

    if llm_provider == "openai":
        base_url = os.environ.get("OPENAI_BASE_URL", None)
        if base_url:
            provider_kwargs['openai_api_base'] = base_url

    provider = get_llm(llm_provider, **provider_kwargs)
    response = ""
    # 重试 + 熔断（docs/fallback.md §3.1 / §4）：
    # - 鉴权类 FATAL 立即失败，不再白等退避；
    # - 瞬时类退避重试，连续失败触发熔断（熔断期内直接判失败，由上层走降级链）；
    # - 流式 + websocket 场景不重试（连接已建立，重试无意义）。
    from .resilience import _DEFAULT_BREAKER, with_retry

    breaker_key = (llm_provider, model)
    max_attempts = 1 if (stream and websocket is not None) else 10

    async def _call() -> str:
        result = await provider.get_chat_response(messages, stream, websocket, **kwargs)
        if not result:
            # 空响应视为瞬时失败，交由重试处理（对齐原「空响应也重试」的行为）
            raise RuntimeError("Empty response from LLM provider")
        return result

    try:
        response = await with_retry(
            _call,
            breaker=_DEFAULT_BREAKER,
            key=breaker_key,
            max_retries=max_attempts - 1,
            idempotent=True,
        )
    except Exception:
        logging.getLogger(__name__).error(f"Failed to get response from {llm_provider} API")
        raise RuntimeError(f"Failed to get response from {llm_provider} API")

    if cost_callback:
        llm_costs = calculate_llm_cost(
            llm_provider=llm_provider,
            model=model,
            input_content=str(messages),
            output_content=response,
            response_metadata=provider.last_response_metadata,
            usage_metadata=provider.last_usage_metadata,
            request_options=provider_kwargs,
        )
        cost_callback(llm_costs)

    return response


async def construct_subtopics(
    task: str,
    data: str,
    config,
    subtopics: list = [],
    prompt_family: type[PromptFamily] | PromptFamily = PromptFamily,
    **kwargs
) -> list:
    """
    Construct subtopics based on the given task and data.

    Args:
        task (str): The main task or topic.
        data (str): Additional data for context.
        config: Configuration settings.
        subtopics (list, optional): Existing subtopics. Defaults to [].
        prompt_family (PromptFamily): Family of prompts
        **kwargs: Additional keyword arguments.

    Returns:
        list: A list of constructed subtopics.
    """
    try:
        parser = PydanticOutputParser(pydantic_object=Subtopics)

        prompt = PromptTemplate(
            template=prompt_family.generate_subtopics_prompt(),
            input_variables=["task", "data", "subtopics", "max_subtopics"],
            partial_variables={
                "format_instructions": parser.get_format_instructions()},
        )

        provider_kwargs = {'model': config.smart_llm_model}

        if config.llm_kwargs:
            provider_kwargs.update(config.llm_kwargs)

        if config.smart_llm_model in SUPPORT_REASONING_EFFORT_MODELS:
            provider_kwargs['reasoning_effort'] = ReasoningEfforts.High.value
        else:
            provider_kwargs['temperature'] = config.temperature
        provider_kwargs['max_tokens'] = config.smart_token_limit

        provider = get_llm(config.smart_llm_provider, **provider_kwargs)

        model = provider.llm

        chain = prompt | model | parser

        output = await chain.ainvoke({
            "task": task,
            "data": data,
            "subtopics": subtopics,
            "max_subtopics": config.max_subtopics
        }, **kwargs)

        return output

    except Exception as e:
        logging.getLogger(__name__).error(
            "Exception in parsing subtopics: %s", e, exc_info=True
        )
        return subtopics