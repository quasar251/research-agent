"""Cost estimation utilities for LLM API usage."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import tiktoken

# Per OpenAI Pricing Page: https://openai.com/api/pricing/
ENCODING_MODEL = "o200k_base"
INPUT_COST_PER_TOKEN = 0.000005
OUTPUT_COST_PER_TOKEN = 0.000015
IMAGE_INFERENCE_COST = 0.003825
EMBEDDING_COST = 0.02 / 1000000  # Assumes new ada-3-small

# OpenAI's automatic prompt caching bills the cached portion of input
# tokens at a discount off the standard input rate (currently 50% across
# the GPT-4o/4.1/5 families). Kept as a single constant since OpenAI has
# used a flat 50% cache discount across all its cached models to date;
# revisit if a future model introduces a different ratio.
# https://openai.com/api/pricing/
OPENAI_CACHED_INPUT_DISCOUNT = 0.5

logger = logging.getLogger(__name__)

# (patterns, input $/MTok, output $/MTok) - first match wins, so more
# specific patterns (e.g. "-mini") must come before their base model.
# Prices as of July 2026: https://openai.com/api/pricing/
OPENAI_MODEL_PRICING = (
    (("gpt-5.5-pro",), 30.0, 180.0),
    (("gpt-5.5",), 5.0, 30.0),
    (("gpt-5.4-pro",), 30.0, 180.0),
    (("gpt-5.4-mini",), 0.75, 4.5),
    (("gpt-5.4-nano",), 0.2, 1.25),
    (("gpt-5.4",), 2.5, 15.0),
    (("gpt-5-mini",), 0.25, 2.0),
    (("gpt-5-nano",), 0.05, 0.4),
    (("gpt-5",), 1.25, 10.0),
    (("gpt-4.1-mini",), 0.4, 1.6),
    (("gpt-4.1-nano",), 0.1, 0.4),
    (("gpt-4.1",), 2.0, 8.0),
    (("gpt-4o-mini",), 0.15, 0.6),
    (("gpt-4o",), 2.5, 10.0),
    (("o4-mini",), 1.1, 4.4),
    (("o3-mini",), 1.1, 4.4),
    (("o3",), 2.0, 8.0),
)

ANTHROPIC_MODEL_PRICING = (
    (("claude-opus-4-7",), 5.0, 25.0),
    (("claude-opus-4-6",), 5.0, 25.0),
    (("claude-opus-4-5", "claude-4-opus"), 5.0, 25.0),
    (("claude-opus-4-1",), 15.0, 75.0),
    (("claude-opus-4",), 15.0, 75.0),
    (("claude-sonnet-4-6",), 3.0, 15.0),
    (("claude-sonnet-4-5", "claude-4-sonnet"), 3.0, 15.0),
    (("claude-sonnet-4",), 3.0, 15.0),
    (("claude-haiku-4-5",), 1.0, 5.0),
    (("claude-3-5-haiku",), 0.8, 4.0),
)

ANTHROPIC_US_INFERENCE_GEO_MODELS = (
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
)

# DeepSeek 定价（美元 / 百万 token）。
# 官方价格页：https://api-docs.deepseek.com/quick_start/pricing
# 命中顺序：先匹配更具体的模式（flash / pro / reasoner），再回落到 chat。
#
# 注意：官方当前在售的是 deepseek-flash 与 deepseek-v4-pro，deepseek-chat /
# deepseek-reasoner 已从价格页下线。表中保留旧名只为给历史用量一个近似价，
# 不要用它们给现网调用计价。
#
# Flash 与 Pro 都是峰谷两档价，此处填「峰时」价（保守上界）：峰时为 UTC
# 周一至周五 01:00-04:00 与 06:00-10:00，其余时间（含周末）为谷时，单价减半。
# 用上界估算比用均值更安全——低估预算比高估更容易导致中途 402。
DEEPSEEK_MODEL_PRICING = (
    # (patterns, in $/MTok, out $/MTok, cached-in $/MTok)
    (("deepseek-flash", "deepseek-v4-flash"), 0.30, 1.20, 0.006),
    (("deepseek-v4-pro", "deepseek-pro"), 1.32, 3.96, 0.044),
    # 已下线，仅历史用量参考
    (("deepseek-reasoner",), 0.55, 2.19, 0.14),
    (("deepseek-chat",), 0.27, 1.10, 0.07),
)


def _get_deepseek_pricing(model: str | None) -> tuple[float, float, float] | None:
    """返回 DeepSeek 的 (输入, 输出, 缓存命中) 美元/百万 token 价格。"""
    normalized = (model or "").lower()
    for patterns, in_price, out_price, cached_price in DEEPSEEK_MODEL_PRICING:
        if any(p in normalized for p in patterns):
            return in_price, out_price, cached_price
    return None


def estimate_llm_cost(input_content: str, output_content: str) -> float:
    """Estimate the cost of an LLM API call based on input and output content.

    Cost estimation is based on OpenAI pricing and may vary for other models.

    Args:
        input_content: The input text sent to the LLM.
        output_content: The output text received from the LLM.

    Returns:
        The estimated cost in USD.
    """
    # Callbacks and stream paths may pass None before content is available.
    # tiktoken.encode(None) raises TypeError and abort sq col of the caller.
    if input_content is None:
        input_content = ""
    if output_content is None:
        output_content = ""
    if not isinstance(input_content, str):
        input_content = str(input_content)
    if not isinstance(output_content, str):
        output_content = str(output_content)
    encoding = tiktoken.get_encoding(ENCODING_MODEL)
    input_tokens = encoding.encode(input_content)
    output_tokens = encoding.encode(output_content)
    input_costs = len(input_tokens) * INPUT_COST_PER_TOKEN
    output_costs = len(output_tokens) * OUTPUT_COST_PER_TOKEN
    return input_costs + output_costs


def _mapping_to_dict(value: Mapping[str, Any] | Any | None) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    if hasattr(value, "model_dump"):
        return dict(value.model_dump())
    return {}


def _resolve_anthropic_model_name(
    model: str | None,
    response_metadata: Mapping[str, Any] | None = None,
) -> str:
    metadata = _mapping_to_dict(response_metadata)
    return str(
        metadata.get("model")
        or metadata.get("model_name")
        or model
        or ""
    ).lower()


def _coerce_token_count(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _extract_anthropic_usage(
    response_metadata: Mapping[str, Any] | None = None,
    usage_metadata: Mapping[str, Any] | Any | None = None,
) -> dict[str, int] | None:
    """Extract Anthropic usage including prompt-cache token fields.

    Anthropic Messages usage may include:
    - input_tokens / output_tokens
    - cache_creation_input_tokens (billed ~1.25x input)
    - cache_read_input_tokens (billed ~0.1x input)
    """
    metadata = _mapping_to_dict(response_metadata)
    usage = _mapping_to_dict(metadata.get("usage"))

    def _from_usage(usage_dict: dict[str, Any]) -> dict[str, int] | None:
        input_tokens = usage_dict.get("input_tokens")
        output_tokens = usage_dict.get("output_tokens")
        if input_tokens is None or output_tokens is None:
            return None
        return {
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "cache_creation_input_tokens": _coerce_token_count(
                usage_dict.get("cache_creation_input_tokens")
            ),
            "cache_read_input_tokens": _coerce_token_count(
                usage_dict.get("cache_read_input_tokens")
            ),
        }

    if usage:
        parsed = _from_usage(usage)
        if parsed is not None:
            return parsed

    usage = _mapping_to_dict(usage_metadata)
    return _from_usage(usage)


def _get_anthropic_pricing(model_name: str) -> tuple[float, float] | None:
    normalized_model_name = model_name.lower()
    for patterns, input_price_per_mtok, output_price_per_mtok in ANTHROPIC_MODEL_PRICING:
        if any(pattern in normalized_model_name for pattern in patterns):
            return input_price_per_mtok, output_price_per_mtok
    return None


def _get_anthropic_pricing_multiplier(
    model_name: str,
    request_options: Mapping[str, Any] | None = None,
) -> float:
    if not request_options:
        return 1.0

    inference_geo = str(request_options.get("inference_geo", "")).lower()
    if inference_geo != "us":
        return 1.0

    if any(pattern in model_name for pattern in ANTHROPIC_US_INFERENCE_GEO_MODELS):
        return 1.1

    return 1.0


def calculate_anthropic_cost(
    model: str | None,
    response_metadata: Mapping[str, Any] | None = None,
    usage_metadata: Mapping[str, Any] | Any | None = None,
    request_options: Mapping[str, Any] | None = None,
) -> float | None:
    usage = _extract_anthropic_usage(response_metadata=response_metadata, usage_metadata=usage_metadata)
    if not usage:
        return None

    model_name = _resolve_anthropic_model_name(model=model, response_metadata=response_metadata)
    pricing = _get_anthropic_pricing(model_name)
    if pricing is None:
        logger.warning(
            "Missing Anthropic pricing rule for model '%s'; falling back to token estimator.",
            model_name or model,
        )
        return None

    input_price_per_mtok, output_price_per_mtok = pricing
    multiplier = _get_anthropic_pricing_multiplier(model_name, request_options=request_options)
    # Anthropic prompt caching: cache writes ~1.25x input, cache reads ~0.1x input.
    # input_tokens is non-cache input only; cache fields are billed separately.
    cache_write_price_per_mtok = input_price_per_mtok * 1.25
    cache_read_price_per_mtok = input_price_per_mtok * 0.1
    input_cost = usage["input_tokens"] * input_price_per_mtok / 1_000_000
    cache_write_cost = (
        usage.get("cache_creation_input_tokens", 0) * cache_write_price_per_mtok / 1_000_000
    )
    cache_read_cost = (
        usage.get("cache_read_input_tokens", 0) * cache_read_price_per_mtok / 1_000_000
    )
    output_cost = usage["output_tokens"] * output_price_per_mtok / 1_000_000
    return (input_cost + cache_write_cost + cache_read_cost + output_cost) * multiplier


def _extract_usage_tokens(
    usage_metadata: Mapping[str, Any] | Any | None,
) -> tuple[int, int, int] | None:
    """Returns (input_tokens, output_tokens, cache_read_tokens).

    cache_read_tokens is the portion of input_tokens that hit the
    provider's prompt cache (LangChain's standardized
    ``input_token_details.cache_read``) and should be billed at
    OPENAI_CACHED_INPUT_DISCOUNT instead of the standard input rate.
    Defaults to 0 when the response doesn't report cache details, so
    non-cached calls are unaffected.
    """
    usage = _mapping_to_dict(usage_metadata)
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if input_tokens is None or output_tokens is None:
        return None

    input_token_details = _mapping_to_dict(usage.get("input_token_details"))
    cache_read_tokens = int(input_token_details.get("cache_read") or 0)

    return int(input_tokens), int(output_tokens), cache_read_tokens


def _get_openai_pricing(model: str | None) -> tuple[float, float] | None:
    normalized = (model or "").lower()
    for patterns, input_price_per_mtok, output_price_per_mtok in OPENAI_MODEL_PRICING:
        if any(pattern in normalized for pattern in patterns):
            return input_price_per_mtok, output_price_per_mtok
    return None


def _extract_deepseek_cache_tokens(
    response_metadata: Mapping[str, Any] | None = None,
    usage_metadata: Mapping[str, Any] | Any | None = None,
) -> int:
    """DeepSeek 报告的缓存命中 token 数（缓存命中价更低，需单独计价）。

    兼容两种来源：
    - response_metadata.usage.prompt_cache_hit_tokens（OpenAI 兼容端点原始字段）
    - usage_metadata.input_token_details.cache_read（LangChain 标准化字段）
    """
    metadata = _mapping_to_dict(response_metadata)
    usage = _mapping_to_dict(metadata.get("usage"))
    hit = usage.get("prompt_cache_hit_tokens")
    if hit is None:
        usage_map = _mapping_to_dict(usage_metadata)
        details = _mapping_to_dict(usage_map.get("input_token_details"))
        hit = details.get("cache_read")
    return _coerce_token_count(hit)


def calculate_llm_cost(
    llm_provider: str | None,
    model: str | None,
    input_content: str,
    output_content: str,
    response_metadata: Mapping[str, Any] | None = None,
    usage_metadata: Mapping[str, Any] | Any | None = None,
    request_options: Mapping[str, Any] | None = None,
) -> float:
    if llm_provider == "anthropic":
        anthropic_cost = calculate_anthropic_cost(
            model=model,
            response_metadata=response_metadata,
            usage_metadata=usage_metadata,
            request_options=request_options,
        )
        if anthropic_cost is not None:
            return anthropic_cost

    # Prefer the API-reported token usage over tiktoken estimates on
    # serialized message dicts; the latter overcounts input and misses
    # reasoning tokens entirely.
    usage_tokens = _extract_usage_tokens(usage_metadata)
    if usage_tokens is not None:
        input_tokens, output_tokens, cache_read_tokens = usage_tokens

        # DeepSeek：按官方价目表计价（缓存命中单独折扣）
        deepseek_pricing = _get_deepseek_pricing(model)
        if deepseek_pricing is not None:
            in_price, out_price, cached_price = deepseek_pricing
            cache_read_tokens = max(cache_read_tokens, _extract_deepseek_cache_tokens(
                response_metadata, usage_metadata
            ))
            cached_input_tokens = min(cache_read_tokens, input_tokens)
            non_cached_input_tokens = input_tokens - cached_input_tokens
            input_cost = non_cached_input_tokens * in_price
            cached_cost = cached_input_tokens * cached_price
            output_cost = output_tokens * out_price
            return (input_cost + cached_cost + output_cost) / 1_000_000

        pricing = _get_openai_pricing(model)
        if pricing is not None:
            input_price_per_mtok, output_price_per_mtok = pricing
            non_cached_input_tokens = input_tokens - cache_read_tokens
            non_cached_cost = non_cached_input_tokens * input_price_per_mtok
            cached_cost = (
                cache_read_tokens
                * input_price_per_mtok
                * OPENAI_CACHED_INPUT_DISCOUNT
            )
            output_cost = output_tokens * output_price_per_mtok
            return (non_cached_cost + cached_cost + output_cost) / 1_000_000

        # A DeepSeek model missing from the table must NOT fall through to the
        # OpenAI rate constants below: those are $5/$15 per MTok, ~30x the real
        # DeepSeek price. That is exactly how a 3-query run was reported as
        # $0.65 instead of ~$0.02 — the model name was `deepseek-flash` and the
        # table had no entry for it. An unpriced model is unknowable, so say so
        # (0.0 and a warning) rather than inventing a number 30x too high.
        if llm_provider == "deepseek" or "deepseek" in (model or "").lower():
            logger.warning(
                "no price table entry for DeepSeek model %r; reporting cost as 0.0. "
                "Add it to DEEPSEEK_MODEL_PRICING.", model,
            )
            return 0.0

        cached_cost = (
            cache_read_tokens * INPUT_COST_PER_TOKEN * OPENAI_CACHED_INPUT_DISCOUNT
        )
        non_cached_cost = (input_tokens - cache_read_tokens) * INPUT_COST_PER_TOKEN
        return (
            non_cached_cost
            + cached_cost
            + output_tokens * OUTPUT_COST_PER_TOKEN
        )

    return estimate_llm_cost(input_content, output_content)


def estimate_embedding_cost(model: str, docs: list) -> float:
    """Estimate the cost of embedding documents.

    Args:
        model: The embedding model name.
        docs: List of documents to embed.

    Returns:
        The estimated embedding cost in USD.
    """
    try:
        encoding = tiktoken.encoding_for_model(model)
    except KeyError:
        # tiktoken only knows OpenAI model names. Non-OpenAI embedding
        # providers (Ollama, Cohere, Nomic, HuggingFace, ...) raise KeyError
        # here, which would otherwise abort cost tracking mid-research. Fall
        # back to the default OpenAI encoding for a best-effort token estimate.
        encoding = tiktoken.get_encoding(ENCODING_MODEL)
    total_tokens = sum(len(encoding.encode(str(doc))) for doc in docs)
    return total_tokens * EMBEDDING_COST