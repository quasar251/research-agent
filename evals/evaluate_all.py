"""One-shot evaluation: run a query once, return every metric.

The per-suite runners each re-run the researcher and re-format the same output.
``evaluate_all`` runs the query a single time and feeds that one report / source
list / context into every metric:

    quality_eval         citation_faithfulness, citation_pool_integrity,
                         source_diversity, source_authority, source_grade_tier1,
                         structure_compliance, numeric_claim_support,
                         subtopic_coverage, unsupported_claim
    hallucination_eval   hallucination (needs ``judges``)
    simple_evals         simpleqa_grade (only when a ground-truth answer is given)

The last four quality metrics delegate to ``backend/`` (``report_spec``,
``quality_guards``), so a report is scored by the same rules the pipeline
enforces at runtime, and they cost zero LLM calls.

Usage (CLI):

    python -m evals.evaluate_all --query "What caused the 1970s stagflation?"
    python -m evals.evaluate_all --query "..." --answer "..."     # adds SimpleQA
    python -m evals.evaluate_all --dataset industry --limit 3     # product-aligned set
    python -m evals.evaluate_all --dataset industry --depth simple
    python -m evals.evaluate_all --num_examples 3                 # random SimpleQA set

Each run saves ``logs/all_metrics_<ts>_n<N>.jsonl`` and a matching ``.txt``
report (aggregates + every query block); ``--no-save`` skips both.

Usage (library):

    from evals.evaluate_all import evaluate_all
    result = await evaluate_all("What caused the 1970s stagflation?")
    print(result.summary())
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from evals.grader import (
    configure_eval_speed,
    describe_grader,
    effective_speed,
    load_eval_env,
    make_grader_model,
)
from evals.quality_eval.base import EvalSample
from evals.quality_eval.suite import default_metrics, evaluate

LOGS_DIR = Path(__file__).parent / "logs"


def _grader_spend(grader_model) -> float:
    """Cumulative grader cost, or 0.0 for a model that does not track it.

    Unit tests pass bare AsyncMocks, which have *every* attribute — and
    ``float(MagicMock())`` is 1.0, not an error, so a truthiness check would
    invent a dollar of cost. Only a real number counts.
    """
    value = getattr(grader_model, "cost", None)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return 0.0

# Quality metrics always returned in this order, even when gated off.
QUALITY_NAMES = [
    "citation_faithfulness",
    "citation_pool_integrity",
    "source_diversity",
    "source_authority",
    "source_grade_tier1",
    "structure_compliance",
    "numeric_claim_support",
    "golden_fact_recall",
    "forbidden_claim_hit",
    "subtopic_coverage",
    "unsupported_claim",
]

# Metrics that come from the product's own ruleset (backend/), not a reimplementation.
PRODUCT_METRICS = {
    "citation_pool_integrity", "source_grade_tier1",
    "structure_compliance", "numeric_claim_support",
}


@dataclass
class AllMetricsResult:
    """Every metric for a single query, plus the run's cost and timing."""

    query: str
    answer: str | None = None
    depth: str = "deep"
    metrics: dict = field(default_factory=dict)
    latency_seconds: float = 0.0
    research_seconds: float = 0.0
    report_seconds: float = 0.0
    cost: float = 0.0
    grader_cost: float = 0.0
    source_count: int = 0
    report_length: int = 0
    context_length: int = 0
    error: str | None = None

    @property
    def scores(self) -> dict[str, float | None]:
        """Flat ``{metric: score}`` view (higher = better; None when skipped)."""
        if "quality" in self.metrics:
            return {name: r.get("score") for name, r in self.metrics["quality"].items()}
        return {}

    def summary(self) -> str:
        """Human-readable one-query block."""
        if self.error:
            return f">> {self.query}\n   [ERROR] {self.error}"

        lines = [f">> {self.query}   [{self.depth}]"]
        quality = self.metrics.get("quality") or {}
        for name in QUALITY_NAMES:
            entry = quality.get(name) or {}
            if entry.get("skipped"):
                lines.append(f"   {name:24} SKIPPED ({entry.get('reason', '')})")
            else:
                reason = entry.get("reason", "")
                lines.append(f"   {name:24} {entry.get('score')}  ({reason})")

        hall = self.metrics.get("hallucination")
        if isinstance(hall, dict) and not hall.get("skipped"):
            verdict = "YES" if hall.get("is_hallucination") else "NO"
            lines.append(f"   {'hallucination':24} {verdict}")
        elif hall is not None:
            lines.append(f"   {'hallucination':24} SKIPPED ({hall.get('reason', '')})")

        if self.metrics.get("simpleqa"):
            sqa = self.metrics["simpleqa"]
            lines.append(f"   {'simpleqa_grade':24} {sqa.get('grade')}")

        lines.append(f"   latency={self.latency_seconds}s  cost=${self.cost:.4f}  "
                     f"sources={self.source_count}")
        if self.grader_cost:
            lines.append(f"   cost split: research=${self.cost - self.grader_cost:.4f}  "
                         f"grading=${self.grader_cost:.4f}")
        if self.research_seconds or self.report_seconds:
            lines.append(f"   timing: research={self.research_seconds}s  "
                         f"report={self.report_seconds}s")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "answer": self.answer,
            "depth": self.depth,
            "metrics": self.metrics,
            "scores": self.scores,
            "latency_seconds": self.latency_seconds,
            "research_seconds": self.research_seconds,
            "report_seconds": self.report_seconds,
            "cost": self.cost,
            "grader_cost": self.grader_cost,
            "source_count": self.source_count,
            "report_length": self.report_length,
            "context_length": self.context_length,
            "error": self.error,
        }


