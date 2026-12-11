"""One-shot evaluation: run a query once, return every metric.

The per-suite runners each re-run the researcher and re-format the same output.
``evaluate_all`` runs the query a single time and feeds that one report / source
list / context into every metric:

    quality_eval         citation_faithfulness, source_diversity, source_authority,
                         subtopic_coverage, unsupported_claim
    hallucination_eval   hallucination (needs ``judges``)
    simple_evals         simpleqa_grade (only when a ground-truth answer is given)

Usage (CLI):

    python -m evals.evaluate_all --query "What caused the 1970s stagflation?"
    python -m evals.evaluate_all --query "..." --answer "..."     # adds SimpleQA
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

# Quality metrics always returned in this order, even when gated off.
QUALITY_NAMES = [
    "citation_faithfulness",
    "source_diversity",
    "source_authority",
    "subtopic_coverage",
    "unsupported_claim",
]


@dataclass
class AllMetricsResult:
    """Every metric for a single query, plus the run's cost and timing."""

    query: str
    answer: str | None = None
    metrics: dict = field(default_factory=dict)
    latency_seconds: float = 0.0
    research_seconds: float = 0.0
    report_seconds: float = 0.0
    cost: float = 0.0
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

        lines = [f">> {self.query}"]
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
        if self.research_seconds or self.report_seconds:
            lines.append(f"   timing: research={self.research_seconds}s  "
                         f"report={self.report_seconds}s")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "answer": self.answer,
            "metrics": self.metrics,
            "scores": self.scores,
            "latency_seconds": self.latency_seconds,
            "research_seconds": self.research_seconds,
            "report_seconds": self.report_seconds,
            "cost": self.cost,
            "source_count": self.source_count,
            "report_length": self.report_length,
            "context_length": self.context_length,
            "error": self.error,
        }


async def _run_researcher(query: str) -> tuple[str, list[str], object, float, float, float, float]:
    """Run the researcher once.

    Returns ``(report, sources, context, cost, latency, research_s, report_s)``
    where the last two split the wall clock into the research phase
    (agent selection + search + scraping) and the report-writing phase.
    """
    from backend.agent import Researcher
    from backend.utils.enum import ReportSource, ReportType, Tone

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
    report = await researcher.write_report()
    end = time.perf_counter()
    return (
        report,
        researcher.get_source_urls(),
        context,
        researcher.get_costs(),
        round(end - start, 2),
        round(after_research - start, 2),
        round(end - after_research, 2),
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
         research_s, report_s) = await _run_researcher(query)
    except Exception as e:
        result.error = f"{type(e).__name__}: {e}"
        return result

    result.cost = cost
    result.latency_seconds = latency
    result.research_seconds = research_s
    result.report_seconds = report_s
    result.source_count = len(sources)
    result.report_length = len(report)
    context_text = context if isinstance(context, str) else json.dumps(context or "")
    result.context_length = len(context_text)

    sample = EvalSample(query=query, report=report, sources=sources,
                        context=context, reference=answer)
    metrics = default_metrics(run_subtopic, run_unsupported_claim)
    results = await evaluate(sample, metrics, grader_model)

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
    concurrency: int = 1,
    **kwargs,
) -> list[AllMetricsResult]:
    """Run ``evaluate_all`` over several queries.

    ``concurrency=1`` keeps the sequential, rate-limit-friendly default. Higher
    values run that many queries at once — the wall clock drops roughly by that
    factor, but every query hits the same search and scraping providers, so the
    upstream limits (and any per-domain throttling) become the real ceiling.
    Results always come back in input order.
    """
    answers = answers or [None] * len(queries)
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(query: str, answer: str | None) -> AllMetricsResult:
        async with sem:
            result = await evaluate_all(query, answer=answer, **kwargs)
        print(result.summary(), end="\n\n")
        return result

    return list(await asyncio.gather(*[one(q, a) for q, a in zip(queries, answers)]))


def _aggregate_lines(results: list[AllMetricsResult], wall_seconds: float) -> list[str]:
    """Run-level averages, shared by the console block and the .txt report."""
    ok = [r for r in results if not r.error]
    lines = [
        "=== SUMMARY ===",
        f"  queries: {len(results)}  succeeded: {len(ok)}  failed: {len(results) - len(ok)}",
    ]
    for name in QUALITY_NAMES:
        vals = [r.metrics.get("quality", {}).get(name, {}).get("score") for r in ok
                if not r.metrics.get("quality", {}).get(name, {}).get("skipped")]
        vals = [v for v in vals if v is not None]
        lines.append(f"  avg_{name}: {round(sum(vals) / len(vals), 3) if vals else None}")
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
    lines.append(f"  total cost: ${sum(r.cost for r in ok):.4f}  wall: {round(wall_seconds, 1)}s")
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


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run a query once and score every metric")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--query", help="research question to evaluate")
    source.add_argument("--num_examples", type=int, default=50,
                        help="sample N SimpleQA questions (default 50)")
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
    args = parser.parse_args()

    if args.query:
        pairs = [(args.query, args.answer)]
    else:
        pairs = _load_simpleqa_pairs(args.num_examples, seed=args.seed)

    search_results, subtopics = args.search_results, args.subtopics
    if args.fast:
        subtopics = subtopics or 1
    applied = configure_eval_speed(search_results, subtopics)

    kwargs = dict(
        run_subtopic=not args.no_subtopic,
        run_unsupported_claim=not args.no_unsupported_claim,
        run_hallucination=not args.no_hallucination,
    )

    print(f"Evaluating {len(pairs)} query(ies)  grader={describe_grader()}  "
          f"concurrency={args.concurrency}")
    if applied:
        print(f"  eval-only research depth: {applied}")
    print()
    started = time.perf_counter()
    results = await evaluate_queries(
        [q for q, _ in pairs], answers=[a for _, a in pairs],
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
                "grader_model": describe_grader(),
                "num_queries": len(results),
                "concurrency": args.concurrency,
                # Recorded so a run can be compared with one at product depth.
                "research_depth": applied or effective_speed(),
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