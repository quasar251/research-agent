"""``GoogleSearch`` request building and result normalization.

Covers three regressions:

* **URL encoding** -- the request URL used to be an f-string with the raw query,
  so ``AT&T`` injected a parameter and ``#`` truncated the URL.
* **Malformed CSE payloads** -- ``items`` may be absent or hold non-dict rows,
  and a row may lack ``link``/``title``/``snippet``.
* **YouTube filtering** -- the host check must be case-insensitive, otherwise
  ``YouTube.com`` slipped through into the source list.
"""

import json
import os
from urllib.parse import parse_qs, urlparse
from unittest import mock
from unittest.mock import MagicMock

import pytest

from backend.retrievers.google.google import GoogleSearch


def _searcher(**overrides):
    g = GoogleSearch.__new__(GoogleSearch)
    g.query = "q"
    g.headers = {}
    g.query_domains = None
    g.api_key = "k"
    g.cx_key = "cx"
    for key, value in overrides.items():
        setattr(g, key, value)
    return g


def _respond(payload, status_code=200):
    return MagicMock(status_code=status_code, text=json.dumps(payload))


# --------------------------------------------------------------------------- #
# Request URL building
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "query, expected",
    [
        ("AT&T market share", "AT&T market share"),
        ("python #1 framework", "python #1 framework"),
        ("hello world", "hello world"),
    ],
)
def test_query_is_percent_encoded(monkeypatch, query, expected):
    g = _searcher(query=query)
    captured = {}

    def fake_get(url, *args, **kwargs):
        captured["url"] = url
        return _respond({"items": []})

    monkeypatch.setattr("backend.retrievers.google.google.requests.get", fake_get)
    g.search()

    url = captured["url"]
    assert " " not in url
    parsed = urlparse(url)
    assert parsed.fragment == ""
    assert parse_qs(parsed.query)["q"] == [expected]
    # A raw "&"/"#" used to drop or corrupt the pagination parameter.
    assert parse_qs(parsed.query)["start"] == ["1"]


# --------------------------------------------------------------------------- #
# Result normalization
# --------------------------------------------------------------------------- #

def test_skips_non_dict_and_missing_link(monkeypatch):
    g = _searcher()
    payload = {
        "items": [
            {"title": "A", "link": "https://a.example", "snippet": "sa"},
            "not-a-dict",
            {"title": "No link"},
            {"title": "YT", "link": "https://youtube.com/watch?v=1", "snippet": "y"},
            {"link": "https://b.example"},
        ]
    }
    monkeypatch.setattr(
        "backend.retrievers.google.google.requests.get", lambda *a, **k: _respond({})
    )
    monkeypatch.setattr(
        "backend.retrievers.google.google.json.loads", lambda *a, **k: payload
    )

    assert g.search(max_results=10) == [
        {"title": "A", "href": "https://a.example", "body": "sa"},
        {"title": "", "href": "https://b.example", "body": ""},
    ]


def test_returns_empty_list_on_non_dict_json(monkeypatch):
    g = _searcher()
    monkeypatch.setattr(
        "backend.retrievers.google.google.requests.get", lambda *a, **k: _respond([])
    )
    monkeypatch.setattr("backend.retrievers.google.google.json.loads", lambda *a, **k: [])

    assert g.search() == []


@pytest.mark.parametrize("youtube_host", ["youtube.com", "YouTube.com", "YOUTUBE.COM"])
def test_youtube_host_filter_is_case_insensitive(monkeypatch, youtube_host):
    payload = {
        "items": [
            {"title": "Video", "link": f"https://{youtube_host}/watch?v=test", "snippet": "video result"},
            {"title": "Article", "link": "https://example.com/article", "snippet": "article result"},
        ]
    }
    search = GoogleSearch(
        "test query",
        headers={"google_api_key": "test-key", "google_cx_key": "test-cx"},
    )
    monkeypatch.setattr(
        "backend.retrievers.google.google.requests.get", lambda *a, **k: _respond(payload)
    )

    assert search.search(max_results=1) == [
        {"title": "Article", "href": "https://example.com/article", "body": "article result"}
    ]