async def _run_researcher(
    query: str, depth: str = "deep"
) -> tuple[str, list, object, float, float, float, float, str]:
    """Run the researcher once.

    Returns ``(report, sources, context, cost, latency, research_s, report_s,
    depth)`` where the last two timings split the wall clock into the research
    phase (agent selection + search + scraping) and the report-writing phase.

    ``sources`` are dicts (``url``/``title``) so the pool-integrity and grading
    metrics get the same shape the product's ``quality_guards`` expect — passing
    bare URL strings made ``validate_citations`` unable to match the pool.

    ``depth``: the eval used to be hard-wired to deep reports, because
    ``Researcher.write_report()`` without a custom prompt goes through
    ``generate_report_prompt``, whose ``depth`` defaults to ``"deep"`` and is
    never overridden. The product instead passes ``spec_prompt_block(depth=...)``
    via ``custom_prompt`` (see ``backend/stages/runner.py:_outline_prompt``). For
    ``simple`` we now build the same block, so a brief-depth row is really
    brief; ``deep`` keeps the original prompt path so old baselines stay
    comparable.
    """
    from backend.agent import Researcher
    from backend.utils.enum import ReportSource, ReportType, Tone

    depth = (depth or "deep").lower()

    start = time.perf_counter()
    researcher = Researcher(
        query=query,
        report_type=ReportType.ResearchReport.value,
        report_format="markdown",
        report_source=ReportSource.Web.value,
        tone=Tone.Objective,
        verbose=False,
    )
    context = await researcher.conduct_research()
    after_research = time.perf_counter()

    custom_prompt = ""
    if depth != "deep":
        from backend.report_spec import spec_prompt_block

        custom_prompt = spec_prompt_block(depth=depth, language="chinese")
    report = (await researcher.write_report(custom_prompt=custom_prompt)
              if custom_prompt else await researcher.write_report())
    end = time.perf_counter()

    # Prefer the structured source list (url + title); fall back to bare URLs when
    # the retriever only recorded visited_urls.
    structured = list(getattr(researcher, "research_sources", None) or [])
    if structured:
        sources: list = [
            {"url": s.get("url") or s.get("raw_url") or "",
             "title": s.get("title") or ""}
            for s in structured
            if isinstance(s, dict) and (s.get("url") or s.get("raw_url"))
        ]
    else:
        sources = []
    if not sources:
        sources = list(researcher.get_source_urls() or [])

    return (
        report,
        sources,
        context,
        researcher.get_costs(),
        round(end - start, 2),
        round(after_research - start, 2),
        round(end - after_research, 2),
        depth,
    )


