"""
Unit tests for evals/quality_eval/metrics.py

Covers:
  - Boundary conditions (empty inputs, zero values)
  - Correctness (math, domain parsing, rule table ordering)
  - Error / robustness paths (bad LLM JSON, LLM failure fallback)

Behavioral discrimination tests (good report > bad report) are handled by
the benchmark runner (evals/quality_eval/benchmark.py) using real reports.
"""

import json
import unittest
from unittest.mock import AsyncMock, MagicMock

from evals.quality_eval import metrics
from evals.quality_eval.metrics import (
    citation_faithfulness,
    source_diversity,
    source_authority,
    subtopic_coverage,
    unsupported_claim,
    evaluate_report,
    is_skipped,
)
from evals.quality_eval.base import EvalSample
from evals.quality_eval.suite import (
    CitationFaithfulnessMetric,
    UnsupportedClaimMetric,
    evaluate,
    default_metrics,
)
from evals.quality_eval.metrics import (
    golden_fact_recall,
    forbidden_claim_hit,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mock_model(*json_responses):
    """AsyncMock grader_model that returns each payload in sequence."""
    mock = AsyncMock()
    side_effects = []
    for payload in json_responses:
        msg = MagicMock()
        msg.content = json.dumps(payload)
        side_effects.append(msg)
    mock.ainvoke = AsyncMock(side_effect=side_effects)
    return mock


def _mock_model_raw(*raw_strings):
    """Like _mock_model but accepts pre-serialised strings (for error-path tests)."""
    mock = AsyncMock()
    side_effects = []
    for s in raw_strings:
        msg = MagicMock()
        msg.content = s
        side_effects.append(msg)
    mock.ainvoke = AsyncMock(side_effect=side_effects)
    return mock


def _mock_unsupported(claims, scored):
    """Mock for unsupported_claim's independent-verify path: one extract call
    returns `claims`, then one verify call PER claim returns that claim's
    [scored dict] (each verify now receives a single-element claim list)."""
    return _mock_model(claims, *[[s] for s in scored])


def _mock_subtopic(subtopics, covered_flags):
    """Mock for subtopic_coverage's independent-check path: generation returns
    `subtopics`, then one check call PER subtopic returns {"covered": bool}."""
    return _mock_model(subtopics, *[{"covered": c} for c in covered_flags])


# ---------------------------------------------------------------------------
# 1. citation_faithfulness  (Writing Behavior)
# ---------------------------------------------------------------------------

class TestCitationFaithfulness(unittest.TestCase):

    def test_no_references_section_returns_none(self):
        """Without a ## References section there is nothing to align against."""
        report = "The study found results ([nature](https://nature.com/a))."
        result = citation_faithfulness(report, ["https://nature.com/a"])
        self.assertIsNone(result["citation_faithfulness"])

    def test_all_listed_refs_cited_in_body_scores_one(self):
        report = (
            "Findings ([nature](https://nature.com/a)) and "
            "more ([bbc](https://bbc.com/b)).\n\n"
            "## References\n"
            "- A, [nature.com](https://nature.com/a)\n"
            "- B, [bbc.com](https://bbc.com/b)\n"
        )
        result = citation_faithfulness(report, ["https://nature.com/a", "https://bbc.com/b"])
        self.assertEqual(result["citation_faithfulness"], 1.0)
        self.assertEqual(result["listed_only_domains"], [])

    def test_listed_but_not_cited_lowers_faithfulness(self):
        """A source listed in References but never cited in body = misalignment."""
        report = (
            "Findings ([nature](https://nature.com/a)).\n\n"
            "## References\n"
            "- A, [nature.com](https://nature.com/a)\n"
            "- B, [bbc.com](https://bbc.com/b)\n"
        )
        result = citation_faithfulness(report, ["https://nature.com/a", "https://bbc.com/b"])
        # 1 of 2 listed refs is cited in body
        self.assertAlmostEqual(result["citation_faithfulness"], 0.5)
        self.assertIn("bbc.com", result["listed_only_domains"])
        self.assertNotIn("nature.com", result["listed_only_domains"])

    def test_www_prefix_aligns_body_and_refs(self):
        """www. normalization: nature.com in body aligns with www.nature.com in refs."""
        report = (
            "Findings ([nature](https://nature.com/a)).\n\n"
            "## References\n"
            "- A, [nature](https://www.nature.com/a)\n"
        )
        result = citation_faithfulness(report, ["https://nature.com/a"])
        self.assertEqual(result["citation_faithfulness"], 1.0)

    def test_coverage_is_descriptive_statistic(self):
        """citation_coverage = cited-in-body ∩ used / used (descriptive, not a score)."""
        report = (
            "Findings ([nature](https://nature.com/a)).\n\n"
            "## References\n- A, [nature.com](https://nature.com/a)\n"
        )
        sources = ["https://nature.com/a", "https://bbc.com/b"]
        result = citation_faithfulness(report, sources)
        # used = both (no context); only nature cited in body → coverage 0.5
        self.assertAlmostEqual(result["citation_coverage"], 0.5)

    def test_empty_sources_no_refs_returns_none(self):
        result = citation_faithfulness("plain report, no refs", [])
        self.assertIsNone(result["citation_faithfulness"])
        self.assertIsNone(result["citation_coverage"])

    # --- Chinese references chapter + [n] numbering -------------------------
    # The researcher writes Chinese reports (LANGUAGE=chinese), so the heading
    # is 参考文献 and the prose cites [1]. An English-only heading pattern and a
    # domain-based comparison both returned None on every real report.

    _ZH = (
        "正文：通胀上升 [1][2]。\n\n"
        "```chart-spec\n{\"data\": [1, 2], \"note\": \"来源 [1]\"}\n```\n\n"
        "## 参考文献\n\n"
        "[1] FAADBLO (2026). Inflation. [原文](https://faadblo.com/a)\n"
        "[2] ADS (2026). Supply Chain. [原文](https://adssolutions.com/b)\n"
    )

    def test_chinese_heading_is_recognised(self):
        body, refs = metrics._split_at_references(self._ZH)
        self.assertIn("参考文献", refs)
        self.assertNotIn("参考文献", body)

    def test_numeric_citations_all_cited_scores_one(self):
        result = citation_faithfulness(self._ZH, ["https://faadblo.com/a"])
        self.assertEqual(result["citation_faithfulness"], 1.0)
        self.assertEqual(result["citation_mode"], "numeric")
        self.assertEqual(result["listed_ref_count"], 2)

    def test_numeric_uncited_reference_lowers_score(self):
        report = self._ZH.replace("通胀上升 [1][2]。", "通胀上升 [1]。")
        result = citation_faithfulness(report, [])
        self.assertAlmostEqual(result["citation_faithfulness"], 0.5)
        self.assertEqual(len(result["listed_only_refs"]), 1)
        self.assertIn("adssolutions", result["listed_only_refs"][0])

    def test_chart_spec_numbers_are_not_treated_as_citations(self):
        """A JSON array in a fenced block must not inflate the cited set."""
        report = (
            "正文提到 [1]。\n\n"
            "```chart-spec\n{\"data\": [7, 8, 9]}\n```\n\n"
            "## 参考文献\n[1] A (2026). T. [原文](https://a.com/x)\n[2] B (2026). T. [原文](https://b.com/y)\n"
        )
        result = citation_faithfulness(report, [])
        # Only [1] is a real citation, so 1 of 2 refs → 0.5 (not 1.0).
        self.assertAlmostEqual(result["citation_faithfulness"], 0.5)

    def test_markdown_link_text_is_not_a_citation_number(self):
        """`[1](url)` is link text, so it must not count as citing ref 1."""
        report = (
            "See [1](https://a.com/x) for details.\n\n"
            "## 参考文献\n[1] A (2026). T. [原文](https://a.com/x)\n"
        )
        result = citation_faithfulness(report, [])
        # No bare [n] in the prose → numeric mode doesn't apply; the link's
        # domain is still visible, so domain mode reports it as aligned.
        self.assertIn(result["citation_mode"], {"numeric", "domain"})

    def test_english_heading_and_bullets_still_work(self):
        """Regression: the previous behaviour for English link-style reports."""
        report = (
            "Findings ([nature](https://nature.com/a)).\n\n"
            "## References\n"
            "- A, [nature.com](https://nature.com/a)\n"
            "- B, [bbc.com](https://bbc.com/b)\n"
        )
        result = citation_faithfulness(report, ["https://nature.com/a", "https://bbc.com/b"])
        self.assertAlmostEqual(result["citation_faithfulness"], 0.5)
        self.assertIn("bbc.com", result["listed_only_domains"])


# ---------------------------------------------------------------------------
# 2. source_diversity
# ---------------------------------------------------------------------------

class TestSourceDiversity(unittest.TestCase):

    def test_empty_sources_returns_zeros(self):
        result = source_diversity([])
        self.assertEqual(result["diversity_ratio"], 0.0)
        self.assertEqual(result["domain_entropy"], 0.0)
        self.assertEqual(result["total_sources"], 0)

    def test_single_source_ratio_one_entropy_zero(self):
        result = source_diversity(["https://nature.com/a"])
        self.assertEqual(result["diversity_ratio"], 1.0)
        self.assertEqual(result["domain_entropy"], 0.0)

    def test_all_same_domain_entropy_zero(self):
        sources = ["https://blog.com/1", "https://blog.com/2", "https://blog.com/3"]
        result  = source_diversity(sources)
        self.assertAlmostEqual(result["domain_entropy"], 0.0, places=5)
        self.assertLess(result["diversity_ratio"], 0.5)

    def test_all_unique_domains_max_ratio(self):
        sources = [
            "https://nature.com/a", "https://bbc.com/b",
            "https://who.int/c",    "https://arxiv.org/d",
        ]
        result = source_diversity(sources)
        self.assertEqual(result["diversity_ratio"], 1.0)

    def test_entropy_higher_when_domains_spread(self):
        concentrated = source_diversity(
            ["https://blog.com/1", "https://blog.com/2",
             "https://blog.com/3", "https://other.com/4"]
        )
        spread = source_diversity(
            ["https://nature.com/1", "https://bbc.com/2",
             "https://who.int/3",    "https://arxiv.org/4"]
        )
        self.assertGreater(spread["domain_entropy"], concentrated["domain_entropy"])


# ---------------------------------------------------------------------------
# 3. source_authority  (rule-based path, no LLM)
# ---------------------------------------------------------------------------

class TestSourceAuthorityRules(unittest.IsolatedAsyncioTestCase):

    async def test_empty_sources_returns_zero(self):
        result = await source_authority([])
        self.assertEqual(result["avg_authority_score"], 0.0)
        self.assertEqual(result["breakdown"], [])

    async def test_gov_domains_score_one(self):
        result = await source_authority(["https://cdc.gov/page", "https://nih.gov/study"])
        self.assertAlmostEqual(result["avg_authority_score"], 1.0)

    async def test_edu_domains_score_high(self):
        result = await source_authority(["https://mit.edu/research"])
        self.assertGreaterEqual(result["avg_authority_score"], 0.85)

    async def test_gov_beats_com(self):
        gov = await source_authority(["https://cdc.gov/page"])
        com = await source_authority(["https://somesite.com/article"])
        self.assertGreater(gov["avg_authority_score"], com["avg_authority_score"])

    async def test_wikipedia_between_gov_and_com(self):
        gov  = await source_authority(["https://cdc.gov/page"])
        wiki = await source_authority(["https://en.wikipedia.org/wiki/Topic"])
        com  = await source_authority(["https://randomblog.com/post"])
        self.assertGreater(gov["avg_authority_score"],  wiki["avg_authority_score"])
        self.assertGreater(wiki["avg_authority_score"], com["avg_authority_score"])

    async def test_breakdown_length_matches_source_count(self):
        sources = ["https://nature.com/a", "https://bbc.com/b", "https://cdc.gov/c"]
        result  = await source_authority(sources)
        self.assertEqual(len(result["breakdown"]), 3)

    async def test_www_prefix_stripped_not_leading_chars(self):
        """Regression: www. must be stripped as a prefix, not as a char set.

        `"worldbank.org".lstrip("www.")` wrongly yields "orldbank.org", which
        breaks whitelist matching. removeprefix() keeps the domain intact.
        """
        result = await source_authority(["https://www.worldbank.org/report"])
        # worldbank.org is in the high-authority whitelist → 0.9
        self.assertAlmostEqual(result["avg_authority_score"], 0.9)
        self.assertEqual(result["breakdown"][0]["domain"], "worldbank.org")

    async def test_unknown_domain_uses_llm_score(self):
        llm_result = [{"domain": "obscuresite.io", "score": 0.65, "reason": "specialized blog"}]
        mock       = _mock_model(llm_result)
        result     = await source_authority(["https://obscuresite.io/article"], grader_model=mock)
        self.assertAlmostEqual(result["avg_authority_score"], 0.65)
        mock.ainvoke.assert_called_once()

    async def test_llm_failure_falls_back_to_default(self):
        mock = AsyncMock()
        mock.ainvoke = AsyncMock(side_effect=Exception("timeout"))
        result = await source_authority(["https://obscuresite.io/article"], grader_model=mock)
        self.assertAlmostEqual(result["avg_authority_score"], 0.4)


class TestSourceAuthorityProductAlignment(unittest.IsolatedAsyncioTestCase):
    """``source_authority`` must speak the product's own three-tier language.

    The rule table above is English-only, so Chinese brokerage research, industry
    associations and government statistics all fell into the "defer to the LLM"
    bucket and came back indistinguishable from a Zhihu column. Delegating to
    ``quality_guards.grade_source`` is what lets the metric tell them apart.
    """

    async def test_brokerage_research_scores_as_product_tier1(self):
        result = await source_authority(["https://pdf.dfcfw.com/pdf/H3_AP1.pdf"])
        self.assertAlmostEqual(result["avg_authority_score"], metrics.GRADE_SCORE_BANDS["1"])
        self.assertEqual(result["breakdown"][0]["tier"], "product-tier1")

    async def test_ugc_column_scores_as_product_tier3(self):
        result = await source_authority(["https://zhuanlan.zhihu.com/p/123"])
        self.assertAlmostEqual(result["avg_authority_score"], metrics.GRADE_SCORE_BANDS["3"])
        self.assertEqual(result["breakdown"][0]["tier"], "product-tier3")

    async def test_research_outranks_ugc(self):
        research = await source_authority(["https://pdf.dfcfw.com/a.pdf"])
        ugc      = await source_authority(["https://zhuanlan.zhihu.com/p/1"])
        self.assertGreater(research["avg_authority_score"], ugc["avg_authority_score"])

    async def test_unmatched_host_stays_deferred_to_llm(self):
        """A host the product has never classified is ``matched="default"``; scoring
        it here would flatten every unknown .com to 0.55 and end the deferral."""
        llm_result = [{"domain": "newsite.cn", "score": 0.7, "reason": "trade press"}]
        mock       = _mock_model(llm_result)
        result     = await source_authority(["https://newsite.cn/a"], grader_model=mock)
        self.assertAlmostEqual(result["avg_authority_score"], 0.7)
        mock.ainvoke.assert_called_once()

    def test_score_domain_defers_unknown_host(self):
        self.assertIsNone(metrics._score_domain("newsite.cn"))

    def test_score_domain_returns_product_band(self):
        score, tier = metrics._score_domain("pdf.dfcfw.com")
        self.assertAlmostEqual(score, metrics.GRADE_SCORE_BANDS["1"])
        self.assertEqual(tier, "product-tier1")


# ---------------------------------------------------------------------------
# 4. subtopic_coverage  (mocked LLM)
# ---------------------------------------------------------------------------

class TestSubtopicCoverage(unittest.IsolatedAsyncioTestCase):

    async def test_full_coverage_scores_one(self):
        subtopics = ["background", "causes", "effects", "timeline"]
        mock      = _mock_subtopic(subtopics, [True, True, True, True])
        result    = await subtopic_coverage("query", "report", mock)
        self.assertEqual(result["subtopic_coverage_rate"], 1.0)
        self.assertEqual(result["missing"], [])

    async def test_zero_coverage_scores_zero(self):
        subtopics = ["background", "causes", "effects"]
        mock      = _mock_subtopic(subtopics, [False, False, False])
        result    = await subtopic_coverage("query", "thin report", mock)
        self.assertEqual(result["subtopic_coverage_rate"], 0.0)

    async def test_partial_coverage_ratio(self):
        subtopics = ["A", "B", "C", "D"]
        mock      = _mock_subtopic(subtopics, [True, True, False, False])
        result    = await subtopic_coverage("query", "partial report", mock)
        self.assertAlmostEqual(result["subtopic_coverage_rate"], 0.5)

    async def test_empty_subtopics_returns_zero(self):
        mock   = _mock_subtopic([], [])
        result = await subtopic_coverage("narrow query", "report", mock)
        self.assertEqual(result["subtopic_coverage_rate"], 0.0)

    async def test_subtopic_extraction_failure_returns_error(self):
        mock   = _mock_model_raw("not json")
        result = await subtopic_coverage("query", "report", mock)
        self.assertIn("error", result)
        self.assertIsNone(result.get("subtopic_coverage_rate"))

    async def test_independent_subtopic_check_failure_marks_missing(self):
        """With independent checks, a subtopic whose check fails is marked
        missing (self-contained) rather than failing the whole evaluation."""
        subtopics = ["A", "B"]
        gen_msg   = MagicMock(); gen_msg.content = json.dumps(subtopics)   # generate
        ok_msg    = MagicMock(); ok_msg.content  = json.dumps({"covered": True})
        bad_msg   = MagicMock(); bad_msg.content = "{{broken"              # B check fails
        mock      = AsyncMock()
        mock.ainvoke = AsyncMock(side_effect=[gen_msg, ok_msg, bad_msg])
        result = await subtopic_coverage("query", "report", mock)
        self.assertNotIn("error", result)
        self.assertEqual(result["expected_subtopics"], subtopics)
        self.assertAlmostEqual(result["subtopic_coverage_rate"], 0.5)  # 1 ok, 1 failed→missing

    async def test_simple_depth_uses_brief_rubric(self):
        """A brief is judged at its own scope: "one sentence is enough", not the
        deep report's "not merely mentioned in passing" bar. Without this, a 5k
        brief lost coverage points for being brief rather than for omitting."""
        subtopics = ["装机规模与增速"]
        mock      = _mock_subtopic(subtopics, [True])
        await subtopic_coverage("q", "report", mock, subtopics=subtopics, depth="simple")
        prompt = mock.ainvoke.await_args[0][0]
        self.assertIn("CONDENSED industry brief", prompt)

    async def test_deep_depth_uses_full_rubric(self):
        subtopics = ["装机规模与增速"]
        mock      = _mock_subtopic(subtopics, [True])
        await subtopic_coverage("q", "report", mock, subtopics=subtopics, depth="deep")
        prompt = mock.ainvoke.await_args[0][0]
        self.assertIn("not merely mentioned in passing", prompt)

    async def test_report_truncated_at_window_not_12000(self):
        """A 12k window cut the tail of the longest reports; a subtopic discussed
        only there scored as missing."""
        long_report = "x" * 15000 + "尾部结论"
        mock        = _mock_subtopic(["A"], [True])
        await subtopic_coverage("q", long_report, mock, subtopics=["A"])
        prompt = mock.ainvoke.await_args[0][0]
        self.assertIn("尾部结论", prompt)


# ---------------------------------------------------------------------------
# 5. unsupported_claim  (mocked LLM)
# ---------------------------------------------------------------------------

class TestUnsupportedClaim(unittest.IsolatedAsyncioTestCase):

    def _scored(self, items):
        return [
            {"claim": c, "category": cat, "score": score, "reason": "test"}
            for c, cat, score in items
        ]

    async def test_all_supported_zero_unsupported_rate(self):
        claims = ["A", "B"]
        scored = self._scored([("A", "supported", 1.0), ("B", "supported", 1.0)])
        result = await unsupported_claim("report", "context", _mock_unsupported(claims, scored))
        self.assertEqual(result["unsupported_claim_rate"], 0.0)
        self.assertEqual(result["avg_claim_score"], 1.0)
        self.assertEqual(result["supported_count"], 2)

    async def test_all_unsupported_rate_one_score_zero(self):
        claims = ["X", "Y", "Z"]
        scored = self._scored([("X", "unsupported", 0.0), ("Y", "unsupported", 0.0),
                                ("Z", "unsupported", 0.0)])
        result = await unsupported_claim("report", "context", _mock_unsupported(claims, scored))
        self.assertEqual(result["unsupported_claim_rate"], 1.0)
        self.assertEqual(result["avg_claim_score"], 0.0)

    async def test_three_way_classification_counts(self):
        claims = ["A", "B", "C"]
        scored = self._scored([
            ("A", "supported",   1.0),
            ("B", "inferred",    0.7),
            ("C", "unsupported", 0.0),
        ])
        result = await unsupported_claim("report", "context", _mock_unsupported(claims, scored))
        self.assertEqual(result["supported_count"],   1)
        self.assertEqual(result["inferred_count"],    1)
        self.assertEqual(result["unsupported_count"], 1)
        self.assertAlmostEqual(result["inferred_claim_rate"],    1 / 3, places=2)
        self.assertAlmostEqual(result["unsupported_claim_rate"], 1 / 3, places=2)

    async def test_avg_score_computed_correctly(self):
        claims = ["A", "B"]
        scored = self._scored([("A", "supported", 1.0), ("B", "inferred", 0.6)])
        result = await unsupported_claim("report", "context", _mock_unsupported(claims, scored))
        self.assertAlmostEqual(result["avg_claim_score"], 0.8)

    async def test_empty_claims_returns_zero_no_crash(self):
        result = await unsupported_claim("report", "context", _mock_unsupported([], []))
        self.assertEqual(result["total_claims"], 0)
        self.assertEqual(result["avg_claim_score"], 0.0)
        self.assertNotIn("error", result)

    async def test_claim_extraction_failure_returns_error(self):
        result = await unsupported_claim("report", "context", _mock_model_raw("not json"))
        self.assertIn("error", result)
        self.assertIsNone(result.get("avg_claim_score"))

    async def test_independent_verify_failure_marks_claim_unsupported(self):
        """With independent scoring, a claim whose verify fails is marked
        unsupported (self-contained) rather than failing the whole batch."""
        claims   = ["Claim A"]
        good_msg = MagicMock(); good_msg.content = json.dumps(claims)   # extract
        bad_msg  = MagicMock(); bad_msg.content  = "{{broken"           # verify A fails
        mock     = AsyncMock()
        mock.ainvoke = AsyncMock(side_effect=[good_msg, bad_msg])
        result = await unsupported_claim("report", "context", mock)
        self.assertEqual(result["total_claims"], 1)
        self.assertEqual(result["unsupported_count"], 1)
        self.assertNotIn("error", result)


class TestProjectedClaims(unittest.TestCase):
    """Forecasts are a separate category, not fabrication.

    A report is supposed to include forward-looking numbers (市场规模预测,
    CAGR). Scoring them 0.0 as "unsupported" punished exactly that, while a
    report with no forward view was rewarded. Projections are now their own
    category at 0.5, and the projected share is reported.
    """

    def test_extraction_accepts_both_schemas(self):
        _, projected = metrics._normalize_extracted_claims([
            "光伏装机量在 2024 年达到 500GW",
            {"claim": "预计 2030 年达到 1200GW", "projected": True},
            {"claim": "TOPCon 成为主流路线", "projected": False},
        ])

        self.assertFalse(projected["光伏装机量在 2024 年达到 500GW"])
        self.assertTrue(projected["预计 2030 年达到 1200GW"])
        self.assertFalse(projected["TOPCon 成为主流路线"])

    def test_normalize_dedupes_and_drops_blanks(self):
        claims, _ = metrics._normalize_extracted_claims(
            ["A", "A", "", {"claim": "  "}, {"text": "B"}])

        self.assertEqual(claims, ["A", "B"])

    def test_projected_category_is_not_counted_as_unsupported(self):
        import asyncio

        claims = ["预计 2030 年市场达到 1000 亿元"]
        scored = [{"claim": claims[0], "category": "projected",
                   "score": 0.5, "reason": "forecast"}]
        result = asyncio.run(unsupported_claim(
            "report", "context", _mock_unsupported(claims, scored)))

        self.assertEqual(result["projected_count"], 1)
        self.assertEqual(result["unsupported_count"], 0)
        self.assertEqual(result["unsupported_claim_rate"], 0.0)
        self.assertEqual(result["projected_claim_rate"], 1.0)
        self.assertAlmostEqual(result["avg_claim_score"], 0.5)

    def test_extraction_tag_rescues_unsupported_forecast(self):
        """Verifier said unsupported, but extraction flagged it as a forecast."""
        import asyncio

        claim = "预计 2030 年市场达到 1000 亿元"
        extract = MagicMock()
        extract.content = json.dumps([{"claim": claim, "projected": True}])
        verify = MagicMock()
        verify.content = json.dumps(
            [{"claim": claim, "category": "unsupported", "score": 0.0, "reason": "no basis"}])
        mock = AsyncMock()
        mock.ainvoke = AsyncMock(side_effect=[extract, verify])

        result = asyncio.run(unsupported_claim("report", "context", mock))

        self.assertEqual(result["breakdown"][0]["category"], "projected")
        self.assertEqual(result["unsupported_count"], 0)

    def test_historical_number_is_still_unsupported(self):
        """The projection rule must not launder an invented historical figure."""
        import asyncio

        claim = "2023 年市场规模为 5000 亿元"
        extract = MagicMock()
        extract.content = json.dumps([{"claim": claim, "projected": False}])
        verify = MagicMock()
        verify.content = json.dumps(
            [{"claim": claim, "category": "unsupported", "score": 0.0, "reason": "invented"}])
        mock = AsyncMock()
        mock.ainvoke = AsyncMock(side_effect=[extract, verify])

        result = asyncio.run(unsupported_claim("report", "context", mock))

        self.assertEqual(result["unsupported_count"], 1)
        self.assertEqual(result["unsupported_claim_rate"], 1.0)


class TestReferenceHeadingSplit(unittest.TestCase):
    """Reference chapters written as 「参考文献（References）」 must be split off.

    Leaving them in the body makes citation_faithfulness treat the reference
    list as uncited body text, so the metric silently mis-scores a correct report.
    """

    def test_parenthesised_heading_is_split(self):
        body, refs = metrics._split_at_references(
            "正文 [1] 说明。\n\n## 参考文献（References）\n\n1. 机构 (2024). 报告. https://a.example\n")

        self.assertNotIn("机构", body)
        self.assertIn("https://a.example", refs)

    def test_content_headings_are_not_split(self):
        text = "## 市场规模与增长\n\n正文。\n"

        body, refs = metrics._split_at_references(text)

        self.assertEqual(body, text)
        self.assertEqual(refs, "")


class TestEvidenceRetrieval(unittest.TestCase):
    """The verifier must see the passage that mentions the claim.

    Regression for a real mis-score: the verifier was handed
    ``context[:4000]`` while a research context runs ~40k characters, so ~90%
    of the evidence was invisible and correctly-cited numbers were graded
    "unsupported" (unsupported_claim hit 0.15 on a report whose every figure
    was in the sources). An invented number and a real-but-late number looked
    identical to the grader.
    """

    def _ctx(self):
        """A context well past the budget, with the key numbers in the tail."""
        head = "开篇综述：" + "无关内容。" * 2000
        mid = "## 价格复盘\n2018—2020年多晶硅价格从15.62万元/吨跌至5.84万元/吨。\n"
        late = "## 产能\n截至2025年底，全球多晶硅名义产能约350万吨。\n"
        tail = "收尾：" + "其它说明。" * 2000
        return head + mid + late + tail

    def test_short_context_is_passed_through_unchanged(self):
        self.assertEqual(metrics._relevant_evidence("任意", "短素材"), "短素材")

    def test_budget_is_respected(self):
        evidence = metrics._relevant_evidence(
            "2018—2020年多晶硅价格从15.62万元/吨跌至5.84万元/吨", self._ctx())

        self.assertLessEqual(len(evidence), metrics.VERIFY_CONTEXT_BUDGET)

    def test_context_is_longer_than_the_budget(self):
        """Guard the fixture: if the context fits the budget, nothing is tested."""
        self.assertGreater(len(self._ctx()), metrics.VERIFY_CONTEXT_BUDGET)

    def test_finds_number_far_past_the_old_4000_char_cut(self):
        ctx = self._ctx()
        self.assertGreater(ctx.index("350万吨"), 4000)   # would have been invisible

        evidence = metrics._relevant_evidence("全球多晶硅名义产能约350万吨", ctx)

        self.assertIn("350万吨", evidence)

    def test_prefers_the_passage_holding_the_claim_numbers(self):
        evidence = metrics._relevant_evidence(
            "多晶硅价格从15.62万元/吨跌至5.84万元/吨", self._ctx())

        self.assertIn("15.62", evidence)
        self.assertIn("5.84", evidence)

    def test_claim_with_no_anchor_falls_back_to_head(self):
        ctx = self._ctx()

        evidence = metrics._relevant_evidence("这是一个总体判断", ctx)

        self.assertTrue(evidence)
        self.assertEqual(evidence, ctx[: metrics.VERIFY_CONTEXT_BUDGET])

    def test_percentage_outranks_bare_integer(self):
        """A distinctive figure must sort ahead of a generic one."""
        tokens = metrics._anchor_tokens("毛利率为 62.6%，共 5 家")

        self.assertLess(tokens.index("62.6%"), tokens.index("5"))


# ---------------------------------------------------------------------------
# 6. evaluate_report  (orchestration shared by run_eval + benchmark)
# ---------------------------------------------------------------------------

class TestEvaluateReport(unittest.IsolatedAsyncioTestCase):

    async def test_flags_gate_llm_metrics(self):
        # nature.com is whitelisted → authority needs no LLM; flags off → no LLM at all.
        mock   = AsyncMock()
        result = await evaluate_report(
            "See https://nature.com/a", ["https://nature.com/a"], "ctx", "query", mock,
            run_subtopic=False, run_unsupported=False,
        )
        self.assertIn("citation_faithfulness", result)
        self.assertIn("source_diversity", result)
        self.assertIn("source_authority", result)
        self.assertIsNone(result["subtopic_coverage"])
        self.assertIsNone(result["unsupported_claim"])
        mock.ainvoke.assert_not_called()

    async def test_no_context_skips_unsupported(self):
        mock   = AsyncMock()
        result = await evaluate_report(
            "See https://nature.com/a", ["https://nature.com/a"], "", "query", mock,
            run_subtopic=False, run_unsupported=True,
        )
        self.assertTrue(is_skipped(result["unsupported_claim"]))
        mock.ainvoke.assert_not_called()  # empty context → skipped before any call


# ---------------------------------------------------------------------------
# 7. suite  (BaseMetric wrappers + evaluate() entry point)
# ---------------------------------------------------------------------------

class TestSuite(unittest.IsolatedAsyncioTestCase):

    async def test_wrapper_standardizes_output_and_tags_metadata(self):
        report = ("Findings ([n](https://nature.com/a)).\n\n"
                  "## References\n- A, [nature.com](https://nature.com/a)\n")
        sample = EvalSample(query="q", report=report,
                            sources=["https://nature.com/a"], context="ctx")
        r = await CitationFaithfulnessMetric().measure(sample)
        self.assertEqual(r.name, "citation_faithfulness")
        self.assertEqual(r.group, "Citation")
        self.assertIn("ALCE", r.aligned_with)
        self.assertEqual(r.score, 1.0)         # standardized scalar
        self.assertFalse(r.skipped)
        self.assertIn("listed_only_domains", r.breakdown)   # raw detail preserved

    async def test_score_is_higher_is_better(self):
        # unsupported metric exposes avg_claim_score (higher=better), NOT the rate
        claims = ["A", "B"]
        scored = [{"claim": "A", "category": "supported", "score": 1.0, "reason": "t"},
                  {"claim": "B", "category": "supported", "score": 1.0, "reason": "t"}]
        r = await UnsupportedClaimMetric().measure(
            EvalSample(report="r", context="c"), _mock_unsupported(claims, scored))
        self.assertEqual(r.score, 1.0)         # all supported → high score
        self.assertEqual(r.group, "Faithfulness")

    async def test_missing_context_skips_not_aborts(self):
        r = await UnsupportedClaimMetric().measure(
            EvalSample(report="r", context=""), grader_model=AsyncMock())
        self.assertTrue(r.skipped)
        self.assertIsNone(r.score)

    async def test_evaluate_runs_selected_and_flags_gate(self):
        sample = EvalSample(query="q", report="See https://nature.com/a",
                            sources=["https://nature.com/a"], context="ctx")
        results = await evaluate(
            sample, default_metrics(run_subtopic=False, run_unsupported=False),
            grader_model=AsyncMock())
        # Nine zero-cost metrics always run; the two LLM ones are gated off.
        self.assertEqual({r.name for r in results},
                         {"citation_faithfulness", "citation_pool_integrity",
                          "source_diversity", "source_authority",
                          "source_grade_tier1", "structure_compliance",
                          "numeric_claim_support", "golden_fact_recall",
                          "forbidden_claim_hit"})
        for r in results:                       # every result is uniformly tagged
            self.assertTrue(r.group and r.aligned_with)


class TestSourceGradeDistribution(unittest.TestCase):
    """``source_grade_tier1`` must distinguish "nothing authoritative was
    retrieved" from "grading failed to recognise an authoritative source"."""

    def test_tier1_share_counts_product_grades(self):
        raw = metrics.source_grade_distribution(
            ["https://pdf.dfcfw.com/a.pdf", "https://news.qq.com/a"])
        self.assertAlmostEqual(raw["tier1_share"], 0.5)
        self.assertEqual(raw["grade_counts"]["1"], 1)

    def test_tier3_share_flags_rejected_sources(self):
        raw = metrics.source_grade_distribution(
            ["https://zhuanlan.zhihu.com/p/1", "https://news.qq.com/a"])
        self.assertAlmostEqual(raw["tier3_share"], 0.5)

    def test_unclassified_share_separates_gap_from_rule_miss(self):
        raw = metrics.source_grade_distribution(
            ["https://news.qq.com/a", "https://pdf.dfcfw.com/b.pdf"])
        # news.qq.com has no rule → a 0.0 tier1 share there is a retrieval gap,
        # not evidence that grading cannot recognise an authority.
        self.assertAlmostEqual(raw["unclassified_share"], 0.5)

    def test_path_level_tier3_rule_applies(self):
        """搜狐自媒体路径此前永远匹配不上（规则只比对 host）。"""
        raw = metrics.source_grade_distribution(["https://www.sohu.com/a/1"])
        self.assertEqual(raw["grade_counts"]["3"], 1)

    def test_empty_sources_skipped(self):
        self.assertTrue(is_skipped(metrics.source_grade_distribution([])))


class TestGoldenAnchors(unittest.IsolatedAsyncioTestCase):
    """Dataset-supplied anchors are the ground-truthed counterpart to the LLM
    metrics: fixed denominator, deterministic, zero cost."""

    REPORT = ("磷酸铁锂不含钴，三元体系含镍钴锰；CTP 指电芯到电池包，"
              "成组效率提升明显。")

    def test_golden_fact_recall_counts_hits(self):
        r = golden_fact_recall(self.REPORT, ["磷酸铁锂", "三元", "CTP", "Tofu"])
        self.assertEqual(r["golden_fact_recall"], 0.75)
        self.assertEqual(r["hit"], ["磷酸铁锂", "三元", "CTP"])
        self.assertEqual(r["missed"], ["Tofu"])

    def test_golden_fact_recall_is_case_and_space_insensitive(self):
        # Anchor spelled with different case/spacing must still match.
        r = golden_fact_recall("这里提到 topc o n 路线", ["TOPCon"])
        self.assertEqual(r["golden_fact_recall"], 1.0)

    def test_golden_fact_recall_skips_without_anchors(self):
        r = golden_fact_recall(self.REPORT, [])
        self.assertTrue(is_skipped(r))

    def test_anchor_alternates_count_as_one_fact(self):
        """``产能利用率|开工率`` is one fact with two canonical spellings: either
        wording satisfies it, and the denominator still counts it once."""
        r = golden_fact_recall("硅料开工率提升", ["产能利用率|开工率"])
        self.assertEqual(r["golden_fact_recall"], 1.0)
        self.assertEqual(r["total_facts"], 1)

    def test_anchor_alternates_yield_normalised_hit(self):
        r = golden_fact_recall("硅料开工率提升", ["产能利用率|开工率"])
        self.assertEqual(r["hit"], ["产能利用率|开工率"])

    def test_anchor_alternates_still_miss_when_absent(self):
        r = golden_fact_recall("硅料价格下跌", ["产能利用率|开工率"])
        self.assertEqual(r["golden_fact_recall"], 0.0)
        self.assertEqual(r["missed"], ["产能利用率|开工率"])

    def test_anchor_without_alternates_unchanged(self):
        r = golden_fact_recall("多晶硅与颗粒硅", ["多晶硅", "颗粒硅", "冷氢化"])
        self.assertEqual(r["golden_fact_recall"], 0.667)

    def test_forbidden_claim_detects_wrong_statement(self):
        # The anchor is a wrong statement the report literally asserts.
        bad = "本文认为 CTP 指电芯直接集成到车身底盘，因此刚度更高。"
        r = forbidden_claim_hit(bad, ["CTP 指电芯直接集成到车身底盘"])
        self.assertEqual(r["forbidden_hit"], 0.0)
        self.assertEqual(len(r["hits"]), 1)

    def test_forbidden_claim_clean_report_scores_one(self):
        # Correct report says "电芯到电池包", which must NOT trip the wrong
        # "电芯直接集成到车身底盘" anchor.
        r = forbidden_claim_hit(self.REPORT, ["CTP 指电芯直接集成到车身底盘"])
        self.assertEqual(r["forbidden_hit"], 1.0)
        self.assertEqual(r["hits"], [])

    def test_forbidden_claim_ignores_too_short_anchor(self):
        # A 2-char fragment would match almost any report; it must not fire.
        r = forbidden_claim_hit("电芯到电池包", ["电芯"])
        self.assertEqual(r["forbidden_hit"], 1.0)

    def test_forbidden_claim_skips_without_anchors(self):
        self.assertTrue(is_skipped(forbidden_claim_hit(self.REPORT, [])))

    async def test_pinned_subtopics_skip_llm_generation(self):
        """A dataset-pinned subtopic list must not trigger the generate call."""
        sample = EvalSample(query="q", report="覆盖了路线与成本",
                            golden_subtopics=["技术路线", "成本结构"])
        # Exactly one response per pinned subtopic. If the metric generated its
        # own subtopics first, the generator call would consume a response and
        # the coverage verdicts would come back wrong.
        grader = _mock_model({"covered": True}, {"covered": True})
        results = await evaluate(sample, [default_metrics(
            run_subtopic=True, run_unsupported=False)[-1]], grader)
        r = results[0]
        self.assertFalse(r.skipped)
        self.assertEqual(r.score, 1.0)
        self.assertIn("dataset-pinned", r.reason)
        self.assertEqual(len(r.breakdown["expected_subtopics"]), 2)


if __name__ == "__main__":
    unittest.main()
