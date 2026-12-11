"""``SerperSearch`` result normalization and failure tolerance.

Covers two historical regressions:

* **Partial payloads** -- a result missing ``link`` raised ``KeyError`` and the
  broad ``except`` in ``search()`` swallowed it, dropping every sibling result.
* **Non-list bodies** -- a 200 response parsing to a bare string/list hit
  ``.get("organic")`` on a non-dict and raised ``AttributeError``.

Also pins the "always a list" contract: callers do ``len(search_results)``, so
returning ``None`` on error crashes them.
"""

import json

import pytest

from backend.retrievers.serper.serper import SerperSearch

API_KEY_ENV = {"SERPER_API_KEY": "test-key"}


@pytest.fixture(autouse=True)
def serper_key(monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", "test-key")


def _search(monkeypatch, response, **env):
    monkeypatch.setattr(
        "backend.retrievers.serper.serper.requests.request", lambda *a, **k: response
    )
    return SerperSearch("q").search()


class _TextResp:
    def __init__(self, text):
        self.text = text


def test_skips_items_missing_link(monkeypatch):
    payload = {
        "organic": [
            {"title": "t", "snippet": "s"},
            {"title": "ok", "link": "https://e.example", "snippet": "body"},
        ]
    }
    out = _search(monkeypatch, _TextResp(json.dumps(payload)))
    assert out == [{"title": "ok", "href": "https://e.example", "body": "body"}]


def test_parses_organic_dicts_and_skips_junk(monkeypatch):
    payload = {
        "organic": [
            {"title": "T", "link": "https://ex.com", "snippet": "S"},
            "skip-me",
            {"link": ""},
        ]
    }
    out = _search(monkeypatch, _TextResp(json.dumps(payload)))
    assert out == [{"title": "T", "href": "https://ex.com", "body": "S"}]


@pytest.mark.parametrize("body", ["null", '{"organic":"nope"}', '[{"link":"https://x"}]', '"surprise"', "<<not json>>"])
def test_non_organic_shapes_return_empty_list(monkeypatch, body):
    out = _search(monkeypatch, _TextResp(body))
    assert out == []
    assert len(out) == 0  # would TypeError if None


def test_empty_response_returns_empty_list(monkeypatch):
    # A transport layer that yields None must not blow up the caller.
    assert _search(monkeypatch, None) == []