async def _hallucination(report: str, context) -> dict:
    """Binary faithfulness check against the scraped sources."""
    from evals.quality_eval.metrics import skipped

    try:
        from evals.hallucination_eval.evaluate import HallucinationEvaluator
    except ImportError:
        return skipped("judges library not installed — run: pip install judges")

    context_text = context if isinstance(context, str) else json.dumps(context)
    if not context_text:
        return skipped("no source context available")
    try:
        raw = await asyncio.to_thread(
            HallucinationEvaluator().evaluate_response,
            model_output=report,
            source_text=context_text[:8000],
        )
        return {
            "is_hallucination": raw.get("is_hallucination"),
            "reasoning": raw.get("reasoning"),
        }
    except Exception as e:
        return skipped(f"{type(e).__name__}: {e}")


async def evaluate_all(
    query: str,
    *,
    answer: str | None = None,
    depth: str = "deep",
    golden_subtopics: list[str] | None = None,
    golden_facts: list[str] | None = None,
    forbidden_claims: list[str] | None = None,
    run_subtopic: bool = True,
    run_unsupported_claim: bool = True,
    run_hallucination: bool = True,
    grader_model=None,
) -> AllMetricsResult:
    """Run ``query`` once, then score that single report on every metric.

    One researcher run is reused by every metric, so the cost is the research
    plus the metric LLM calls — not one research run per suite.

    Args:
        query: research question.
        answer: optional ground-truth answer. When given, a SimpleQA grade is
            added; without it (open-ended query) that metric is omitted.
        depth: ``deep`` or ``simple``. Selects the report skeleton used both for
            writing (``spec_prompt_block``) and for scoring
            (``structure_compliance``), so the two can never disagree.
        golden_subtopics: dataset-pinned expected subtopics. When given,
            ``subtopic_coverage`` skips LLM generation and judges against these
            exact subtopics, so two runs of the same query are comparable.
        golden_facts: dataset anchors scored by ``golden_fact_recall``.
        forbidden_claims: known-wrong statements scored by
            ``forbidden_claim_hit``.
        run_subtopic / run_unsupported_claim / run_hallucination: gate the
            expensive LLM metrics off to save cost.
        grader_model: pre-built grader; built from ``.env`` (see evals/grader.py)
            when omitted.
    """
    load_eval_env()
    grader_model = grader_model or make_grader_model()

    result = AllMetricsResult(query=query, answer=answer)
    try:
        (report, sources, context, cost, latency,
         research_s, report_s, depth_used) = await _run_researcher(query, depth)
    except Exception as e:
        result.error = f"{type(e).__name__}: {e}"
        return result

    result.depth = depth_used
    result.cost = cost
    result.latency_seconds = latency
    result.research_seconds = research_s
    result.report_seconds = report_s
    result.source_count = len(sources)
    result.report_length = len(report)
    context_text = context if isinstance(context, str) else json.dumps(context or "")
    result.context_length = len(context_text)

    sample = EvalSample(
        query=query, report=report, sources=sources,
        context=context, reference=answer, depth=result.depth,
        golden_subtopics=list(golden_subtopics or []),
        golden_facts=list(golden_facts or []),
        forbidden_claims=list(forbidden_claims or []),
    )
    metrics = default_metrics(run_subtopic, run_unsupported_claim)
    grader_cost_before = _grader_spend(grader_model)
    results = await evaluate(sample, metrics, grader_model)
    # Grading tokens bill to the same account but were never recorded, so a run
    # reported $0.24 while costing roughly $0.65. Attribute this query's share.
    result.grader_cost = _grader_spend(grader_model) - grader_cost_before
    result.cost += result.grader_cost

    # Metrics gated off by a flag never run, so seed every known name first and
    # overwrite the ones that produced a result. Keeps the key set stable.
    quality = {name: {"skipped": True, "reason": "disabled by flag"} for name in QUALITY_NAMES}
    for r in results:
        quality[r.name] = (
            {"skipped": True, "reason": r.reason} if r.skipped
            else {**r.breakdown, "score": r.score, "reason": r.reason}
        )
    result.metrics["quality"] = quality

    if run_hallucination:
        result.metrics["hallucination"] = await _hallucination(report, context)

    if answer:
        from evals.simple_evals.simpleqa_eval import grade_answer

        grade = await asyncio.to_thread(grade_answer, grader_model, query, answer, report)
        result.metrics["simpleqa"] = {"grade": grade, "answer": answer}

    return result


