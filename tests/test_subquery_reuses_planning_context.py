"""A sub-query identical to the planning query must reuse planning context.

Real-run repro: a HITL-approved sub-task becomes the agent's own query
(``Researcher(query=task, subtopics=[task])``), so the planning pass searches
that query, scrapes its URLs and marks them visited. The sub-query then
searches the very same text, gets the same URLs back, and ``_get_new_urls``
drops all of them as already visited - so the sub-task reported
"未找到相关内容" while the pages had in fact been read.
"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.skills.researcher import ResearchConductor


class ReusePlanningContextTests(unittest.IsolatedAsyncioTestCase):
    QUERY = "SaaS 出海市场规模调研"

    def make_conductor(self, *, subtopics=None):
        calls = []
        events = []

        class Retriever:
            requires_scraping = True

            def __init__(self, query, query_domains=None):
                self.query = query

            def search(self, max_results=5):
                # The API answers with the same hits for the same text.
                calls.append(self.query)
                return [{"href": "https://example.org/saas", "body": "Preview only"}]

        async def browse(urls):
            return [{"url": u, "raw_content": "2024 年中国 SaaS 出海市场规模约 123 亿美元。"} for u in urls]

        async def compress(query, data):
            return " ".join(item["raw_content"] for item in data)

        async def log_event(*args, **kwargs):
            events.append(kwargs)

        researcher = SimpleNamespace(
            retrievers=[Retriever],
            cfg=SimpleNamespace(max_search_results_per_query=5),
            verbose=False,
            websocket=None,
            visited_urls=set(),
            scraped_cache={},
            role="Researcher",
            parent_query="",
            report_type="subtopic_report",
            subtopics=subtopics or [],
            kwargs={},
            add_costs=lambda *a: None,
            add_research_sources=lambda *a: None,
            vector_store=None,
            scraper_manager=SimpleNamespace(browse_urls=AsyncMock(side_effect=browse)),
            context_manager=SimpleNamespace(
                get_similar_content_by_query=AsyncMock(side_effect=compress)
            ),
            _log_event=log_event,
        )
        return ResearchConductor(researcher), calls, events

    async def test_same_query_subtask_reuses_planning_context(self):
        conductor, calls, events = self.make_conductor(subtopics=[self.QUERY])
        with patch("backend.skills.researcher.stream_output", AsyncMock()):
            context = await conductor._get_context_by_web_search(self.QUERY)

        # 规划阶段搜一次即可，子任务不再重复搜索同一文本（重复只会拿到已 visited 的 URL）
        self.assertEqual(calls, [self.QUERY])
        self.assertIn("123 亿美元", context)
        self.assertEqual(context.count("123 亿美元"), 1)  # 素材不重复拼接

        done = [e for e in events if e.get("action") == "subquery_done"]
        self.assertEqual(len(done), 1)
        self.assertTrue(done[0]["details"]["has_content"])
        self.assertNotIn("未找到相关内容", done[0]["details"]["summary"])

    async def test_distinct_subtasks_still_search_independently(self):
        conductor, calls, events = self.make_conductor(subtopics=["竞争格局"])
        with patch("backend.skills.researcher.expand_sub_queries", AsyncMock(return_value=["竞争格局"])), \
                patch("backend.skills.researcher.stream_output", AsyncMock()):
            context = await conductor._get_context_by_web_search(self.QUERY)

        # 规划查询与子任务不同：子任务照常独立搜索
        self.assertIn("竞争格局", calls)
        self.assertIn("123 亿美元", context)
        done = [e for e in events if e.get("action") == "subquery_done"]
        self.assertTrue(all(d["details"]["has_content"] for d in done))


if __name__ == "__main__":
    unittest.main()
