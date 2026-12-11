# Researcher Evaluations

This directory contains evaluation tools and frameworks for assessing the performance of Researcher across different research tasks.

## Evaluation Overview

Three complementary evaluation systems, each answering a different question:

| System | Question | Requires ground truth? |
| --- | --- | --- |
| `evaluate_all.py` | All of the below, from a single research run | No (opt-in for SimpleQA) |
| `simple_evals/` | Is the answer factually correct? | Yes (OpenAI SimpleQA dataset) |
| `quality_eval/` | Is the report well-sourced and complete? | No — works on any query |
| `hallucination_eval/` | Does the report fabricate content? | No — compares against scraped sources |

**Quick start:**

```bash
# Every metric from one run (recommended)
python -m evals.evaluate_all --query "What caused the 1970s stagflation?"

# ...plus a SimpleQA grade when a ground-truth answer is known
python -m evals.evaluate_all --query "..." --answer "..."

# ...or sample N questions with answers from the local SimpleQA set
python -m evals.evaluate_all --num_examples 3

# Factual accuracy (needs ground-truth answers)
python -m evals.simple_evals.run_eval --num_examples 10

# Report quality (works on any query, zero-cost metrics only)
python -m evals.quality_eval.run_eval --num_examples 10 --no-subtopic --no-hallucination --no-unsupported-claim

# Hallucination detection
python -m evals.hallucination_eval.run_eval -n 5
```

## One-Shot Evaluation (`evaluate_all.py`)

The per-suite runners above each run the researcher again for the same query.
`evaluate_all.py` runs the query **once** and scores that single report on every
metric — research cost is paid once, not once per suite.

```python
from evals.evaluate_all import evaluate_all

result = await evaluate_all("What caused the 1970s stagflation?")
print(result.summary())      # human-readable block
print(result.scores)         # {"citation_faithfulness": None, "source_diversity": 1.0, ...}
print(result.to_dict())      # full JSON-serialisable record
```

It returns `CitationFaithfulness`, `SourceDiversity`, `SourceAuthority`,
`SubtopicCoverage`, `UnsupportedClaim`, plus `hallucination` (when `judges` is
installed) and `simpleqa_grade` (only when `answer=` is supplied). Gated-off
metrics stay in the result as `{"skipped": True, "reason": "disabled by flag"}`,
so the key set is stable for aggregation. A researcher failure is recorded on
`result.error` rather than raised.

**Grader configuration.** All grading models resolve through `evals/grader.py`,
which reuses the DeepSeek settings already in `.env` — no separate OpenAI key is
needed:

| Variable | Purpose | Default |
| --- | --- | --- |
| `API_KEY` | DeepSeek key (already in `.env`) | — |
| `BASE_URL` | DeepSeek base URL; the `/anthropic` suffix is stripped | `https://api.deepseek.com` |
| `MODEL_ID` | grader model | `deepseek-chat` |
| `EVAL_GRADER_MODEL` | override the grader model only | falls back to `MODEL_ID` |
| `EVAL_JUDGE_MODEL` | model for `judges` (instructor provider string) | `deepseek/<grader model>` |

Dependencies: `uv pip install --python .venv/Scripts/python.exe pandas judges`
(`pandas` for `simple_evals`, `judges` for the hallucination checks).

**Output.** Each CLI run writes two files that share a name stem, so the pair for
one run sorts together:

| File | Content |
| --- | --- |
| `logs/all_metrics_<UTC ts>_n<N>.jsonl` | run metadata + full per-query record (`to_dict()`) |
| `logs/all_metrics_<UTC ts>_n<N>.txt` | same run as plain text: header, aggregates, then every query block |

The `.txt` file reuses `result.summary()` verbatim, so it reads exactly like the
terminal output. Pass `--no-save` to skip both files.

**Sample size.** `--num_examples` defaults to 50 and accepts `--seed` so a
re-run scores the same questions. The SimpleQA set has 4326 rows, but every row
is a full multi-stage research run: measured at ~50-75 s and ~$0.006 per
question, a full pass would take days, so sample instead.

**Per-question time.** Each result records `research_seconds` and
`report_seconds`, so the two halves of a run are visible in the summary:

```
   latency=53.08s  cost=$0.0058  sources=9
   timing: research=34.75s  report=18.33s
```

The metric LLM calls (subtopic, claim checks, hallucination, SimpleQA grade) are
not in that latency — they run after the researcher, which is why the run's
`wall` time is larger than the summed per-query latency.

**Batching queries.** `--concurrency N` runs N questions at once. Measured on 3
SimpleQA questions: sequential would be ~270 s of latency, `--concurrency 3`
finished the run in 98.7 s wall. Per-query latency grows under load (53 s alone
vs 82-92 s at 3-way), because every query shares the same search, scraping and
LLM providers — so 3-5 is the useful range before upstream rate limits dominate.
Results always come back in input order.

