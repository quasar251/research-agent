"""TavilySearch must skip malformed sources instead of raising KeyError."""

from __future__ import annotations

from unittest.mock import patch

from backend.retrievers.tavily.tavily_search import TavilySearch


def test_tavily_skips_sources_missing_url_or_non_dict():
    sources = [
        {"url": "https://a.example", "content": "ok"},
        {"content": "no url"},
        "not-a-dict",
        {"url": "https://b.example", "snippet": "from snippet"},
        {"url": None, "content": "null url"},
        {"url": "https://c.example", "content": None},
    ]

    searcher = TavilySearch.__new__(TavilySearch)
    searcher.query = "q"
    searcher.topic = "general"
    searcher.query_domains = None
    searcher.api_key = "fake"
    searcher.headers = {}
    searcher.base_url = "https://api.tavily.com/search"

    with patch.object(
        searcher,
        "_search",
        return_value={"results": sources},
    ):
        out = searcher.search(max_results=10)

    # ``published_date`` is always present (empty when the hit has none);
    # assert the fields this test is about rather than the whole dict shape.
    assert [(r["href"], r["body"]) for r in out] == [
        ("https://a.example", "ok"),
        ("https://b.example", "from snippet"),
        ("https://c.example", ""),
    ]
    assert all(r["published_date"] == "" for r in out)
