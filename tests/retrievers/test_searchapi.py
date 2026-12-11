"""``SearchApiSearch`` request building and response normalization.

Request side:

* ``query_domains`` must become ``(site:a OR site:b)`` clauses. It used to be
  accepted and silently ignored.
* A non-200 response must be logged with its status and body; an expired key
  otherwise looked identical to "no results found".

Response side: ``search()`` used to index the JSON directly
(``search_results["organic_results"]`` and ``result["link"]``). A missing key
raised ``KeyError``, which the broad ``except`` swallowed, turning a partially
shaped response into an *empty* list and dropping every source. Partial rows now
yield entries with empty strings instead.
"""

import logging
import urllib.parse
from unittest.mock import MagicMock

import pytest

from backend.retrievers.searchapi.searchapi import SearchApiSearch


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setenv("SEARCHAPI_API_KEY", "test")


@pytest.fixture
def http(monkeypatch):
    response = MagicMock(status_code=200)
    response.text = ""
    response.json.return_value = {"organic_results": []}
    # A MagicMock (not a lambda) so tests can inspect the URL that was requested.
    get = MagicMock(return_value=response)
    monkeypatch.setattr("backend.retrievers.searchapi.searchapi.requests.get", get)
    return get


def _sent_query(get):
    url = get.call_args.args[0]
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["q"][0]


# --------------------------------------------------------------------------- #
# Request building
# --------------------------------------------------------------------------- #

def test_query_domains_become_site_clauses(http):
    SearchApiSearch("solar output", query_domains=["nrel.gov", "iea.org"]).search()
    assert _sent_query(http) == "(site:nrel.gov OR site:iea.org) solar output"


def test_query_is_unchanged_without_domains(http):
    SearchApiSearch("solar output").search()
    assert _sent_query(http) == "solar output"


def test_failed_request_is_logged_and_returns_empty(http, caplog):
    http.return_value.status_code = 401
    http.return_value.text = "invalid api key"
    with caplog.at_level(logging.WARNING):
        assert SearchApiSearch("solar output").search() == []
    assert "401" in caplog.text and "invalid api key" in caplog.text


# --------------------------------------------------------------------------- #
# Response normalization
# --------------------------------------------------------------------------- #

def test_missing_organic_results_returns_empty(http):
    # Previously a KeyError, swallowed into [] via the error path. Now an
    # intentional empty result.
    http.return_value.json.return_value = {"error": "quota exceeded"}
    assert SearchApiSearch("q").search(max_results=5) == []


def test_result_missing_fields_is_not_dropped(http):
    http.return_value.json.return_value = {"organic_results": [{"link": "https://example.com/a"}]}
    results = SearchApiSearch("q").search(max_results=5)
    assert results == [{"title": "", "href": "https://example.com/a", "body": ""}]


def test_result_missing_link_still_processed(http):
    http.return_value.json.return_value = {"organic_results": [{"title": "t", "snippet": "s"}]}
    results = SearchApiSearch("q").search(max_results=5)
    assert results == [{"title": "t", "href": "", "body": "s"}]


def test_youtube_results_are_filtered(http):
    http.return_value.json.return_value = {
        "organic_results": [
            {"link": "https://youtube.com/watch?v=1", "title": "v", "snippet": "s"},
            {"link": "https://example.com/a", "title": "a", "snippet": "b"},
        ]
    }
    assert SearchApiSearch("q").search(max_results=5) == [
        {"title": "a", "href": "https://example.com/a", "body": "b"}
    ]