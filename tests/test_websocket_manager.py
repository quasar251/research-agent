"""The serving entry point and its CONFIG_PATH handling still work.

This file used to exercise ``backend.server.websocket_manager`` (a
``WebSocketManager`` class plus ``backend.server.app``). That package no longer
exists: the server layer was replaced by ``backend/api/`` (FastAPI app factory
in ``backend/api/app.py``, SSE worker in ``backend/api/sse.py``) with
``backend/serve.py`` as the uvicorn entry point. Nothing replaced the
``WebSocketManager`` class itself, so the old import-based assertions were
testing a module that had been deleted -- they failed with
``ModuleNotFoundError: No module named 'backend.server'``.

What survives, and is verified here instead:

* the app factory builds a FastAPI application (what ``backend.server.app``
  exposed as ``app``);
* ``Config.load_config`` honours ``CONFIG_PATH`` from the environment, which is
  how every serving path picks up a custom config;
* the optional ``python -m backend.serve`` entry point resolves its app.
"""

import os
from unittest.mock import patch

import pytest


def test_app_factory_builds_a_fastapi_app():
    from backend.api.app import create_app

    app = create_app()
    assert app is not None
    assert app.title


def test_serve_module_exposes_an_app():
    """``python backend/serve.py`` and the module both need ``app``."""
    from backend import serve

    assert serve.app is not None


def test_config_load_honours_config_path_env(tmp_path):
    """``CONFIG_PATH`` supplies the config file when no path is passed."""
    from backend.config.config import Config

    custom = tmp_path / "custom.json"
    custom.write_text('{"SMART_LLM_MODEL": "from-config-path"}', encoding="utf-8")

    with patch.dict(os.environ, {"CONFIG_PATH": str(custom)}, clear=False):
        loaded = Config.load_config(None)

    assert loaded["SMART_LLM_MODEL"] == "from-config-path"


def test_explicit_config_path_wins_over_the_env(tmp_path, monkeypatch):
    from backend.config.config import Config

    from_env = tmp_path / "env.json"
    from_env.write_text('{"SMART_LLM_MODEL": "env"}', encoding="utf-8")
    explicit = tmp_path / "explicit.json"
    explicit.write_text('{"SMART_LLM_MODEL": "explicit"}', encoding="utf-8")

    monkeypatch.setenv("CONFIG_PATH", str(from_env))
    loaded = Config.load_config(str(explicit))

    assert loaded["SMART_LLM_MODEL"] == "explicit"


def test_missing_config_path_falls_back_to_defaults(tmp_path, monkeypatch):
    from backend.config.config import DEFAULT_CONFIG, Config

    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "does-not-exist.json"))
    assert Config.load_config(None) == DEFAULT_CONFIG