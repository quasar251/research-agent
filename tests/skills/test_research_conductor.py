"""``ResearchConductor`` behaviour, one section per entry point.

The conductor is the seam between "we have a query" and "we have context", and
each of its three entry points has had a distinct real-run bug:

* ``_search_relevant_source_urls`` -- which search hits must still be scraped
  and which already carry full content (#2100: prefetched URLs have to land in
  ``visited_urls`` exactly like scraped ones);
* ``_get_context_by_web_search`` -- planning sources must survive follow-up
  searches that return nothing, and a sub-query identical to the planning query
  must reuse the planning context instead of finding every URL already visited;
* ``conduct_research`` -- complementary web context is appended to source
  context without corrupting either.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.skills.researcher import ResearchConductor


# --------------------------------------------------------------------------- #
# Shared researcher stub
# --------------------------------------------------------------------------- #

def _make_researcher(retrievers, **overrides):
    """A ``SimpleNamespace`` shaped like ``Researcher`` for conductor calls.

    Only the attributes the conductor actually reads are populated; anything a
    specific test cares about is passed via ``overrides``.
    """
    researcher = SimpleNamespace(
        retrievers=list(retrievers),
        cfg=SimpleNamespace(max_search_results_per_query=5),
        verbose=False,
        websocket=None,
        visited_urls=set(),
        scraped_cache={},
        research_sources=[],
        role="Researcher",
        parent_query="",
        report_type="research_report",
        subtopics=[],
        kwargs={},
        vector_store=None,
        add_costs=lambda *a, **k: None,
        add_research_sources=lambda sources: researcher.research_sources.extend(sources),
        scraper_manager=SimpleNamespace(
            browse_urls=AsyncMock(return_value=[])
        ),
        context_manager=SimpleNamespace(
            get_similar_content_by_query=AsyncMock(return_value="")
        ),
        _log_event=AsyncMock(),
    )
    for key, value in overrides.items():
        setattr(researcher, key, value)
    return researcher


# --------------------------------------------------------------------------- #
# _search_relevant_source_urls
# --------------------------------------------------------------------------- #

class FakeSnippetRetriever:
    """Snippet-only hits: these must go through the scraper."""

    def __init__(self, query, query_domains=None):
        self.query = query
        self.query_domains = query_domains or []

    def search(self, max_results=10):
        return [
            {"href": "https://example.com/one", "body": "A" * 180},
            {"href": "https://example.com/two", "body": "B" * 220},
        ]


class FakeFullContentRetriever:
    """``raw_content`` hits: kept as prefetched, never re-fetched."""

    def __init__(self, query, query_domains=None):
        self.query = query
        self.query_domains = query_domains or []

    def search(self, max_results=10):
        return [
            {
                "href": "https://example.com/full",
                "body": "short summary",
                "raw_content": "C" * 500,
            }
        ]


class FakeDeclaredPrefetchRetriever:
    """Retriever that fetches content itself (``requires_scraping = False``)."""

    requires_scraping = False

    def __init__(self, query, query_domains=None):
        self.query = query
        self.query_domains = query_domains or []

    def search(self, max_results=10):
        return [
            {
                "href": "https://example.com/prefetched",
                "raw_content": "D" * 500,
            }
        ]


@pytest.mark.asyncio
async def test_snippet_only_results_are_sent_to_scraper():
    researcher = _make_researcher([FakeSnippetRetriever])
    urls, prefetched = await ResearchConductor(researcher)._search_relevant_source_urls(
        "rust async runtimes"
    )
    assert sorted(urls) == ["https://example.com/one", "https://example.com/two"]
    assert prefetched == []


@pytest.mark.asyncio
async def test_raw_content_results_stay_prefetched():
    researcher = _make_researcher([FakeFullContentRetriever])
    urls, prefetched = await ResearchConductor(researcher)._search_relevant_source_urls(
        "pubmed article"
    )
    assert urls == []
    assert prefetched == [
        {
            "url": "https://example.com/full",
            "raw_content": "C" * 500,
            "published_at": "",
        }
    ]


@pytest.mark.asyncio
async def test_declared_prefetch_marks_visited():
    """#2100: a prefetched URL must join ``visited_urls`` just like a scraped one,
    otherwise the next sub-query fetches it a second time."""
    researcher = _make_researcher([FakeDeclaredPrefetchRetriever])
    conductor = ResearchConductor(researcher)

    await conductor._search_relevant_source_urls("sub-query one")
    _, prefetched = await conductor._search_relevant_source_urls("sub-query two")

    assert researcher.visited_urls == {"https://example.com/prefetched"}
    assert len(prefetched) == 1


@pytest.mark.asyncio
async def test_legacy_heuristic_prefetch_marks_visited():
    researcher = _make_researcher([FakeFullContentRetriever])
    await ResearchConductor(researcher)._search_relevant_source_urls("pubmed article")
    assert researcher.visited_urls == {"https://example.com/full"}


# --------------------------------------------------------------------------- #
# _get_context_by_web_search -- planning sources must reach retrieval
# --------------------------------------------------------------------------- #

class _RecordingConductor:
    """Builds a conductor whose retriever answers the planning query once and
    every later query with nothing, plus a scraper that "reads" the page."""

    CONTENT = "Verified award winner: Example."

    def __init__(self, *, full_content=False, report_type="research_report", subtopics=None):
        self.calls = []
        self.events = []
        full_content_flag = full_content

        class Retriever:
            requires_scraping = not full_content_flag

            def __init__(self, query, query_domains=None):
                self.query = query

            def search(self, max_results=5):
                self_outer.calls.append(self.query)
                if len(self_outer.calls) == 1:
                    result = {"href": "https://example.org/award", "body": "Preview only"}
                    if full_content_flag:
                        result["raw_content"] = self_outer.CONTENT
                    return [result, dict(result)]
                return []

        self_outer = self
        self.retriever_class = Retriever

        async def browse(urls):
            return [{"url": url, "raw_content": self.CONTENT} for url in urls]

        async def compress(query, data):
            return " ".join(item["raw_content"] for item in data)

        async def log_event(*args, **kwargs):
            self.events.append(kwargs)

        researcher = _make_researcher(
            [Retriever],
            report_type=report_type,
            subtopics=subtopics or [],
            scraper_manager=SimpleNamespace(browse_urls=AsyncMock(side_effect=browse)),
            context_manager=SimpleNamespace(
                get_similar_content_by_query=AsyncMock(side_effect=compress)
            ),
            _log_event=log_event,
        )
        self.researcher = researcher
        self.conductor = ResearchConductor(researcher)

    async def research(self, **kwargs):
        with patch("backend.skills.researcher.expand_sub_queries",
                   AsyncMock(return_value=["targeted follow-up"])), \
             patch("backend.skills.researcher.stream_output", AsyncMock()):
            return await self.conductor._get_context_by_web_search(
                "original question", **kwargs
            )

    def fetched_urls(self):
        return [
            url
            for call in self.researcher.scraper_manager.browse_urls.call_args_list
            for url in call.args[0]
        ]


@pytest.mark.asyncio
async def test_planning_url_survives_empty_followup_searches():
    harness = _RecordingConductor()
    context = await harness.research()
    assert "Verified award winner: Example." in context
    assert "Preview only" not in context
    assert harness.fetched_urls().count("https://example.org/award") == 1
    assert "targeted follow-up" in harness.calls


@pytest.mark.asyncio
async def test_subtopic_preserves_planning_source_without_researching_original_query():
    harness = _RecordingConductor(report_type="subtopic_report")
    context = await harness.research()
    assert "Verified award winner: Example." in context
    assert harness.calls.count("original question") == 1


@pytest.mark.asyncio
async def test_full_content_is_preserved_without_fetching_url():
    harness = _RecordingConductor(full_content=True)
    context = await harness.research()
    assert "Verified award winner: Example." in context
    assert harness.fetched_urls() == []


@pytest.mark.asyncio
async def test_provided_documents_do_not_trigger_web_scraping():
    harness = _RecordingConductor()
    context = await harness.research(
        scraped_data=[{"url": "local", "raw_content": "Provided document."}]
    )
    assert "Provided document." in context
    harness.researcher.scraper_manager.browse_urls.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_initial_page_does_not_abort_followups():
    harness = _RecordingConductor()
    harness.researcher.scraper_manager.browse_urls.side_effect = RuntimeError(
        "Page unavailable"
    )
    await harness.research()
    assert "targeted follow-up" in harness.calls


@pytest.mark.asyncio
async def test_empty_initial_results_still_allow_followup_context():
    harness = _RecordingConductor()
    with patch.object(harness.conductor, "_get_initial_search_results",
                      AsyncMock(return_value=[])):
        context = await harness.research()
    assert "Verified award winner: Example." in context


@pytest.mark.asyncio
async def test_initial_results_do_not_replace_other_retrievers():
    harness = _RecordingConductor()

    class OtherRetriever:
        requires_scraping = True

        def __init__(self, query, query_domains=None):
            pass

        def search(self, max_results=5):
            return [{"href": "https://example.org/other", "body": "Other preview"}]

    harness.researcher.retrievers.append(OtherRetriever)
    await harness.research()
    assert sorted(harness.fetched_urls()) == [
        "https://example.org/award",
        "https://example.org/other",
    ]


@pytest.mark.asyncio
async def test_mcp_planning_results_are_not_scraped():
    harness = _RecordingConductor()
    harness.researcher.retrievers[0].__name__ = "MCPRetriever"
    context = await harness.conductor._get_context_from_initial_results(
        "question", [], [{"href": "https://example.org/mcp"}]
    )
    assert context == ""
    harness.researcher.scraper_manager.browse_urls.assert_not_awaited()


# --------------------------------------------------------------------------- #
# _get_context_by_web_search -- sub-query vs planning query
# --------------------------------------------------------------------------- #

SAAS_QUERY = "SaaS 出海市场规模调研"
SAAS_FACT = "2024 年中国 SaaS 出海市场规模约 123 亿美元。"


class _SubQueryHarness:
    """The API answers the same text with the same hits, so a sub-query equal to
    the planning query would otherwise see every URL already visited."""

    def __init__(self, *, subtopics=None):
        self.calls = []
        self.events = []

        class Retriever:
            requires_scraping = True

            def __init__(self, query, query_domains=None):
                self.query = query

            def search(self, max_results=5):
                outer.calls.append(self.query)
                return [{"href": "https://example.org/saas", "body": "Preview only"}]

        outer = self

        async def browse(urls):
            return [{"url": u, "raw_content": SAAS_FACT} for u in urls]

        async def compress(query, data):
            return " ".join(item["raw_content"] for item in data)

        async def log_event(*args, **kwargs):
            self.events.append(kwargs)

        self.researcher = _make_researcher(
            [Retriever],
            report_type="subtopic_report",
            subtopics=subtopics or [],
            scraper_manager=SimpleNamespace(browse_urls=AsyncMock(side_effect=browse)),
            context_manager=SimpleNamespace(
                get_similar_content_by_query=AsyncMock(side_effect=compress)
            ),
            _log_event=log_event,
        )
        self.conductor = ResearchConductor(self.researcher)

    def done_events(self):
        return [e for e in self.events if e.get("action") == "subquery_done"]


@pytest.mark.asyncio
async def test_same_query_subtask_reuses_planning_context():
    harness = _SubQueryHarness(subtopics=[SAAS_QUERY])
    with patch("backend.skills.researcher.stream_output", AsyncMock()):
        context = await harness.conductor._get_context_by_web_search(SAAS_QUERY)

    # 规划阶段搜一次即可，子任务不再重复搜索同一文本（重复只会拿到已 visited 的 URL）
    assert harness.calls == [SAAS_QUERY]
    assert "123 亿美元" in context
    assert context.count("123 亿美元") == 1  # 素材不重复拼接

    done = harness.done_events()
    assert len(done) == 1
    assert done[0]["details"]["has_content"] is True
    assert "未找到相关内容" not in done[0]["details"]["summary"]


@pytest.mark.asyncio
async def test_distinct_subtasks_still_search_independently():
    harness = _SubQueryHarness(subtopics=["竞争格局"])
    with patch("backend.skills.researcher.expand_sub_queries",
               AsyncMock(return_value=["竞争格局"])), \
            patch("backend.skills.researcher.stream_output", AsyncMock()):
        context = await harness.conductor._get_context_by_web_search(SAAS_QUERY)

    assert "竞争格局" in harness.calls
    assert "123 亿美元" in context
    assert all(d["details"]["has_content"] for d in harness.done_events())


# --------------------------------------------------------------------------- #
# conduct_research -- complementary web context
# --------------------------------------------------------------------------- #

class _DummyRetriever:
    pass


@pytest.mark.parametrize(
    ("complement_source_urls", "additional_research", "expected_context"),
    [
        (True, "web context", "source context web context"),
        (True, [], "source context"),
        (False, "unused web context", "source context"),
    ],
    ids=["complement-joined", "complement-empty", "complement-disabled"],
)
@pytest.mark.asyncio
async def test_complementary_web_context_is_joined_without_corruption(
    complement_source_urls, additional_research, expected_context
):
    researcher = SimpleNamespace(
        query="test query",
        source_urls=["https://example.com/source"],
        complement_source_urls=complement_source_urls,
        agent="agent",
        role="role",
        retrievers=[_DummyRetriever],
        cfg=SimpleNamespace(curate_sources=False),
        verbose=False,
        query_domains=[],
    )
    conductor = ResearchConductor(researcher)
    conductor.json_handler = None
    conductor._get_context_by_urls = AsyncMock(return_value="source context")
    conductor._get_context_by_web_search = AsyncMock(return_value=additional_research)

    result = await conductor.conduct_research()

    assert result == expected_context
    assert researcher.context == result
    conductor._get_context_by_urls.assert_awaited_once_with(
        ["https://example.com/source"]
    )
    if complement_source_urls:
        conductor._get_context_by_web_search.assert_awaited_once_with(
            "test query", [], []
        )
    else:
        conductor._get_context_by_web_search.assert_not_awaited()