# ---------------------------------------------------------------------------
# Batch helper + CLI
# ---------------------------------------------------------------------------

async def evaluate_queries(
    queries: list[str],
    *,
    answers: list[str | None] | None = None,
    depths: list[str] | None = None,
    rows: list[dict] | None = None,
    concurrency: int = 1,
    **kwargs,
) -> list[AllMetricsResult]:
    """Run ``evaluate_all`` over several queries.

    ``concurrency=1`` keeps the sequential, rate-limit-friendly default. Higher
    values run that many queries at once — the wall clock drops roughly by that
    factor, but every query hits the same search and scraping providers, so the
    upstream limits (and any per-domain throttling) become the real ceiling.
    Results always come back in input order.

    ``depths`` lets one batch mix brief and deep rows (a dataset carries depth
    per row). ``rows`` carries the full dataset row, so each query gets its own
    golden anchors instead of inheriting one set for the whole batch.
    """
    answers = answers or [None] * len(queries)
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(query: str, answer: str | None, depth: str | None,
                  row: dict | None) -> AllMetricsResult:
        async with sem:
            call_kwargs = dict(kwargs)
            if depth:
                call_kwargs["depth"] = depth
            if row:
                for key in ("golden_subtopics", "golden_facts", "forbidden_claims"):
                    if row.get(key):
                        call_kwargs[key] = row[key]
            result = await evaluate_all(query, answer=answer, **call_kwargs)
        print(result.summary(), end="\n\n")
        return result

    rows = rows or [None] * len(queries)
    triples = list(zip(queries, answers,
                       depths or [None] * len(queries),
                       rows))
    return list(await asyncio.gather(*[one(q, a, d, r) for q, a, d, r in triples]))


def _aggregate_lines(results: list[AllMetricsResult], wall_seconds: float) -> list[str]:
    """Run-level averages, shared by the console block and the .txt report."""
    ok = [r for r in results if not r.error]
    failed = [r for r in results if r.error]
    total = len(results) or 1
    lines = [
        "=== SUMMARY ===",
        f"  queries: {len(results)}  succeeded: {len(ok)}  failed: {len(failed)}",
        f"  failure_rate: {round(len(failed) / total, 3)}",
    ]
    for name in QUALITY_NAMES:
        vals = [r.metrics.get("quality", {}).get(name, {}).get("score") for r in ok
                if not r.metrics.get("quality", {}).get(name, {}).get("skipped")]
        vals = [v for v in vals if v is not None]
        lines.append(f"  avg_{name}: {round(sum(vals) / len(vals), 3) if vals else None}")
    # A brief/deep mix would average two different skeletons into one number.
    if len({r.depth for r in ok}) > 1:
        for depth in sorted({r.depth for r in ok}):
            sub = [r for r in ok if r.depth == depth]
            comp = [r.metrics.get("quality", {}).get("structure_compliance", {}).get("score")
                    for r in sub]
            comp = [c for c in comp if c is not None]
            lines.append(f"  structure_compliance[{depth}]: "
                         f"{round(sum(comp) / len(comp), 3) if comp else None}  (n={len(sub)})")
    if len(ok) > 1:
        slowest = max(ok, key=lambda r: r.latency_seconds)
        lines.append(f"  median_latency: {round(median(r.latency_seconds for r in ok), 1)}s  "
                     f"slowest: {slowest.latency_seconds}s")
    hall = [r.metrics.get("hallucination") for r in ok]
    hall = [h for h in hall if isinstance(h, dict) and not h.get("skipped")]
    if hall:
        flagged = sum(1 for h in hall if h.get("is_hallucination"))
        lines.append(f"  hallucination_rate: {round(flagged / len(hall), 3)}")
    sqa = [r.metrics["simpleqa"]["grade"] for r in ok
           if isinstance(r.metrics.get("simpleqa"), dict)]
    if sqa:
        correct = sum(1 for g in sqa if g == "CORRECT")
        lines.append(f"  simpleqa_accuracy: {round(correct / len(sqa), 3)}  ({correct}/{len(sqa)})")
    if failed:
        for r in failed:
            lines.append(f"  FAILED: {r.query[:50]} — {(r.error or '')[:80]}")
    grading_cost = sum(r.grader_cost for r in ok)
    lines.append(f"  total cost: ${sum(r.cost for r in ok):.4f}  wall: {round(wall_seconds, 1)}s")
    if grading_cost:
        lines.append(f"  cost split: research=${sum(r.cost for r in ok) - grading_cost:.4f}  "
                     f"grading=${grading_cost:.4f}  "
                     f"(grading is invisible in older logs, so a baseline from before this "
                     f"line existed is understated)")
    return lines


