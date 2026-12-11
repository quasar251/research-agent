"""
Unit tests for evals/evaluate_all.py

Covers:
  - One researcher run feeds every metric (no re-running per suite)
  - Metric key set stays stable when metrics are gated off
  - Optional metrics (hallucination, SimpleQA) are present only when requested
  - A researcher failure is captured on the result, not raised
"""

import asyncio
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from evals.evaluate_all import (
    QUALITY_NAMES,
    AllMetricsResult,
    evaluate_all,
    evaluate_queries,
    render_text_report,
)
from evals.grader import configure_eval_speed, effective_speed


def _msg(content):
    m = MagicMock()
    m.content = content
    return m


def _grader(*responses):
    """Async grader whose LLM calls return the given payloads in order.

    ``invoke`` is for SimpleQA's synchronous grading call.
    """
    g = AsyncMock()
    g.ainvoke = AsyncMock(side_effect=[_msg(r) for r in responses])
    g.invoke = MagicMock(return_value=_msg("A"))
    return g


REPORT = "Body cites https://nature.com/a.\n\n## References\n1. https://nature.com/a"
SOURCES = ["https://nature.com/a", "https://example.com/b"]


async def _fake_run_ok(query):
    return REPORT, SOURCES, "source context text", 0.0123, 4.5, 3.0, 1.5


class TestEvaluateAll(unittest.IsolatedAsyncioTestCase):

    async def test_single_run_yields_every_metric(self):
        grader = _grader(
            json.dumps([{"domain": "nature.com", "score": 0.9, "reason": "academic"}]),
            json.dumps(["sub one", "sub two"]),
            "Yes",
            "No",
            json.dumps(["claim one"]),
            json.dumps([{"claim": "claim one", "category": "supported",
                         "score": 1.0, "reason": "in source"}]),
        )
        runner = AsyncMock(side_effect=_fake_run_ok)

        with patch("evals.evaluate_all._run_researcher", runner), \
             patch("evals.evaluate_all._hallucination",
                   AsyncMock(return_value={"is_hallucination": False, "reasoning": "ok"})):
            result = await evaluate_all("Q?", answer="42", grader_model=grader)

        # The researcher must run exactly once for all metrics.
        runner.assert_awaited_once()
        self.assertEqual(result.metrics["quality"].keys(), set(QUALITY_NAMES))
        self.assertIsNotNone(result.scores["source_diversity"])
        self.assertFalse(result.metrics["hallucination"].get("is_hallucination"))
        self.assertEqual(result.metrics["simpleqa"]["grade"], "CORRECT")
        self.assertIsNone(result.error)

    async def test_gated_metrics_are_skipped_not_missing(self):
        grader = _grader(json.dumps([{"domain": "nature.com", "score": 0.9, "reason": "a"}]))
        with patch("evals.evaluate_all._run_researcher", AsyncMock(side_effect=_fake_run_ok)):
            result = await evaluate_all(
                "Q?", run_subtopic=False, run_unsupported_claim=False,
                run_hallucination=False, grader_model=grader)

        # Key set is stable; gated metrics are explicitly skipped.
        self.assertEqual(result.metrics["quality"].keys(), set(QUALITY_NAMES))
        self.assertTrue(result.metrics["quality"]["subtopic_coverage"]["skipped"])
        self.assertTrue(result.metrics["quality"]["unsupported_claim"]["skipped"])
        self.assertNotIn("hallucination", result.metrics)
        self.assertNotIn("simpleqa", result.metrics)

    async def test_researcher_failure_is_captured(self):
        async def boom(query):
            raise RuntimeError("search exploded")

        with patch("evals.evaluate_all._run_researcher", boom):
            result = await evaluate_all("Q?", grader_model=_grader())

        self.assertIn("search exploded", result.error)
        self.assertEqual(result.metrics, {})
        self.assertIn("ERROR", result.summary())

    async def test_skipped_metrics_surface_reason_in_summary(self):
        grader = _grader(
            json.dumps([{"domain": "nature.com", "score": 0.9, "reason": "a"}]),
            "not json at all",   # subtopic generation fails to parse
            json.dumps([]),      # no claims extracted
        )
        with patch("evals.evaluate_all._run_researcher", AsyncMock(side_effect=_fake_run_ok)), \
             patch("evals.evaluate_all._hallucination",
                   AsyncMock(return_value={"skipped": True, "reason": "judges missing"})):
            result = await evaluate_all("Q?", grader_model=grader)

        text = result.summary()
        self.assertIn("SKIPPED", text)
        self.assertIn("judges missing", text)


