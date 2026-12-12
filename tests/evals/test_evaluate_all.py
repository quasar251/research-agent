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
    _estimate_run_cost,
    _format_bad_cases,
    _load_bad_cases,
    _load_industry_rows,
    evaluate_all,
    evaluate_queries,
    render_text_report,
)
from evals.grader import CostTrackingGrader, configure_eval_speed, effective_speed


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


async def _fake_run_ok(query, depth="deep"):
    return REPORT, SOURCES, "source context text", 0.0123, 4.5, 3.0, 1.5, depth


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
        async def boom(query, depth="deep"):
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


class TestIndustryDataset(unittest.TestCase):
    """The industry set is the scoring denominator — a broken row breaks every run.

    Growing the set is expected; silently shipping a row with no anchors, a
    duplicate id, or a typo'd depth would corrupt comparison across runs.
    """

    def setUp(self):
        self.rows = _load_industry_rows()

    def test_every_row_has_golden_anchors(self):
        for row in self.rows:
            with self.subTest(row=row["id"]):
                self.assertGreaterEqual(len(row["golden_subtopics"]), 3)
                self.assertGreaterEqual(len(row["golden_facts"]), 3)

    def test_ids_and_queries_are_unique(self):
        ids = [r["id"] for r in self.rows]
        queries = [r["query"] for r in self.rows]

        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(queries), len(set(queries)))

    def test_depth_is_only_simple_or_deep(self):
        for row in self.rows:
            with self.subTest(row=row["id"]):
                self.assertIn(row["depth"], {"simple", "deep"})

    def test_id_prefix_matches_its_domain(self):
        """A pv-* row must stay in 光伏 — the prefix is how logs are read."""
        by_domain: dict[str, set[str]] = {}
        for row in self.rows:
            by_domain.setdefault(row["domain"], set()).add(row["id"].split("-")[0])

        for domain, prefixes in by_domain.items():
            with self.subTest(domain=domain):
                self.assertEqual(len(prefixes), 1, f"{domain} mixes prefixes {prefixes}")

    def test_covers_every_promised_domain(self):
        domains = {r["domain"] for r in self.rows}

        self.assertEqual(
            domains, {"光伏", "动力电池", "半导体设备", "CXO", "工业机器人", "跨境电商"})

    def test_each_domain_has_a_brief_row(self):
        """Every domain needs at least one simple row for the depth sweep."""
        for domain in {r["domain"] for r in self.rows}:
            with self.subTest(domain=domain):
                depths = {r["depth"] for r in self.rows if r["domain"] == domain}
                self.assertIn("simple", depths)

    def test_ids_selects_in_given_order(self):
        """A balanced subset cannot be a prefix, so ids must be selectable."""
        picked = _load_industry_rows(ids="semi-04,pv-01")

        self.assertEqual([r["id"] for r in picked], ["semi-04", "pv-01"])

    def test_ids_overrides_limit(self):
        picked = _load_industry_rows(n=1, ids="bat-05,pv-02")

        self.assertEqual([r["id"] for r in picked], ["bat-05", "pv-02"])

    def test_unknown_id_raises_with_available_ids(self):
        with self.assertRaises(ValueError) as ctx:
            _load_industry_rows(ids="pv-99")

        self.assertIn("pv-99", str(ctx.exception))

    def test_duplicate_id_in_argument_raises(self):
        with self.assertRaises(ValueError):
            _load_industry_rows(ids="pv-01,pv-01")