def render_text_report(results: list[AllMetricsResult], *, wall_seconds: float) -> str:
    """Whole-run plain-text report: header, aggregates, then every query block."""
    lines = [
        "=== ALL METRICS ===",
        f"  timestamp: {datetime.now(timezone.utc).isoformat()}",
        f"  grader:    {describe_grader()}",
        "",
        *_aggregate_lines(results, wall_seconds),
        "",
        "=== PER QUERY ===",
        "",
    ]
    for r in results:
        lines.append(r.summary())
        lines.append("")
    return "\n".join(lines)


def _load_simpleqa_pairs(n: int, *, seed: int | None = None) -> list[tuple[str, str]]:
    """Sample ``n`` (question, answer) pairs from the local SimpleQA test set.

    ``seed`` makes the sample reproducible, so a comparison run scores the same
    questions. The full set is 4326 rows — not runnable end to end, since each
    row means a full multi-stage research run.
    """
    import pandas

    from evals.simple_evals.simpleqa_eval import LOCAL_TEST_SET

    df = pandas.read_csv(LOCAL_TEST_SET)
    rows = df.to_dict("records")
    if n > len(rows):
        raise ValueError(f"asked for {n} examples but the test set has {len(rows)}")
    picked = random.Random(seed).sample(rows, n)
    return [(r["problem"], r["answer"]) for r in picked]


DATASETS_DIR = Path(__file__).parent / "datasets"

# Named query sets. ``industry`` is a hand-written, product-shaped set of
#    industry-research questions with golden anchors (no local database, no user
#    data). ``simpleqa`` is the factuality floor — it guards against fabrication,
#    it does not represent product usage.
DATASETS = {
    "industry": DATASETS_DIR / "industry_queries.jsonl",
    "simpleqa": None,  # resolved from the CSV in simpleqa_eval.LOCAL_TEST_SET
}

BAD_CASES = DATASETS_DIR / "bad_cases.jsonl"


