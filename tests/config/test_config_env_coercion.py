"""``Config.convert_env_value`` -- type coercion for env-var overrides.

Two hazards this pins down:

* **Optional[T] ordering** (#1899) -- the ``Union`` branch used to try ``str``
  first. ``str("none")`` never raises, so the ``none/null/""`` -> ``None`` branch
  was permanently shadowed for ``Optional[str]`` fields such as ``AGENT_ROLE``.
* **Near-JSON lists/dicts** -- LLM and shell input frequently arrives with a
  trailing comma or single quotes. ``json.loads`` rejects that, so list/dict
  targets go through ``json_repair``; a still-wrong shape must raise, not be
  silently coerced.

Also covers the plain scalar paths so a regression in the recursion shows up.
"""

from typing import List, Optional, Union

import pytest

from backend.config.config import Config


# --------------------------------------------------------------------------- #
# Optional / Union
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("raw", ["none", "null", "", "NONE", "Null"])
def test_optional_str_coerces_none_sentinels(raw):
    assert Config.convert_env_value("AGENT_ROLE", raw, Union[str, None]) is None
    assert Config.convert_env_value("AGENT_ROLE", raw, Optional[str]) is None


def test_optional_str_preserves_real_values():
    assert Config.convert_env_value("AGENT_ROLE", "researcher", Optional[str]) == "researcher"
    # "0" is a real value, not a sentinel.
    assert Config.convert_env_value("AGENT_ROLE", "0", Union[str, None]) == "0"


def test_optional_int_still_coerces_and_parses():
    assert Config.convert_env_value("SEED", "none", Optional[int]) is None
    assert Config.convert_env_value("SEED", "42", Optional[int]) == 42


# --------------------------------------------------------------------------- #
# list / dict
# --------------------------------------------------------------------------- #

def test_list_env_trailing_comma():
    assert Config.convert_env_value("DOMAINS", '["a.com", "b.com",]', list) == [
        "a.com",
        "b.com",
    ]


def test_dict_env_trailing_comma():
    assert Config.convert_env_value("META", '{"k": "v",}', dict) == {"k": "v"}


def test_list_env_rejects_non_list():
    with pytest.raises(ValueError):
        Config.convert_env_value("DOMAINS", '{"not":"a-list"}', list)


def test_dict_env_rejects_non_dict():
    with pytest.raises(ValueError):
        Config.convert_env_value("META", '["not-a-dict"]', dict)


def test_list_env_with_typing_list():
    assert Config.convert_env_value("DOMAINS", '["a",]', List[str]) == ["a"]