**Research depth (eval-only).** `--subtopics N` and `--search-results N`
override `MAX_SUBTOPICS` / `MAX_SEARCH_RESULTS_PER_QUERY` for the eval process
only: `Config` re-reads `os.getenv` per instantiation, so `.env` and the running
API server are untouched. Nothing is overridden unless you pass a flag, and the
values actually used are recorded in the log as `run_metadata.research_depth`.

Do not lower `--search-results` below the product default of 4. Measured on one
query: at 4 results `ctx_len=1860` and a real report; at 3 results the similarity
filter (threshold 0.42) had too few candidates, context came back empty, and the
writer abstained with a 370-char "could not gather any source material" — which
silently corrupts every metric. Saving time on fewer fetched pages is not worth
that failure mode. `--fast` therefore only sets `--subtopics 1`.

Reducing subtopics does not reliably cut wall time either: research is dominated
by network variance, and measured single-query research phase ranged 34-63 s at
the same settings.

## Simple Evaluations (`simple_evals/`)

The `simple_evals` directory contains a straightforward evaluation framework adapted from [OpenAI's simple-evals system](https://github.com/openai/simple-evals), specifically designed to measure short-form factuality in large language models. Our implementation is based on OpenAI's [SimpleQA evaluation methodology](https://github.com/openai/simple-evals/blob/main/simpleqa_eval.py), following their zero-shot, chain-of-thought approach while adapting it for Researcher's specific use case.

### Components

- `simpleqa_eval.py`: Core evaluation logic for grading research responses
- `run_eval.py`: Script to execute evaluations against Researcher
- `requirements.txt`: Dependencies required for running evaluations

### Test Dataset

The `problems/` directory contains the evaluation dataset:

- `Simple QA Test Set.csv`: A comprehensive collection of factual questions and their correct answers, mirrored from OpenAI's original test set. This dataset serves as the ground truth for evaluating Researcher's ability to find and report accurate information. The file is maintained locally to ensure consistent evaluation benchmarks and prevent any potential upstream changes from affecting our testing methodology.

### Evaluation Logs

The `logs/` directory contains evaluation run histories preserved in version control.

Two formats are kept side-by-side:

| Format | Example filename | Purpose |
| --- | --- | --- |
| Plain text (legacy) | `SimpleQA Eval 100 Problems 2-22-25.txt` | Human-readable terminal output |
| Structured JSON | `eval_2025-02-22_10-32-11_n100.jsonl` | Machine-readable, suitable for trend analysis |

Each JSON log file contains one record with three sections: `run_metadata`, `aggregate_metrics`, and per-query `results`. See [`example_output.json`](simple_evals/example_output.json) for the full schema.

**Note:** Unlike typical log directories, this folder and its contents are intentionally tracked in git to maintain a historical record of evaluation runs.

### Features

- Measures factual accuracy of research responses
- Uses a configurable grading model — reads the DeepSeek settings from `.env`
  ```python
  # Grading model comes from evals/grader.py; override without touching code:
  # EVAL_GRADER_MODEL=deepseek-chat
  from evals.grader import make_grader_model
  grader_model = make_grader_model()
  ```
- Grades responses on a three-point scale:
  - `CORRECT`: Answer fully contains important information without contradictions
  - `INCORRECT`: Answer contains factual contradictions
  - `NOT_ATTEMPTED`: Answer neither confirms nor contradicts the target

**Note on Grader Configuration:** The grader defaults to the DeepSeek model in
`.env` (`MODEL_ID`, `API_KEY`, `BASE_URL`). Set `EVAL_GRADER_MODEL` to grade with
a different model. This stays independent of the researcher's configuration, so
you can optimize grading cost and quality separately.

### Metrics Tracked

- Accuracy rate and F1 score
- Cost — total and per-query average
- Latency — average, p50 (median), and p95 per query
- Success/failure counts and answer attempt rates
- Source coverage per query

### Running Evaluations

1. Install dependencies:
```bash
uv pip install --python .venv/Scripts/python.exe -r evals/simple_evals/requirements.txt
```

2. Set up environment variables in `.env` file (from the repo root):
```bash
# Grader key/model — reuse the DeepSeek settings already in .env
API_KEY=your_deepseek_key_here
MODEL_ID=deepseek-chat
BASE_URL=https://api.deepseek.com

# Search — required to run the researcher
TAVILY_API_KEY=your_tavily_key_here

# Optional: LangSmith tracing
LANGCHAIN_API_KEY=your_langchain_key_here
```

3. Run evaluation:
```bash
python run_eval.py --num_examples <number>
```

The `num_examples` parameter determines how many random test queries to evaluate (default: 1).

#### Customizing Researcher Behavior

The evaluation uses Researcher with default settings, but you can modify `run_eval.py` to customize the researcher's behavior:

```python
researcher = Researcher(
    query=query,
    report_type=ReportType.ResearchReport.value,  # Type of report to generate
    report_format="markdown",                      # Output format
    report_source=ReportSource.Web.value,         # Source of research
    tone=Tone.Objective,                          # Writing tone
    verbose=True                                  # Enable detailed logging
)
```

These parameters can be adjusted to evaluate different research configurations or output formats. For a complete list of configuration options, see the [configuration documentation](https://docs.gptr.dev/docs/researcher/gptr/config).

**Note on Configuration Independence:** The evaluation system is designed to be independent of the researcher's configuration. This means you can use different LLMs and settings for evaluation versus research. For example:
- Evaluation could use GPT-4-turbo for grading while the researcher uses Claude 3.5 Sonnet for research
- Different retrievers, embeddings, or report formats can be used
- Token limits and other parameters can be customized separately

This separation allows for unbiased evaluation across different researcher configurations. However, please note that this feature is currently experimental and needs further testing.

### Output

Each run produces two outputs:

#### Console summary

```text
=== Evaluation Summary ===
Total queries tested: 100
Successful queries: 100
Failed queries: 0

=== AGGREGATE METRICS ===
Debug counts:
Total successful: 100
CORRECT: 92
INCORRECT: 7
NOT_ATTEMPTED: 1
{
  "correct_rate": 0.92,
  "incorrect_rate": 0.07,
  "not_attempted_rate": 0.01,
  "answer_rate": 0.99,
  "accuracy": 0.9292929292929293,
  "f1": 0.9246231155778895
}
========================
Accuracy: 0.929
F1 Score: 0.925

Total cost: $9.6000
Average cost per query: $0.0960
Latency — avg: 48.3s  p50: 45.1s  p95: 89.2s

Structured log saved → evals/simple_evals/logs/eval_2025-02-22_10-32-11_n100.jsonl
```

**Structured JSON log** (`logs/eval_YYYY-MM-DD_HH-MM-SS_n{N}.jsonl`)

See [`example_output.json`](simple_evals/example_output.json) for the full schema. Key fields:

```
run_metadata        → timestamp, git_commit, grader_model, researcher_model
aggregate_metrics   → accuracy, f1, cost, avg/p50/p95 latency, success/fail counts
results             → per-query list with grade, score, latency, cost, sources
```

## Quality Evaluation (`quality_eval/`)

Measures the structural and content quality of research reports without requiring ground-truth answers. All metrics run on any open-ended query.

All metric logic lives in `metrics.py`. The runner is `run_eval.py`.

### Metrics

| Metric | Description | LLM calls | Cost |
| --- | --- | --- | --- |
| **Citation Faithfulness** | Are references listed in the report's references chapter actually cited in the body? (catches decorative refs) | 0 | $0 |
| **Source Diversity** | Domain variety via ratio + Shannon entropy | 0 | $0 |
| **Source Authority** | Heuristic score per domain (.gov=1.0 → .com=0.5); unknown domains optionally LLM-scored | 0–1 | $0–$0.01 |
| **Subtopic Coverage** | LLM-judged coverage of expected subtopics (adaptive count) | 2 | ~$0.02/query |
| **Hallucination** | Binary faithfulness check — report vs. scraped sources | 1 | ~$0.01/query |
| **Unsupported Claim Rate** | Claim-level credibility: supported (1.0) / inferred (0.3–0.9) / unsupported (0.0) | 2 | ~$0.02/query |

**Citation Faithfulness** measures whether references the report *lists* are *actually cited* in the body (a low score flags decorative references). It deliberately does not reward raw coverage — reading many sources and citing only the useful ones is good practice, like a real backend.

Two citation regimes are auto-detected from the report (`citation_mode`):

| Mode | Report shape | Matching |
| --- | --- | --- |
| `numeric` | prose cites `[1]`, chapter lists `[1] ...` (what the researcher produces) | by reference number |
| `domain` | prose links a URL, chapter lists URLs | by domain (legacy) |

The references chapter heading is accepted in Chinese (`参考文献`, `参考资料`, `资料来源`, `信息来源`) and English (`References`, `Bibliography`, `Sources`), with or without a `##` prefix, bold markers, or a section number. Real reports are Chinese by default (`LANGUAGE=chinese`), so an English-only pattern returned `None` for every report — that is fixed, and a domain-based comparison is no longer used where the prose carries numbers rather than URLs.

**Unsupported Claim Rate** distinguishes between:

- `supported` — claim directly found in source text (score 1.0)
- `inferred` — reasonable synthesis from multiple sources; never applied to data claims (score 0.3–0.9)
- `unsupported` — no traceable basis in sources (score 0.0)

### Metric Grouping & Tooling

The metrics group into three families: **Source Quality** (diversity, authority), **Writing Behavior** (citation faithfulness, subtopic coverage), and **Hallucination** (hallucination check, unsupported claim) — i.e. *is the input good*, *how was it written*, *is it correct*.

Two tools complement `run_eval.py` (shared metric logic lives in `metrics.py`):

- **`benchmark.py`** — runs multiple researcher configurations (single-agent × model) over a fixed topic set and prints a side-by-side table. `--compare LOG_A LOG_B` diffs two past runs; `--summary-only` re-prints from saved logs.
- **`perturbation.py`** — a behavioral test that deliberately degrades a report (remove inline citations, swap sources to low-authority, corrupt claims) and checks each metric responds monotonically. This validates metric *reliability* (directional sensitivity), which is separate from whether a metric captures *quality*.

### Running

```bash
# Run all 6 metrics (most expensive, ~$0.06/query)
python -m evals.quality_eval.run_eval --num_examples 5

# Zero-cost only (citation ratio, diversity, authority)
python -m evals.quality_eval.run_eval --num_examples 10 --no-subtopic --no-hallucination --no-unsupported-claim

# Skip individual LLM metrics selectively
python -m evals.quality_eval.run_eval --num_examples 10 --no-subtopic
python -m evals.quality_eval.run_eval --num_examples 10 --no-hallucination
python -m evals.quality_eval.run_eval --num_examples 10 --no-unsupported-claim
```

Logs are saved to `evals/quality_eval/logs/quality_eval_YYYY-MM-DD_HH-MM-SS_n{N}.jsonl`.

### Example Output

```text
Quality eval: 5 queries  subtopic=off  hallucination=off  unsupported_claim=on

>> Query: What legal frameworks govern cross-border data transfers?
   citation_faithful:       0.95  (1 of 20 listed refs never cited (numeric citations))
   diversity_ratio:         1.00  entropy=4.32
   authority_score:         0.62
   avg_claim_score:         0.79  (unsupported=0.11  inferred=0.22  n=9)
   latency=37.2s  cost=$0.13

=== QUALITY EVAL SUMMARY ===
  avg_citation_faithfulness: 0.94
  avg_diversity_ratio: 0.796
  avg_domain_entropy: 3.525
  avg_authority_score: 0.597
  avg_claim_score: 0.428
  avg_unsupported_claim_rate: 0.535
  avg_inferred_claim_rate: 0.148
  avg_latency_seconds: 33.6
  avg_cost: 0.116
```

### Dependencies

```bash
uv pip install --python .venv/Scripts/python.exe langchain-openai python-dotenv

# Hallucination metric only:
uv pip install --python .venv/Scripts/python.exe judges
```

Environment variables required: `TAVILY_API_KEY`, plus the DeepSeek key/model
already in `.env` (`API_KEY`, `MODEL_ID`, `BASE_URL`) for the grader.

---

## Hallucination Evaluation (`hallucination_eval/`)

The `hallucination_eval` directory contains tools for evaluating Researcher's outputs for hallucination. This evaluation system compares the generated research reports against their source materials to detect non-factual or hallucinated content, ensuring the reliability and accuracy of the research outputs.

### Components

- `run_eval.py`: Script to execute evaluations against Researcher
- `evaluate.py`: Core evaluation logic for detecting hallucinations
- `inputs/`: Directory containing test queries
  - `search_queries.jsonl`: Collection of research queries for evaluation
- `results/`: Directory containing evaluation results
  - `evaluation_records.jsonl`: Detailed per-query evaluation records
  - `aggregate_results.json`: Summary metrics across all evaluations

### Features

- Evaluates research reports against source materials
- Provides detailed reasoning for hallucination detection

### Running Evaluations

1. Install dependencies:
```bash
uv pip install --python .venv/Scripts/python.exe -r evals/hallucination_eval/requirements.txt
```

2. Set up environment variables in `.env` file (from the repo root):
```bash
# The judge reuses the DeepSeek settings already in .env
API_KEY=your_deepseek_key_here
MODEL_ID=deepseek-chat

# Search — required to run the researcher
TAVILY_API_KEY=your_tavily_key_here
```

3. Run evaluation:
```bash
python run_eval.py -n <number_of_queries>
```

The `-n` parameter determines how many queries to evaluate from the test set (default: 1).

### Sample Result

```json
{
  "total_queries": 1,
  "successful_queries": 1,
  "total_responses": 1,
  "total_evaluated": 1,
  "total_hallucinated": 0,
  "hallucination_rate": 0.0,
  "results": [
    {
      "input": "What are the latest developments in quantum computing?",
      "output": "Research report content...",
      "source": "Source material content...",
      "is_hallucination": false,
      "confidence_score": 0.95,
      "reasoning": "The summary accurately reflects the source material with proper citations..."
    }
  ]
}
```