def _load_industry_rows(
    n: int | None = None, *, depth: str | None = None, ids: str | None = None
) -> list[dict]:
    """Load the industry query set: one dict per row.

    Row fields: ``id`` / ``query`` / ``domain`` / ``depth`` / ``note`` /
    ``golden_subtopics`` / ``golden_facts`` / ``forbidden_claims``. The golden
    fields are what make a re-run comparable — see the ``golden_*`` metrics.

    ``depth`` overrides every row's depth, which is useful for a single-depth
    sweep. A row missing its own depth falls back to ``deep``.

    ``ids`` is a comma-separated id list (``pv-01,semi-04``); it selects those
    rows in the *given* order and takes precedence over ``n``. ``--limit`` can
    only ever take a prefix, which makes a domain-balanced subset (e.g. 4 光伏
    + 4 动力电池 + …) impossible to express; an explicit id list is also what a
    bug report usually contains ("pv-06 scored 0.2"), so it doubles as the way
    to re-run one row.
    """
    path = DATASETS["industry"]
    if not path.exists():
        raise FileNotFoundError(f"industry query set not found: {path}")
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        row["depth"] = (depth or row.get("depth") or "deep").lower()
        rows.append(row)

    if ids:
        wanted = [i.strip() for i in ids.split(",") if i.strip()]
        by_id = {r["id"]: r for r in rows}
        unknown = [i for i in wanted if i not in by_id]
        if unknown:
            raise ValueError(
                f"unknown row id(s) {unknown}; available: {sorted(by_id)}")
        dupes = sorted({i for i in wanted if wanted.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate id(s) in --ids: {dupes}")
        return [by_id[i] for i in wanted]

    if n is not None:
        if n > len(rows):
            raise ValueError(f"asked for {n} examples but the industry set has {len(rows)}")
        rows = rows[:n]
    return rows


BAD_CASE_FIELDS = ("id", "query", "case_type", "severity", "observed", "expected", "detect_with")


def _load_bad_cases() -> list[dict]:
    """Load the Bad Case ledger: one dict per row.

    This is the ``docs/eval-review.md §4.4`` flywheel ledger, not a query set:
    each row records a *failure* seen in a real report (``observed``), what it
    should have done instead (``expected``), and which metrics catch it
    (``detect_with``). It is not run through research — it documents what the
    metrics must be able to see, and grows as new failures are found.

    Every row must carry ``BAD_CASE_FIELDS``; an incomplete row raises rather
    than silently shortening the ledger.
    """
    if not BAD_CASES.exists():
        raise FileNotFoundError(f"bad case ledger not found: {BAD_CASES}")
    cases: list[dict] = []
    for lineno, line in enumerate(BAD_CASES.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        case = json.loads(line)
        missing = [f for f in BAD_CASE_FIELDS if not case.get(f)]
        if missing:
            raise ValueError(f"{BAD_CASES.name}:{lineno} missing {missing}")
        if not case["detect_with"]:
            raise ValueError(f"{BAD_CASES.name}:{lineno} lists no detecting metric")
        cases.append(case)
    ids = [c["id"] for c in cases]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ValueError(f"{BAD_CASES.name} duplicate ids: {dupes}")
    return cases


def _format_bad_cases(cases: list[dict]) -> list[str]:
    """One line per case, grouped by detecting metric, for terminal reading."""
    by_metric: dict[str, list[str]] = {}
    for case in cases:
        for metric in case["detect_with"]:
            by_metric.setdefault(metric, []).append(case["id"])
    lines = [f"bad cases: {len(cases)}"]
    for case in cases:
        lines.append(f"  [{case['id']:6}] {case['severity']:6} {case['case_type']:20} "
                     f"{case['query'][:34]:36} catches={','.join(case['detect_with'])}")
    lines.append("  coverage by metric:")
    for metric in sorted(by_metric):
        lines.append(f"    {metric:24} {len(by_metric[metric])} case(s): "
                     f"{','.join(by_metric[metric])}")
    return lines


def _estimate_run_cost(n_queries: int, *, run_subtopic: bool, run_claims: bool,
                       max_claims: int) -> tuple[float, float]:
    """Rough (research, grading) USD estimate for a run, printed before it starts.

    Calibrated on real 3-query runs after the pricing fix and with thinking
    disabled for grading: research ≈ $0.0106/query, grading ≈ $0.0033 per
    verified claim plus ~$0.0015 for extraction and subtopic checks. At the
    default 6 claims that is ≈$0.60 for 20 queries. The point is to stop a run
    from costing several times what was quoted, not to predict to the cent:
    a brief is cheaper than a deep report and source counts vary widely.

    A balance check is deliberately NOT done here — the API answers that, and a
    wrong local guess would block a run the account could afford.
    """
    research = 0.0106 * n_queries
    grading = 0.0
    if run_subtopic:
        grading += 0.0008 * 4 * n_queries         # ~4 subtopic checks per report
    if run_claims:
        grading += 0.0010 * n_queries + 0.0022 * max_claims * n_queries
    return research, grading


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run a query once and score every metric")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--query", help="research question to evaluate")
    source.add_argument("--dataset", choices=sorted(DATASETS),
                        help="named query set to run (industry = product-aligned)")
    source.add_argument("--num_examples", type=int, default=50,
                        help="sample N SimpleQA questions (default 50)")
    source.add_argument("--list-bad-cases", action="store_true",
                        help="print the Bad Case ledger (no research run)")
    parser.add_argument("--limit", type=int, default=None, metavar="N",
                        help="with --dataset: run only the first N rows")
    parser.add_argument("--ids", default=None, metavar="ID[,ID...]",
                        help="with --dataset: run exactly these rows, in this order "
                             "(e.g. pv-01,semi-04). Overrides --limit; use it for a "
                             "domain-balanced subset or to re-run one known bad row")
    parser.add_argument("--depth", choices=["simple", "deep"], default=None,
                        help="with --dataset: override every row's depth")
    parser.add_argument("--seed", type=int, default=None,
                        help="sampling seed, so a re-run scores the same questions")
    parser.add_argument("--concurrency", type=int, default=1, metavar="N",
                        help="run N queries at once (default 1 = sequential)")
    parser.add_argument("--search-results", type=int, default=None, metavar="N",
                        help="URLs fetched per search query, eval-only. Do NOT go "
                             "below the product default 4: fewer candidates starve "
                             "the similarity filter and the writer abstains")
    parser.add_argument("--subtopics", type=int, default=None, metavar="N",
                        help="research branches per query, eval-only (product default 2)")
    parser.add_argument("--fast", action="store_true",
                        help="shortcut: --subtopics 1 (search depth left alone on purpose)")
    parser.add_argument("--answer", help="ground-truth answer (adds a SimpleQA grade)")
    parser.add_argument("--no-subtopic", action="store_true", help="skip subtopic_coverage")
    parser.add_argument("--no-unsupported-claim", action="store_true", help="skip unsupported_claim")
    parser.add_argument("--no-hallucination", action="store_true", help="skip hallucination")
    parser.add_argument("--no-save", action="store_true", help="don't write the .jsonl/.txt logs")
    parser.add_argument("--max-claims", type=int, default=None, metavar="N",
                        help="claims verified per report (default 6). Verification "
                             "is one call per claim, so this is the main grading cost "
                             "knob; 3 is enough for a smoke run")
    parser.add_argument("--dry-run", action="store_true",
                        help="load and print the query set without running research")
    args = parser.parse_args()

    if args.list_bad_cases:
        for line in _format_bad_cases(_load_bad_cases()):
            print(line)
        return

    depths: list[str | None] = []
    dataset_name = "simpleqa"
    rows: list[dict] = []
    if args.query:
        dataset_name = "query"
        pairs = [(args.query, args.answer)]
    elif args.dataset == "industry":
        dataset_name = "industry"
        rows = _load_industry_rows(args.limit, depth=args.depth, ids=args.ids)
        pairs = [(r["query"], None) for r in rows]
        depths = [r["depth"] for r in rows]
    else:
        # --dataset simpleqa (or the --num_examples alias)
        pairs = _load_simpleqa_pairs(args.num_examples, seed=args.seed)

    if args.dry_run:
        print(f"dataset: {dataset_name}  rows: {len(pairs)}")
        if rows:
            for r in rows:
                print(f"  [{r.get('id','?'):8}] {r['depth']:6} {r.get('domain',''):10} "
                      f"{r['query'][:44]:46} "
                      f"subtopics={len(r.get('golden_subtopics') or [])} "
                      f"facts={len(r.get('golden_facts') or [])} "
                      f"forbidden={len(r.get('forbidden_claims') or [])}")
        else:
            for q, a in pairs:
                print(f"  {q[:60]}  answer={'yes' if a else 'no'}")
        # --dry-run is the cheap way to ask "what will this cost?", so it must
        # answer that question. Print the estimate for the flags as given.
        from evals.quality_eval import metrics as _m

        claims = args.max_claims if args.max_claims is not None else _m.MAX_VERIFY_CLAIMS
        est_r, est_g = _estimate_run_cost(
            len(pairs),
            run_subtopic=not args.no_subtopic,
            run_claims=not args.no_unsupported_claim,
            max_claims=claims,
        )
        print(f"  est. cost: ${est_r + est_g:.2f} "
              f"(research ${est_r:.2f} + grading ${est_g:.2f}) "
              f"at {claims} verified claims/report")
        return

    search_results, subtopics = args.search_results, args.subtopics
    if args.fast:
        subtopics = subtopics or 1
    applied = configure_eval_speed(search_results, subtopics)
    if args.max_claims is not None:
        from evals.quality_eval import metrics as _metrics

        _metrics.MAX_VERIFY_CLAIMS = max(1, args.max_claims)

    kwargs = dict(
        run_subtopic=not args.no_subtopic,
        run_unsupported_claim=not args.no_unsupported_claim,
        run_hallucination=not args.no_hallucination,
    )

    anchored = sum(1 for r in rows if r.get("golden_facts"))
    print(f"Evaluating {len(pairs)} query(ies)  dataset={dataset_name}  "
          f"grader={describe_grader()}  concurrency={args.concurrency}")
    if rows:
        print(f"  rows with golden anchors: {anchored}/{len(rows)}")
    # Guards against the wiring bug where a non-industry run inherited rows:
    # anchors only make sense for the query they were written for.
    if rows:
        mismatched = [r for r, (q, _) in zip(rows, pairs) if r.get("query") != q]
        if mismatched:
            raise SystemExit(
                f"dataset/row mismatch: {len(mismatched)} rows do not match their query")
    if applied:
        print(f"  eval-only research depth: {applied}")
    from evals.quality_eval import metrics as _m

    est_research, est_grading = _estimate_run_cost(
        len(pairs),
        run_subtopic=not args.no_subtopic,
        run_claims=not args.no_unsupported_claim,
        max_claims=_m.MAX_VERIFY_CLAIMS,
    )
    print(f"  est. cost: ${est_research + est_grading:.2f} "
          f"(research ${est_research:.2f} + grading ${est_grading:.2f}) "
          f"at {_m.MAX_VERIFY_CLAIMS} verified claims/report")
    print()
    started = time.perf_counter()
    results = await evaluate_queries(
        [q for q, _ in pairs], answers=[a for _, a in pairs],
        depths=depths or None,
        rows=rows or None,
        concurrency=args.concurrency, **kwargs)

    wall = time.perf_counter() - started
    for line in _aggregate_lines(results, wall):
        print(line)

    if not args.no_save:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
        stem = f"all_metrics_{ts}_n{len(results)}"
        record = {
            "run_metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "dataset": dataset_name,
                "grader_model": describe_grader(),
                "num_queries": len(results),
                "concurrency": args.concurrency,
                # Recorded so a run can be compared with one at product depth.
                "research_depth": applied or effective_speed(),
                "depths": sorted({r.depth for r in results}),
            },
            "results": [r.to_dict() for r in results],
        }
        path = LOGS_DIR / f"{stem}.jsonl"
        path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        txt_path = LOGS_DIR / f"{stem}.txt"
        txt_path.write_text(render_text_report(results, wall_seconds=wall), encoding="utf-8")
        print(f"\n  jsonl saved: {path}")
        print(f"  txt saved:   {txt_path}")


if __name__ == "__main__":
    load_eval_env()
    asyncio.run(main())