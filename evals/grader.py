"""Shared environment + grader-model setup for the eval suites.

Two problems this module solves, both of which used to make the eval runners
fail before doing any research:

1.  Every runner called ``load_dotenv()`` on its own. The researcher's config
    layer (``backend/config/settings.py``) deliberately removes the deprecated
    ``EMBEDDING_PROVIDER`` variable so the researcher reads ``EMBEDDING``
    instead; a second ``load_dotenv()`` put it back and ``Config`` then raised
    ``Embedding provider not found.`` Use ``load_eval_env()`` instead.

2.  Every runner hard-coded ``gpt-4-turbo`` as the grader, with no base URL.
    That requires a real OpenAI key, which this project does not have. The
    grader now defaults to the DeepSeek configuration already present in
    ``.env`` (``API_KEY`` + ``MODEL_ID``), so no extra key is needed.

Resolution order (first non-empty wins):

    model     EVAL_GRADER_MODEL -> LLM_COMPLEX_MODEL -> MODEL_ID -> deepseek-chat
    api_key   EVAL_GRADER_API_KEY -> DEEPSEEK_API_KEY -> API_KEY
    base_url  EVAL_GRADER_BASE_URL -> BASE_URL (anthropic suffix stripped)
              -> https://api.deepseek.com

``BASE_URL`` in ``.env`` points at DeepSeek's *anthropic* endpoint, which the
OpenAI-compatible clients cannot use, so the ``/anthropic`` suffix is removed.
"""

import os

from dotenv import load_dotenv

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_GRADER_MODEL = "deepseek-chat"
DEFAULT_JUDGE_PROVIDER = "deepseek"


def load_eval_env() -> None:
    """Load ``.env``, then drop deprecated vars that break the researcher config."""
    load_dotenv()
    os.environ.pop("EMBEDDING_PROVIDER", None)
    # The researcher's deepseek provider reads DEEPSEEK_API_KEY; .env stores it
    # as API_KEY. Bridge once so both the eval and the researcher agree.
    if os.getenv("API_KEY") and not os.getenv("DEEPSEEK_API_KEY"):
        os.environ["DEEPSEEK_API_KEY"] = os.getenv("API_KEY", "")


# Research-depth knobs the eval may tighten. These change how much work the
# researcher does per question. Both were measured before being made defaults:
#
# MAX_SEARCH_RESULTS_PER_QUERY stays at the product value. Lowering it to 3 or 2
#   left the similiarity filter (threshold 0.42) with too few candidates, so the
#   context came back empty and the writer abstained ("could not gather any
#   source material") — a 370-char non-report. Verified on the same query: at 4
#   results ctx_len=1860, at 3 results ctx_len=2. That would silently corrupt
#   every metric, so it is exposed as an opt-in flag only, never a default.
# MAX_SUBTOPICS=1 does not remove sources; it plans one branch instead of two.
#   Kept out of the default too, since research time is dominated by network
#   variance rather than branch count.
SPEED_DEFAULTS: dict[str, str] = {}


def configure_eval_speed(
    search_results: int | None = None, subtopics: int | None = None
) -> dict[str, str]:
    """Overwrite the research-depth environment for THIS process only.

    ``Config`` re-reads ``os.getenv`` on every instantiation (backend/config/
    config.py) and ``Researcher`` builds a fresh ``Config`` each time, so setting
    these here affects only the eval run — not ``.env``, not the API server.

    Args:
        search_results: URLs fetched per search query (product default 4).
            Values below 4 risk an empty context — see the note above.
        subtopics: research branches planned per query (product default 2).
        ``None`` keeps the current value; ``0`` and below are ignored.

    Returns:
        The ``{env var: value}`` pairs that were applied, for logging.
    """
    wanted = {
        "MAX_SEARCH_RESULTS_PER_QUERY": search_results,
        "MAX_SUBTOPICS": subtopics,
    }
    applied: dict[str, str] = {}
    for var, value in wanted.items():
        if value is None or value <= 0:
            continue
        os.environ[var] = str(value)
        applied[var] = str(value)
    return applied


def effective_speed() -> dict[str, object]:
    """The research-depth values a ``Config`` would actually see right now."""
    from backend.config import Config

    cfg = Config()
    return {
        "max_search_results_per_query": getattr(cfg, "max_search_results_per_query", None),
        "max_subtopics": getattr(cfg, "max_subtopics", None),
    }


def _openai_compatible_base_url() -> str | None:
    """Return an OpenAI-compatible base URL derived from the .env config."""
    explicit = os.getenv("EVAL_GRADER_BASE_URL")
    if explicit:
        return explicit.rstrip("/")

    base = os.getenv("BASE_URL", "").rstrip("/")
    if base:
        # .env points BASE_URL at DeepSeek's anthropic endpoint, which the
        # OpenAI-compatible clients cannot use; strip the suffix.
        return base[: -len("/anthropic")] if base.endswith("/anthropic") else base

    return DEEPSEEK_BASE_URL


