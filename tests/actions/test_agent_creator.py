"""``backend/actions/agent_creator.py`` -- recovering the agent spec from LLM text.

Three regressions, all in the same "the LLM did not answer with clean JSON"
area:

* ``extract_json_with_regex`` used a non-greedy ``{.*?}``, stopping at the
  FIRST closing brace. Any object with more than one key -- or with a ``}``
  inside a string value -- was truncated into an unparseable fragment.
* ``choose_agent`` only tried ``json.loads``, so fenced (`​```json`) and
  trailing-comma responses fell through to the default agent.
* ``handle_json_error`` assumed a dict with both keys; ``json_repair`` happily
  returns lists/scalars, and a dict may carry only one of the two fields.
"""

import asyncio
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.actions.agent_creator import choose_agent, extract_json_with_regex


# --------------------------------------------------------------------------- #
# extract_json_with_regex
# --------------------------------------------------------------------------- #

def test_multi_key_object_not_truncated():
    response = 'prefix {"server": "A", "agent_role_prompt": "B"} suffix'
    assert json.loads(extract_json_with_regex(response)) == {
        "server": "A",
        "agent_role_prompt": "B",
    }


def test_brace_inside_string_value_preserved():
    response = (
        'Here is the agent: '
        '{"server": "Finance", "agent_role_prompt": "analyze {markets} data"} done'
    )
    parsed = json.loads(extract_json_with_regex(response))
    assert parsed["server"] == "Finance"
    assert parsed["agent_role_prompt"] == "analyze {markets} data"


def test_none_input_returns_none():
    assert extract_json_with_regex(None) is None


def test_no_json_returns_none():
    assert extract_json_with_regex("no object here") is None


# --------------------------------------------------------------------------- #
# choose_agent (hot path)
# --------------------------------------------------------------------------- #

def _cfg():
    return SimpleNamespace(smart_llm_model="m", smart_llm_provider="p", llm_kwargs={})


def _family():
    return SimpleNamespace(auto_agent_instructions=lambda: "sys")


async def _choose(response):
    with patch(
        "backend.actions.agent_creator.create_chat_completion",
        new=AsyncMock(return_value=response),
    ):
        return await choose_agent(
            "q", _cfg(), cost_callback=None, prompt_family=_family()
        )


@pytest.mark.asyncio
async def test_choose_agent_accepts_fenced_json():
    fenced = """```json
{"server": "Research", "agent_role_prompt": "dig deep"}
```"""
    assert await _choose(fenced) == ("Research", "dig deep")


@pytest.mark.asyncio
async def test_choose_agent_accepts_trailing_comma_json():
    body = '{"server": "Ops", "agent_role_prompt": "run ops",}'
    assert await _choose(body) == ("Ops", "run ops")


# --------------------------------------------------------------------------- #
# handle_json_error
# --------------------------------------------------------------------------- #

def _load_agent_creator_without_heavy_imports():
    """Exec the module with its two package imports stripped.

    The recovery helpers are pure functions; loading the file keeps this test
    independent of the full backend import graph.
    """
    path = Path(__file__).resolve().parents[2] / "backend" / "actions" / "agent_creator.py"
    src = path.read_text(encoding="utf-8")
    src = src.replace("from ..prompts import PromptFamily\n", "")
    src = src.replace("from ..utils.llm import create_chat_completion\n", "")
    mod = ModuleType("agent_creator_under_test")
    ns = mod.__dict__
    ns["PromptFamily"] = type("PromptFamily", (), {})
    ns["create_chat_completion"] = None
    exec(compile(src, str(path), "exec"), ns)
    return mod


@pytest.fixture(scope="module")
def agent_creator():
    return _load_agent_creator_without_heavy_imports()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        None,
        "not json",
        "[]",
        "null",
        '"x"',
        "123",
        '{"server":"only-server"}',
        '{"agent_role_prompt":"only-role"}',
    ],
)
async def test_handle_json_error_falls_back_without_raise(agent_creator, response):
    server, role = await agent_creator.handle_json_error(response)
    assert server == "Default Agent"
    assert "research assistant" in role


@pytest.mark.asyncio
async def test_handle_json_error_accepts_valid_repaired_shape(agent_creator):
    server, role = await agent_creator.handle_json_error(
        '{"server":"Finance Agent","agent_role_prompt":"Analyze markets"}'
    )
    assert server == "Finance Agent"
    assert role == "Analyze markets"