class TestBadCaseLedger(unittest.TestCase):
    """The Bad Case ledger is the §4.4 flywheel: failures the metrics must catch."""

    # Reported outside the per-quality summary, so not in QUALITY_NAMES.
    EXTRA_METRICS = {"failure_rate", "hallucination"}

    def test_shipped_ledger_is_complete(self):
        cases = _load_bad_cases()

        self.assertGreaterEqual(len(cases), 5)
        for case in cases:
            self.assertTrue(case["detect_with"], f"{case['id']} has no metric")

    def test_every_case_names_a_known_metric(self):
        known = set(QUALITY_NAMES) | self.EXTRA_METRICS
        for case in _load_bad_cases():
            unknown = set(case["detect_with"]) - known
            self.assertFalse(unknown, f"{case['id']} cites unknown metric(s) {unknown}")

    def test_ledger_is_independent_of_the_query_set(self):
        """Ledger rows are failure notes, not queries to run."""
        for case in _load_bad_cases():
            self.assertIn("query", case)
            self.assertIn("observed", case)

    def test_format_groups_cases_by_metric(self):
        lines = _format_bad_cases([
            {"id": "c1", "query": "q", "case_type": "t", "severity": "high",
             "observed": "o", "expected": "e", "detect_with": ["m1", "m2"]},
            {"id": "c2", "query": "q", "case_type": "t", "severity": "low",
             "observed": "o", "expected": "e", "detect_with": ["m2"]},
        ])
        text = "\n".join(lines)

        self.assertIn("bad cases: 2", text)
        self.assertIn("m1", text)
        # m1 only catches c1, m2 catches both — the grouping is what makes gaps visible.
        self.assertRegex(text, r"m1\s+1 case\(s\): c1")
        self.assertRegex(text, r"m2\s+2 case\(s\): c1,c2")

    def test_incomplete_row_raises(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch as _patch

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad_cases.jsonl"
            bad.write_text('{"id": "x", "query": "q"}\n', encoding="utf-8")
            with _patch("evals.evaluate_all.BAD_CASES", bad):
                with self.assertRaises(ValueError):
                    _load_bad_cases()

    def test_row_without_detecting_metric_raises(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch as _patch

        row = ('{"id": "x", "query": "q", "case_type": "t", "severity": "high",'
               ' "observed": "o", "expected": "e", "detect_with": []}')
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad_cases.jsonl"
            bad.write_text(row + "\n", encoding="utf-8")
            with _patch("evals.evaluate_all.BAD_CASES", bad):
                with self.assertRaises(ValueError):
                    _load_bad_cases()

    def test_duplicate_ids_raise(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch as _patch

        row = ('{"id": "dup", "query": "q", "case_type": "t", "severity": "high",'
               ' "observed": "o", "expected": "e", "detect_with": ["m"]}')
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad_cases.jsonl"
            bad.write_text(row + "\n" + row + "\n", encoding="utf-8")
            with _patch("evals.evaluate_all.BAD_CASES", bad):
                with self.assertRaises(ValueError):
                    _load_bad_cases()


class TestCostAccounting(unittest.TestCase):
    """Grading spend used to be invisible: a run printed $0.24 while costing
    roughly $0.65. These tests pin the accounting that fixes that."""

    class _FakeModel:
        def __init__(self, input_tokens=4000, output_tokens=400):
            self.input_tokens = input_tokens
            self.output_tokens = output_tokens
            self.calls = 0

        async def ainvoke(self, *args, **kwargs):
            self.calls += 1
            response = MagicMock()
            response.content = "x" * 100
            response.usage_metadata = {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
            }
            response.response_metadata = {}
            return response

    def test_grader_cost_uses_deepseek_table(self):
        # deepseek-chat: $0.27/MTok in, $1.10/MTok out
        grader = CostTrackingGrader(self._FakeModel(), "deepseek-chat")
        asyncio.run(grader.ainvoke("p"))
        expected = (4000 * 0.27 + 400 * 1.10) / 1_000_000
        self.assertAlmostEqual(grader.cost, expected, places=9)

    def test_grader_accumulates_across_calls(self):
        grader = CostTrackingGrader(self._FakeModel(), "deepseek-chat")
        for _ in range(6):
            asyncio.run(grader.ainvoke("p"))
        self.assertEqual(grader.calls, 6)
        self.assertEqual(grader.input_tokens, 24000)
        one_call = (4000 * 0.27 + 400 * 1.10) / 1_000_000
        self.assertAlmostEqual(grader.cost, one_call * 6, places=9)

    def test_reset_clears_counters(self):
        grader = CostTrackingGrader(self._FakeModel(), "deepseek-chat")
        asyncio.run(grader.ainvoke("p"))
        grader.reset()
        self.assertEqual((grader.cost, grader.calls), (0.0, 0))

    def test_untracked_grader_reads_as_free(self):
        from evals.evaluate_all import _grader_spend

        self.assertEqual(_grader_spend(AsyncMock()), 0.0)

    def test_result_total_includes_grading(self):
        r = AllMetricsResult(query="q", cost=0.01, grader_cost=0.02)
        self.assertAlmostEqual(r.cost, 0.01)
        out = r.to_dict()
        self.assertAlmostEqual(out["grader_cost"], 0.02)
        self.assertIn("grading=$0.0200", r.summary())

    def test_estimate_scales_with_claim_count(self):
        cheap = _estimate_run_cost(20, run_subtopic=True, run_claims=True, max_claims=3)
        full = _estimate_run_cost(20, run_subtopic=True, run_claims=True, max_claims=6)
        self.assertLess(cheap[1], full[1])
        self.assertAlmostEqual(cheap[0], full[0])   # research side unchanged

    def test_estimate_drops_grading_when_llm_metrics_off(self):
        research, grading = _estimate_run_cost(
            20, run_subtopic=False, run_claims=False, max_claims=6)
        self.assertEqual(grading, 0.0)
        self.assertGreater(research, 0.0)


class TestGraderThinkingDisabled(unittest.TestCase):
    """Grading is classification, not reasoning.

    DeepSeek-flash thinks by default and bills thinking tokens at the output
    rate (4x input). Measured on one verify call: 489 output tokens, 406 of them
    reasoning, $0.00116, 2.6s. With thinking off: 73 tokens, $0.00065, 0.7s. The
    graders ask closed questions ("is this covered", "does this number appear"),
    so the chain of thought was pure cost.
    """

    def test_deepseek_grader_disables_thinking(self):
        from evals.grader import make_grader_model

        with patch("evals.grader.grader_config",
                   return_value=("deepseek-flash", "https://api.deepseek.com", "k")):
            grader = make_grader_model()
        self.assertEqual(grader._model.extra_body, {"thinking": {"type": "disabled"}})

    def test_non_deepseek_grader_leaves_request_alone(self):
        """``thinking`` is a DeepSeek-only field; another provider would reject it."""
        from evals.grader import make_grader_model

        with patch("evals.grader.grader_config",
                   return_value=("gpt-4o-mini", "https://api.openai.com", "k")):
            grader = make_grader_model()
        self.assertIsNone(getattr(grader._model, "extra_body", None))

    def test_is_deepseek_recognises_legacy_names(self):
        from evals.grader import _is_deepseek

        self.assertTrue(_is_deepseek("deepseek-flash"))
        self.assertTrue(_is_deepseek("deepseek-v4-pro"))
        self.assertFalse(_is_deepseek("gpt-4o"))
        self.assertFalse(_is_deepseek(None))


if __name__ == "__main__":
    unittest.main()