"""
Metric suite — concrete BaseMetric implementations + the evaluate() entry point.
--------------------------------------------------------------------------------
Each class is a thin wrapper over a function in metrics.py, standardizing I/O
into a MetricResult (score is always higher = better; raw detail kept in
`breakdown`). Keeping the raw functions separate means the existing unit tests
and perturbation checks remain valid — this layer only standardizes structure
and attaches the concept-alignment metadata (group / aligned_with).

Concept ontology (see quality_eval/README.md):
    Faithfulness      → unsupported_claim, numeric_claim_support, forbidden_claim_hit
    Answer Relevancy  → subtopic_coverage, golden_fact_recall
    Source Quality    → source_authority, diversity, source_grade_tier1
    Citation          → citation_faithfulness, citation_pool_integrity
    Report Compliance → structure_compliance        (product's own report schema)

The `*_product` metrics (structure_compliance, citation_pool_integrity,
numeric_claim_support, source_grade_tier1) delegate to backend code, so the
eval scores the report by the same rules the pipeline enforces at runtime.
They cost zero LLM calls.

The `golden_*` metrics read anchors from the dataset row instead of asking an
LLM, which keeps the denominator stable across runs.
"""

from __future__ import annotations

from evals.quality_eval import metrics as m
from evals.quality_eval.base import BaseMetric, EvalSample, MetricResult, Group


# ---------------------------------------------------------------------------
# Citation  (aligns ALCE citation precision — structural)
# ---------------------------------------------------------------------------

class CitationFaithfulnessMetric(BaseMetric):
    name         = "citation_faithfulness"
    group        = Group.CITATION
    aligned_with = "ALCE citation precision (structural)"
    needs_llm    = False

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw   = m.citation_faithfulness(sample.report, sample.sources, context=sample.context)
        score = raw.get("citation_faithfulness")
        listed_only = raw.get("listed_only_domains") or []
        total       = raw.get("listed_ref_count") or 0
        mode        = raw.get("citation_mode", "domain")
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=score,
            reason=("no references section to compare against" if score is None
                    else f"{len(listed_only)} of {total} listed refs never cited "
                         f"({mode} citations)"),
            breakdown=raw,
        )


# ---------------------------------------------------------------------------
# Source Quality  (autonomous-agent extension)
# ---------------------------------------------------------------------------

class SourceDiversityMetric(BaseMetric):
    name         = "source_diversity"
    group        = Group.SOURCE_QUALITY
    aligned_with = "extension (autonomous agent)"
    needs_llm    = False

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw = m.source_diversity(sample.sources)
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=raw["diversity_ratio"],
            reason=f"{raw['unique_domains']}/{raw['total_sources']} unique domains, entropy={raw['domain_entropy']}",
            breakdown=raw,
        )


class SourceAuthorityMetric(BaseMetric):
    name         = "source_authority"
    group        = Group.SOURCE_QUALITY
    aligned_with = "extension (autonomous agent)"
    needs_llm    = True   # optional: falls back to the rule table without a grader

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw = await m.source_authority(sample.sources, grader_model=grader_model)
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=raw["avg_authority_score"],
            reason=f"avg authority over {len(raw['breakdown'])} domains",
            breakdown=raw,
        )


# ---------------------------------------------------------------------------
# Answer Relevancy  (aligns RAGAS answer relevancy — impl measures completeness)
# ---------------------------------------------------------------------------

class SubtopicCoverageMetric(BaseMetric):
    name         = "subtopic_coverage"
    group        = Group.ANSWER_RELEVANCY
    aligned_with = "RAGAS answer relevancy (measures completeness)"
    needs_llm    = True

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        # A dataset row may pin the expected subtopics. Using them keeps the
        # denominator fixed across runs; without them the metric generates a
        # fresh set per call and two runs are not comparable.
        preset = sample.golden_subtopics or None
        raw   = await m.subtopic_coverage(sample.query, sample.report, grader_model,
                                          subtopics=preset, depth=sample.depth)
        score = raw.get("subtopic_coverage_rate")
        if score is None:
            return MetricResult.skip(self, raw.get("error", "coverage unavailable"))
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=score,
            reason=f"{len(raw['covered'])}/{len(raw['expected_subtopics'])} subtopics covered"
                   + (" (dataset-pinned)" if preset else " (LLM-generated)"),
            breakdown=raw,
        )


# ---------------------------------------------------------------------------
# Faithfulness  (aligns RAGAS Faithfulness)
# ---------------------------------------------------------------------------

class UnsupportedClaimMetric(BaseMetric):
    name         = "unsupported_claim"
    group        = Group.FAITHFULNESS
    aligned_with = "RAGAS Faithfulness"
    needs_llm    = True

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        if not sample.context:
            return MetricResult.skip(self, "no source context available")
        raw   = await m.unsupported_claim(sample.report, sample.context, grader_model)
        score = raw.get("avg_claim_score")
        if score is None:
            return MetricResult.skip(self, raw.get("error", "scoring failed"))
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=score,   # higher = more faithful; unsupported_rate is in breakdown
            reason=f"{raw['unsupported_count']}/{raw['total_claims']} claims unsupported",
            breakdown=raw,
        )


# ---------------------------------------------------------------------------
# Report Compliance  (the product's own rules — zero LLM cost)
# ---------------------------------------------------------------------------