def grader_config() -> tuple[str, str | None, str | None]:
    """Resolve ``(model, base_url, api_key)`` for the grading model."""
    model = (
        os.getenv("EVAL_GRADER_MODEL")
        or os.getenv("MODEL_ID")
        or os.getenv("LLM_COMPLEX_MODEL")
        or DEFAULT_GRADER_MODEL
    )
    api_key = (
        os.getenv("EVAL_GRADER_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
        or os.getenv("API_KEY")
        or None
    )
    return model, _openai_compatible_base_url(), api_key


def judge_config() -> tuple[str, str | None, str | None]:
    """Resolve ``(model, base_url, api_key)`` for the ``judges``/``instructor`` model.

    ``judges`` takes an ``instructor`` provider string. A bare DeepSeek model
    name becomes ``deepseek/<model>`` so instructor picks the DeepSeek provider.
    """
    model = os.getenv("EVAL_JUDGE_MODEL") or grader_config()[0]
    if "/" not in model:
        model = f"{DEFAULT_JUDGE_PROVIDER}/{model}"
    _, base_url, api_key = grader_config()
    return model, base_url, api_key


def describe_grader() -> str:
    """One-line description of the grader, printed at the start of a run."""
    model, base_url, _ = grader_config()
    return f"{model} via {base_url or 'default endpoint'}"


def _is_deepseek(model: str | None) -> bool:
    """Whether the grader is a DeepSeek model (the only one we disable thinking for).

    ``thinking`` is a DeepSeek-specific request field; sending it to another
    provider would be rejected or silently ignored. Matching on the name rather
    than the base URL because ``EVAL_GRADER_BASE_URL`` may point at a proxy.
    """
    return "deepseek" in (model or "").lower()


class CostTrackingGrader:
    """Wraps the grader model and accumulates what it actually costs.

    ``evaluate_all`` recorded only ``researcher.get_costs()``, so every grading
    call was invisible: on a 20-query industry run the graded report repeated
    ~1.97M characters through the grader, roughly a third of the total spend,
    and none of it appeared in the printed ``cost=``. A run that looked like
    $0.24 actually consumed about $0.65. This wrapper makes the number honest
    by pricing each call through ``backend.utils.costs.calculate_llm_cost``,
    which knows the DeepSeek table and prefers API-reported token usage over a
    tiktoken estimate.

    Usage is delegated to the wrapped model, so anything expecting a
    ``ChatOpenAI`` (``ainvoke``, ``bind_tools``, ...) keeps working.
    """

    def __init__(self, model, model_name: str | None = None):
        self._model = model
        self.model_name = model_name or getattr(model, "model_name", None)
        self.cost = 0.0
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def __getattr__(self, item):
        return getattr(self._model, item)

    def _record(self, response) -> None:
        from backend.utils.costs import calculate_llm_cost

        prompt = getattr(response, "content", "") or ""
        try:
            usage = getattr(response, "usage_metadata", None)
            cost = calculate_llm_cost(
                llm_provider="deepseek",
                model=self.model_name,
                input_content="",
                output_content=prompt,
                response_metadata=getattr(response, "response_metadata", None),
                usage_metadata=usage,
            )
        except Exception:
            return
        # Token counters are best-effort diagnostics; the cost is what matters.
        usage_map = usage if isinstance(usage, dict) else {}
        self.input_tokens += int(usage_map.get("input_tokens") or 0)
        self.output_tokens += int(usage_map.get("output_tokens") or 0)
        self.calls += 1
        self.cost += float(cost or 0.0)

    async def ainvoke(self, *args, **kwargs):
        response = await self._model.ainvoke(*args, **kwargs)
        self._record(response)
        return response

    def invoke(self, *args, **kwargs):
        response = self._model.invoke(*args, **kwargs)
        self._record(response)
        return response

    def reset(self) -> None:
        self.cost = 0.0
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0


def make_grader_model(track_cost: bool = True):
    """Build the ``ChatOpenAI`` grader used by the quality/SimpleQA metrics.

    Returns a ``CostTrackingGrader`` by default so the eval can report grader
    spend alongside research spend; pass ``track_cost=False`` for a plain model
    (e.g. inside unit tests, which assert on the mock's call shape).
    """
    from langchain_openai import ChatOpenAI

    model, base_url, api_key = grader_config()
    if not api_key:
        raise ValueError(
            "No grader credentials. Set API_KEY (or DEEPSEEK_API_KEY) in .env."
        )
    kwargs = {"api_key": api_key}
    if base_url:
        kwargs["base_url"] = base_url
    # Grading is classification, not reasoning: "is this subtopic covered" and
    # "does this number appear in the evidence" do not benefit from a chain of
    # thought. DeepSeek-flash thinks by default and bills thinking tokens at the
    # output rate, which is 4x the input rate. Measured on one verify call:
    # out=489 tokens (406 of them reasoning, $0.00116, 2.6s) with thinking on,
    # versus out=73 and $0.00065 in 0.7s with it off — ~85% fewer output tokens
    # and 4x faster. Across a full run that dominated the bill.
    if _is_deepseek(model):
        kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
    client = ChatOpenAI(temperature=0, model=model, **kwargs)
    return CostTrackingGrader(client, model) if track_cost else client