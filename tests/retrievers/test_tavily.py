"""``TavilySearch.search`` result normalization.

Two guards, both regression-driven:

* **Non-dict API JSON** -- a proxy returning a list/scalar body used to hit
  ``results.get("results")`` and raise ``AttributeError``.
* **Malformed hits** -- a hit without ``url`` raised ``KeyError`` and the broad
  ``except`` in ``search()`` discarded every sibling source.

``published_date`` is part of the emitted shape (empty string when the API
supplies none) so downstream triage can rank by recency without a key check.
"""

from unittest.mock import patch

import pytest

from backend.retrievers.tavily.tavily_search import TavilySearch


@pytest.fixture
def searcher():
    s = TavilySearch.__new__(TavilySearch)
    s.query = "q"
    s.topic = "general"
    s.query_domains = None
    s.api_key = "fake"
    s.headers = {}
    s.base_url = "https://api.tavily.com/search"
    return s


def _search(searcher, payload):
    with patch.object(searcher, "_search", return_value=payload):
        return searcher.search(max_results=10)


def test_skips_sources_missing_url_or_non_dict(searcher):
    out = _search(
        searcher,
        {
            "results": [
                {"url": "https://a.example", "content": "ok"},
                {"content": "no url"},
                "not-a-dict",
                {"url": "https://b.example", "snippet": "from snippet"},
                {"url": None, "content": "null url"},
                {"url": "https://c.example", "content": None},
            ]
        },
    )
    assert out == [
        {"href": "https://a.example", "body": "ok", "published_date": ""},
        {"href": "https://b.example", "body": "from snippet", "published_date": ""},
        {"href": "https://c.example", "body": "", "published_date": ""},
    ]


def test_carries_published_date_when_present(searcher):
    out = _search(
        searcher,
        {"results": [{"url": "https://a.example", "content": "c", "published_date": "2024-05-01"}]},
    )
    assert out == [{"href": "https://a.example", "body": "c", "published_date": "2024-05-01"}]


@pytest.mark.parametrize(
    "payload",
    [
        [{"url": "https://x"}],            # body parsed to a list
        {"results": {"url": "https://x"}},  # results is not a list
        {"results": []},                    # no hits at all
        {},                                 # no results key
    ],
)
def test_non_normalizable_payloads_return_empty(searcher, payload):
    assert _search(searcher, payload) == []