class StructureComplianceMetric(BaseMetric):
    name         = "structure_compliance"
    group        = Group.REPORT_COMPLIANCE
    aligned_with = "backend.report_spec.check_report (product rule)"
    needs_llm    = False

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw   = m.structure_compliance(sample.report, depth=sample.depth)
        score = raw.get("invariant_rate")
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=score,
            reason=(f"invariants ok" if raw.get("structure_ok")
                    else f"missing: {', '.join(raw.get('missing') or [])}"),
            breakdown=raw,
        )


class CitationPoolIntegrityMetric(BaseMetric):
    name         = "citation_pool_integrity"
    group        = Group.CITATION
    aligned_with = "quality_guards.validate_citations (product rule)"
    needs_llm    = False

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw   = m.citation_pool_integrity(sample.report, sample.sources)
        score = raw.get("citation_integrity")
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=score,
            reason=(f"{raw.get('fatal_count')} fatal / {raw.get('fixable_count')} fixable "
                    f"of {raw.get('total_refs')} refs"),
            breakdown=raw,
        )


class NumericClaimSupportMetric(BaseMetric):
    name         = "numeric_claim_support"
    group        = Group.FAITHFULNESS
    aligned_with = "quality_guards.verify_numeric_claims (product rule)"
    needs_llm    = False

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw = m.numeric_claim_support(sample.report, sample.context)
        if m.is_skipped(raw):
            return MetricResult.skip(self, raw.get("reason", "unavailable"))
        score = raw.get("numeric_support")
        if score is None:
            return MetricResult.skip(self, "no scoreable numeric claims")
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=score,
            reason=(f"{raw['supported_count']} supported / {raw['partial_count']} partial / "
                    f"{raw['insufficient_count']} unsupported of {raw['checked_claims']}"),
            breakdown=raw,
        )


class SourceGradeDistributionMetric(BaseMetric):
    name         = "source_grade_tier1"
    group        = Group.SOURCE_QUALITY
    aligned_with = "quality_guards.grade_source (product rule)"
    needs_llm    = False

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw = m.source_grade_distribution(sample.sources)
        if m.is_skipped(raw):
            return MetricResult.skip(self, raw.get("reason", "unavailable"))
        counts = raw.get("grade_counts") or {}
        unclassified = raw.get("unclassified_share") or 0.0
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=raw.get("tier1_share"),
            reason=(f"tier1={counts.get('1', 0)} tier2={counts.get('2', 0)} "
                    f"tier3={counts.get('3', 0)} of {raw.get('total_sources')}"
                    + (f"; {unclassified:.0%} hosts have no rule (0.0 here means the "
                       f"retriever surfaced none, not that grading missed them)"
                       if unclassified else "")),
            breakdown=raw,
        )


# ---------------------------------------------------------------------------
# Golden Anchors  (dataset-supplied ground truth, zero LLM cost)
# ---------------------------------------------------------------------------

class GoldenFactRecallMetric(BaseMetric):
    name         = "golden_fact_recall"
    group        = Group.ANSWER_RELEVANCY
    aligned_with = "dataset ground truth (fixed anchors)"
    needs_llm    = False

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw = m.golden_fact_recall(sample.report, sample.golden_facts)
        if m.is_skipped(raw):
            return MetricResult.skip(self, raw.get("reason", "no anchors"))
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=raw.get("golden_fact_recall"),
            reason=f"hit {len(raw['hit'])}/{raw['total_facts']} anchors"
                   + (f"; missed: {', '.join(raw['missed'][:4])}" if raw["missed"] else ""),
            breakdown=raw,
        )


class ForbiddenClaimMetric(BaseMetric):
    name         = "forbidden_claim_hit"
    group        = Group.FAITHFULNESS
    aligned_with = "dataset ground truth (negative anchors)"
    needs_llm    = False

    async def measure(self, sample: EvalSample, grader_model=None) -> MetricResult:
        raw = m.forbidden_claim_hit(sample.report, sample.forbidden_claims)
        if m.is_skipped(raw):
            return MetricResult.skip(self, raw.get("reason", "no anchors"))
        hits = raw.get("hits") or []
        return MetricResult(
            name=self.name, group=self.group, aligned_with=self.aligned_with,
            score=raw.get("forbidden_hit"),
            reason=("clean" if not hits else f"matched {len(hits)}: {hits[0][:60]}"),
            breakdown=raw,
        )


# ---------------------------------------------------------------------------
# Registry + entry point
# ---------------------------------------------------------------------------

def default_metrics(run_subtopic: bool = True, run_unsupported: bool = True) -> list[BaseMetric]:
    """Zero-cost metrics always; the two LLM metrics gated by flags (ordered cheap→expensive)."""
    suite: list[BaseMetric] = [
        CitationFaithfulnessMetric(),
        CitationPoolIntegrityMetric(),
        SourceDiversityMetric(),
        SourceAuthorityMetric(),
        SourceGradeDistributionMetric(),
        StructureComplianceMetric(),
        NumericClaimSupportMetric(),
        GoldenFactRecallMetric(),
        ForbiddenClaimMetric(),
    ]
    if run_subtopic:
        suite.append(SubtopicCoverageMetric())
    if run_unsupported:
        suite.append(UnsupportedClaimMetric())
    return suite


async def evaluate(sample: EvalSample, metrics: list[BaseMetric], grader_model=None) -> list[MetricResult]:
    """Run each metric on the sample. A metric failure becomes a skipped
    MetricResult rather than aborting the whole evaluation (DeepEval-style)."""
    results: list[MetricResult] = []
    for metric in metrics:
        try:
            results.append(await metric.measure(sample, grader_model))
        except Exception as e:
            results.append(MetricResult.skip(metric, f"{type(e).__name__}: {e}"))
    return results