class TestConcurrency(unittest.IsolatedAsyncioTestCase):
    """Batching queries stays ordered and actually overlaps the work."""

    async def test_results_keep_input_order(self):
        async def slow(query, **kwargs):
            # Later queries finish first, so ordering can only come from the gather.
            await asyncio.sleep({"a": 0.05, "b": 0.03, "c": 0.01}[query])
            r = AllMetricsResult(query=query)
            r.cost = 1.0
            return r

        with patch("evals.evaluate_all.evaluate_all", slow):
            results = await evaluate_queries(["a", "b", "c"], concurrency=3)

        self.assertEqual([r.query for r in results], ["a", "b", "c"])

    async def test_concurrency_overlaps_work(self):
        async def slow(query, **kwargs):
            await asyncio.sleep(0.1)
            return AllMetricsResult(query=query)

        with patch("evals.evaluate_all.evaluate_all", slow):
            started = time.perf_counter()
            await evaluate_queries(["a", "b", "c", "d"], concurrency=4)
            parallel = time.perf_counter() - started

            started = time.perf_counter()
            await evaluate_queries(["a", "b", "c", "d"], concurrency=1)
            sequential = time.perf_counter() - started

        # Four 0.1s queries at once must beat running them one by one.
        self.assertLess(parallel, sequential / 2)

    async def test_concurrency_respects_the_cap(self):
        active = 0
        peak = 0

        async def slow(query, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return AllMetricsResult(query=query)

        with patch("evals.evaluate_all.evaluate_all", slow):
            await evaluate_queries(["a", "b", "c", "d", "e"], concurrency=2)

        self.assertLessEqual(peak, 2)


class TestTextReport(unittest.TestCase):
    """The .txt report mirrors the console output, so both must agree."""

    def _result(self):
        from evals.evaluate_all import AllMetricsResult

        return AllMetricsResult(
            query="Q?",
            metrics={"quality": {
                "citation_faithfulness": {"score": 1.0, "reason": "ok"},
                "source_diversity": {"score": 0.5, "reason": "two domains"},
                "source_authority": {"score": 0.9, "reason": "academic"},
                "subtopic_coverage": {"skipped": True, "reason": "disabled by flag"},
                "unsupported_claim": {"score": 0.25, "reason": "one claim"},
            }},
            cost=0.01,
            latency_seconds=3.0,
            source_count=2,
        )

    def test_report_contains_header_aggregates_and_query_blocks(self):
        text = render_text_report([self._result()], wall_seconds=5.0)

        self.assertIn("=== ALL METRICS ===", text)
        self.assertIn("=== SUMMARY ===", text)
        self.assertIn("=== PER QUERY ===", text)
        self.assertIn(">> Q?", text)
        # Aggregate averages are computed from the scored metrics only.
        self.assertIn("avg_citation_faithfulness: 1.0", text)
        self.assertIn("avg_subtopic_coverage: None", text)
        # Per-query block is reused verbatim from summary().
        self.assertIn("SKIPPED", text)

    def test_error_result_appears_in_text_report(self):
        from evals.evaluate_all import AllMetricsResult

        text = render_text_report(
            [AllMetricsResult(query="boom", error="RuntimeError: exploded")], wall_seconds=1.0)

        self.assertIn("failed: 1", text)
        self.assertIn("[ERROR] RuntimeError: exploded", text)


class TestEvalSpeedOverride(unittest.TestCase):
    """Research depth can be tightened for an eval run without touching .env."""

    def setUp(self):
        # Restore the ambient values after each test so nothing leaks.
        self._saved = {
            var: os.environ.get(var)
            for var in ("MAX_SEARCH_RESULTS_PER_QUERY", "MAX_SUBTOPICS")
        }

    def tearDown(self):
        for var, value in self._saved.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value

    def test_override_applies_to_this_process_only(self):
        for var in self._saved:
            os.environ.pop(var, None)

        applied = configure_eval_speed(2, 1)

        self.assertEqual(applied, {
            "MAX_SEARCH_RESULTS_PER_QUERY": "2", "MAX_SUBTOPICS": "1"})
        self.assertEqual(os.environ["MAX_SEARCH_RESULTS_PER_QUERY"], "2")
        self.assertEqual(os.environ["MAX_SUBTOPICS"], "1")

    def test_none_and_zero_mean_no_override(self):
        os.environ.pop("MAX_SEARCH_RESULTS_PER_QUERY", None)
        os.environ.pop("MAX_SUBTOPICS", None)

        applied = configure_eval_speed(None, 0)

        self.assertEqual(applied, {})
        self.assertNotIn("MAX_SEARCH_RESULTS_PER_QUERY", os.environ)
        self.assertNotIn("MAX_SUBTOPICS", os.environ)

    def test_partial_override_only_sets_the_given_knob(self):
        os.environ.pop("MAX_SEARCH_RESULTS_PER_QUERY", None)
        os.environ.pop("MAX_SUBTOPICS", None)

        applied = configure_eval_speed(search_results=3, subtopics=None)

        self.assertEqual(applied, {"MAX_SEARCH_RESULTS_PER_QUERY": "3"})
        self.assertNotIn("MAX_SUBTOPICS", os.environ)

    def test_effective_speed_reflects_the_override(self):
        configure_eval_speed(2, 1)

        self.assertEqual(effective_speed(), {
            "max_search_results_per_query": 2, "max_subtopics": 1})


if __name__ == "__main__":
    unittest.main()