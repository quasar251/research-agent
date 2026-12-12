"""
Quality Evaluation Metrics
--------------------------
All report quality metrics in one module, grouped by what they measure:

Source Quality — is the input good?
  source_diversity()      — domain variety via ratio + Shannon entropy        ($0)
  source_authority()      — authority score; unknown domains use LLM if given  ($0 / LLM)

Writing Behavior — how was the report written?
  citation_faithfulness() — do cited-in-body sources match the References list ($0)
  subtopic_coverage()     — how thoroughly the report covers expected subtopics (LLM)

Hallucination — is the content supported?
  unsupported_claim()     — claim-level credibility (supported/inferred/unsupported) (LLM)

Product-aligning checks ($0) — reuse the backend's own rules instead of a second opinion:
  structure_compliance()      — report_spec.check_report: chapter skeleton + invariants
  citation_pool_integrity()   — quality_guards.validate_citations: refs vs evidence pool
  numeric_claim_support()     — quality_guards.verify_numeric_claims: numbers in evidence?
  source_grade_distribution() — quality_guards.grade_source: 1/2/3 tier share of sources
"""

import asyncio
import json
import math
import os
import re
from collections import Counter
from urllib.parse import urlparse


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _extract_domains(urls: list[str]) -> set[str]:
    """Return normalised domain set from a list of URLs (strips www.)."""
    return {urlparse(u).netloc.lower().removeprefix("www.") for u in urls if u}


def as_url_list(sources: list) -> list[str]:
    """Coerce a source pool into plain URL strings.

    ``EvalSample.sources`` may hold URL strings (legacy) or dicts carrying
    ``url``/``raw_url``/``title`` — the structured form is needed by the
    pool-integrity and grading metrics, but the domain-level metrics still
    want bare URLs. Without this, ``urlparse(dict)`` raises
    ``'dict' object has no attribute 'decode'`` and every domain metric is
    silently skipped.
    """
    out: list[str] = []
    for s in sources or []:
        if isinstance(s, str):
            if s:
                out.append(s)
        elif isinstance(s, dict):
            u = s.get("url") or s.get("raw_url") or ""
            if u:
                out.append(str(u))
    return out


def _extract_domains_from_text(text: str) -> set[str]:
    """Scan raw text for URLs and extract their domains."""
    urls = re.findall(r'https?://[^\s\)\]\,\"\'<>]+', text)
    return _extract_domains(urls)


# References chapter heading. Covers English and Chinese synonyms (the writer
# produces Chinese reports by default), bold pseudo-headings (**参考文献**),
# numbered headings (## 12. 信息来源) and parenthesised variants
# (## 参考文献（References）). The parenthesised form matters: missing it leaves
# the reference list inside the "body", so citation_faithfulness counts
# reference entries as uncited body text and the score is silently wrong.
_REF_TITLE_RE = re.compile(
    r"(?im)^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*|__)?[ \t]*"
    r"(?:\d{1,2}[ \t]*[.)、．][ \t]*)?"
    r"(?:参考(?:文献|资料)来?源?|參考文獻|參考資料|资料来源|資料來源"
    r"|信息来源|信息來源|references|bibliography|sources|citations)"
    r"(?:[ \t]*[（(【\[][^）)】\]]{0,20}[）)】\]])?"
    r"(?:[ \t]+[A-Za-z][A-Za-z &/-]{0,20})?"
    r"[ \t]*(?:\*\*|__)?[ \t]*:?[ \t]*$"
)

# A numbered reference entry: "[1] ...", "1. ...", "1、...", "1) ...".
_REF_ENTRY_RE = re.compile(r"^\s*(?:\[(\d{1,3})\]|(\d{1,3})[.)、．])\s*(.+?)\s*$")

# An in-text numeric citation "[n]". The negative lookahead skips markdown
# links "[1](url)" — those are link text, not citation numbers.
_NUM_CITE_RE = re.compile(r"\[(\d{1,3})\](?!\()")


def _parse_json(text: str):
    """Parse JSON from an LLM response, tolerating markdown code fences."""
    text = text.strip()
    match = re.search(r'```(?:json)?\s*([\s\S]+?)\s*```', text)
    if match:
        text = match.group(1)
    return json.loads(text)


def _split_at_references(report: str) -> tuple[str, str]:
    """Split a report into (body, references_section).

    Both single- and multi-agent reports end with a references chapter. That
    list is not evidence the body was written from those sources, so citation
    metrics must look at the body only. Returns (body, refs); refs is "" if
    absent.

    Heading synonyms cover English and Chinese: the researcher writes Chinese
    reports by default (``LANGUAGE=chinese`` in backend/config/settings.py), so
    a English-only pattern silently missed every real report and made
    citation_faithfulness return None. Bold pseudo-headings (**参考文献**) and
    numbered headings (## 12. 信息来源) are accepted too.
    """
    m = _REF_TITLE_RE.search(report)
    if m:
        return report[:m.start()], report[m.start():]
    return report, ""


# ---------------------------------------------------------------------------
# 1. Citation Faithfulness  (Writing Behavior)
# ---------------------------------------------------------------------------

def _strip_code_fences(text: str) -> str:
    """Drop ``` fenced blocks so chart-spec JSON isn't read as prose citations."""
    return re.sub(r"```[\s\S]*?```", "", text or "")


def _body_citation_numbers(body: str) -> set[int]:
    """Numbers cited in the prose via ``[n]``.

    ``[1](url)`` is a markdown link, not a citation number, so it's excluded.
    Fenced code blocks are stripped first to avoid matching JSON arrays.
    """
    return {int(n) for n in _NUM_CITE_RE.findall(_strip_code_fences(body))}


def _parse_reference_entries(refs_section: str) -> list[dict]:
    """Parse the references chapter into ``[{n, text, urls}]``.

    Entry markers accepted: ``[1] ...`` (what the writer emits), ``1. ...``,
    ``1、...``, ``1) ...``. Unnumbered bullets fall back to their position so a
    plain list still yields a usable denominator.
    """
    entries: list[dict] = []
    for line in _strip_code_fences(refs_section).splitlines():
        line = line.strip()
        if not line:
            continue
        m = _REF_ENTRY_RE.match(line)
        if m:
            number = int(m.group(1) or m.group(2))
            text = m.group(3).strip()
        elif line.startswith(("-", "*", "+")):
            number = len(entries) + 1
            text = line.lstrip("-*+ ").strip()
        else:
            continue  # heading or prose, not an entry
        urls = re.findall(r"https?://[^\s\)\]\,\"'<>]+", text)
        entries.append({"n": number, "text": text, "urls": urls})
    return entries


def _numeric_citation_faithfulness(body: str, refs: str) -> dict | None:
    """Faithfulness under a ``[n]`` numbering scheme; None if not applicable.

    This is the regime the writer actually produces (``[1]`` in the prose,
    ``[1] ...`` entries in 参考文献). Comparing *domains* is meaningless here —
    the prose carries numbers, not URLs — so compare entry numbers instead.
    """
    entries = _parse_reference_entries(refs)
    if not entries:
        return None
    cited = _body_citation_numbers(body)
    if not cited:
        return None  # no numeric citations in the prose → not a numbered report

    ref_numbers = {e["n"] for e in entries}
    aligned = cited & ref_numbers
    uncited = [e for e in entries if e["n"] not in cited]

    return {
        "citation_faithfulness": round(len(aligned) / len(ref_numbers), 3),
        "citation_mode":         "numeric",
        "listed_ref_count":      len(ref_numbers),
        "cited_number_count":    len(aligned),
        "listed_only_domains":   sorted({
            urlparse(u).netloc.lower().removeprefix("www.")
            for e in uncited for u in e["urls"] if u
        }),
        "listed_only_refs":      [e["text"][:120] for e in uncited],
        "cited_ref_urls":        sorted({u for e in entries if e["n"] in cited for u in e["urls"]}),
    }


def _legacy_domain_faithfulness(body: str, refs: str) -> dict:
    """Domain-based alignment for link-style reports (``[name](url)`` refs)."""
    cited_domains  = _extract_domains_from_text(body)
    listed_domains = _extract_domains_from_text(refs)

    if listed_domains:
        aligned      = cited_domains & listed_domains
        faithfulness = round(len(aligned) / len(listed_domains), 3)
        listed_only  = sorted(listed_domains - cited_domains)
    else:
        faithfulness = None        # no references section → not applicable
        listed_only  = []

    return {
        "citation_faithfulness": faithfulness,
        "citation_mode":         "domain",
        "listed_ref_count":      len(listed_domains),
        "cited_number_count":    len(cited_domains),
        "listed_only_domains":   listed_only,
        "listed_only_refs":      [],
        "cited_domains":         sorted(cited_domains),
    }


def citation_faithfulness(report: str, source_urls: list[str], context=None) -> dict:
    """
    Alignment between the sources a report CLAIMS to use and the sources it
    actually cites in the prose.

        citation_faithfulness = (refs actually cited in the body) / (refs listed)

      1.0  = every entry in the trailing references chapter is cited somewhere
             in the body
      low  = many references are listed but never cited in the prose
             (decorative / unused citations — a self-consistency failure)
      None = the report has no references chapter to compare against

    Two citation regimes are handled, detected from the report itself:

    - **numeric** — the writer emits ``[1]`` in the prose and ``[1] ...`` in
      the 参考文献 chapter. Entries are matched by number. This is what the
      researcher actually produces, and it's why a domain-based comparison
      returned None/0 for real reports: their prose carries numbers, not URLs.
    - **domain** — link-style reports that put a URL in the prose and a URL in
      the reference list. Entries are matched by domain (legacy behaviour).

    This measures the LLM's citation discipline (does it use what it claims to
    use?), NOT whether the content is correct — that is unsupported_claim's job.

    Also returns `citation_coverage` as a DESCRIPTIVE statistic (not a quality
    score): of the sources actually used in research, how many are cited in the
    body. A low coverage can simply mean the agent sensibly discarded sources,
    so it should not be read as a quality signal on its own.

    Args:
        report:      Full markdown report text.
        source_urls: URLs from researcher.get_source_urls().
        context:     Raw context from researcher.conduct_research() (str or list);
                     when provided, coverage denominator = sources that made it
                     into context (relevance-filtered).
    """
    source_domains = _extract_domains(as_url_list(source_urls))

    body, refs = _split_at_references(report)

    numeric = _numeric_citation_faithfulness(body, refs)
    core    = numeric or _legacy_domain_faithfulness(body, refs)

    # --- Coverage (descriptive only) ---
    if numeric:
        # Numbers resolve to ref URLs; compare the domains of cited refs.
        cited_domains = _extract_domains(numeric.pop("cited_ref_urls"))
    else:
        cited_domains = _extract_domains_from_text(body)

    if context:
        context_text = context if isinstance(context, str) else json.dumps(context)
        used_domains = _extract_domains_from_text(context_text) & source_domains
    else:
        used_domains = source_domains
    covered  = cited_domains & used_domains
    coverage = round(len(covered) / len(used_domains), 3) if used_domains else None

    return {
        **core,
        "citation_coverage":     coverage,       # descriptive, NOT a quality score
        "uncited_used_domains":  sorted(used_domains - cited_domains),
    }


# ---------------------------------------------------------------------------
# 2. Source Diversity
# ---------------------------------------------------------------------------

def source_diversity(source_urls: list[str]) -> dict:
    """
    Domain variety measured by ratio and Shannon entropy.

    diversity_ratio = unique domains / total sources  (0–1)
    domain_entropy  = Shannon entropy over domain distribution
                      (higher = more evenly spread, no single domain dominates)
    """
    if not source_urls:
        return {
            "total_sources":   0,
            "unique_domains":  0,
            "diversity_ratio": 0.0,
            "domain_entropy":  0.0,
            "top_domains":     [],
        }

    source_urls = as_url_list(source_urls)
    domains = [urlparse(u).netloc.lower().removeprefix("www.") for u in source_urls if u]
    counts  = Counter(domains)
    total   = len(domains)
    unique  = len(counts)

    entropy = -sum((c / total) * math.log2(c / total) for c in counts.values())

    # diversity_ratio = unique_domains / total_sources
    # Shannon Entropy = -sum((c/total) * log2(c/total) for c in counts.values())
    return {
        "total_sources":   total,
        "unique_domains":  unique,
        "diversity_ratio": round(unique / total, 3),
        "domain_entropy":  round(entropy, 3),
        "top_domains":     counts.most_common(3),
    }


# ---------------------------------------------------------------------------
# 3. Source Authority
# ---------------------------------------------------------------------------

_HIGH_AUTHORITY_DOMAINS = {
    "nature.com", "science.org", "cell.com", "thelancet.com",
    "nejm.org", "pubmed.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov",
    "arxiv.org", "scholar.google.com", "jstor.org", "ssrn.com",
    "plos.org", "biorxiv.org", "medrxiv.org",
    "who.int", "un.org", "imf.org", "worldbank.org",
    "oecd.org", "wto.org", "europa.eu",
    "britannica.com",
}

_MAJOR_NEWS_DOMAINS = {
    "bbc.com", "bbc.co.uk", "reuters.com", "apnews.com",
    "nytimes.com", "theguardian.com", "washingtonpost.com",
    "wsj.com", "economist.com", "ft.com", "bloomberg.com",
    "npr.org", "pbs.org", "aljazeera.com",
}

_LLM_AUTHORITY_PROMPT = """
You are a research source evaluator.

Rate the authority of each domain below as a research source on a scale of 0.0 to 1.0.
Consider whether it is a known academic journal, government body, established news outlet,
professional organization, or specialized expert source.

Domains:
{domains}

Return ONLY a JSON array in this exact format, one entry per domain:
[{{"domain": "example.com", "score": 0.7, "reason": "established tech news outlet"}}]
""".strip()


# Score bands for the product's own three-tier source grading. Sharing these
# bands with ``backend.stages.quality_guards.grade_source`` is what makes
# ``source_authority`` and ``source_grade_tier1`` tell the same story: before
# this, a Chinese brokerage report (pdf.dfcfw.com) and a Zhihu column
# (zhuanlan.zhihu.com) both fell into the "defer to the LLM" bucket and came
# back at the same ~0.4-0.5, so the metric could not distinguish a research
# report from a personal opinion piece.
GRADE_SCORE_BANDS = {"1": 0.9, "2": 0.55, "3": 0.15}


def _score_domain(domain: str):
    """High-confidence rule match only.

    Returns (score, tier) for domains we can score reliably by rule, or None to
    signal the domain should be deferred to the LLM.

    The product's own grader runs first: ``grade_source`` already encodes
    "government / regulator / academic / brokerage research / industry
    association = tier 1" for Chinese industry sources, which the English-only
    whitelists below cannot express. Delegating to it also keeps the eval and
    the runtime pipeline from drifting apart.

    NOTE: .com / .org are intentionally NOT blanket-scored. Many high-authority
    sources live on .com/.org (e.g. sciencedirect.com, bmj.com), so a blanket
    ".com → 0.5" rule misclassifies them as low-authority and, critically,
    prevents them from ever reaching the LLM scorer. Unknown domains stay
    deferred.
    """
    d = domain.lower().removeprefix("www.")
    if d.endswith(".gov"):           return 1.0, "government"
    if d.endswith(".edu"):           return 0.9, "academic-edu"
    if d in _HIGH_AUTHORITY_DOMAINS: return 0.9, "high-authority"
    if d in _MAJOR_NEWS_DOMAINS:     return 0.8, "major-news"
    if "wikipedia.org" in d:         return 0.75, "wikipedia"

    try:
        from backend.stages.quality_guards import grade_source
    except Exception:                # product module unavailable → keep old path
        return None
    try:
        graded = grade_source(f"https://{d}/")
    except Exception:
        return None
    grade = graded.get("grade")
    if grade not in GRADE_SCORE_BANDS:
        return None
    # ``matched`` is "default" for a host the product has never seen. Scoring it
    # here would end the deferral and flatten every unknown .com to 0.55, so an
    # unrecognised host stays deferred to the LLM.
    if graded.get("matched") == "default":
        return None
    return GRADE_SCORE_BANDS[grade], f"product-tier{grade}"


def _fallback_score(domain: str) -> tuple[float, str]:
    """Rule-only score for deferred domains when no grader_model is available."""
    d = domain.lower().removeprefix("www.")
    if d.endswith(".org"): return 0.65, "nonprofit-org"
    if d.endswith(".com"): return 0.5,  "commercial"
    return 0.4, "unknown"


async def _llm_score_domains(domains: list[str], grader_model) -> list[dict]:
    prompt = _LLM_AUTHORITY_PROMPT.format(
        domains="\n".join(f"- {d}" for d in domains)
    )
    try:
        resp    = await grader_model.ainvoke(prompt)
        results = _parse_json(resp.content)
        return [
            {"domain": r["domain"], "score": float(r["score"]), "tier": f"llm:{r.get('reason','')}"}
            for r in results
        ]
    except Exception:
        return [{"domain": d, "score": 0.4, "tier": "unknown"} for d in domains]


async def source_authority(source_urls: list[str], grader_model=None) -> dict:
    """
    Average authority score per source domain (0.0–1.0).

    High-confidence rule tiers: .gov=1.0, .edu=0.9, known academic/news=0.8-0.9,
    wikipedia=0.75. Everything else (.com, .org, unknown TLDs) is deferred to a
    single batched LLM call when grader_model is provided — this is what lets
    sources like sciencedirect.com or bmj.com be recognised as high-authority.
    Without a grader_model, deferred domains fall back to .org=0.65 / .com=0.5 / 0.4.
    """
    if not source_urls:
        return {"avg_authority_score": 0.0, "breakdown": []}

    source_urls = as_url_list(source_urls)
    domains = [urlparse(u).netloc.lower().removeprefix("www.") for u in source_urls if u]

    breakdown = []
    deferred  = []
    for domain in domains:
        match = _score_domain(domain)
        if match is not None:
            score, tier = match
            breakdown.append({"domain": domain, "score": score, "tier": tier})
        else:
            deferred.append(domain)

    if deferred:
        score_map = {}
        if grader_model:
            # Batch-score unique deferred domains in a single LLM call.
            scored    = await _llm_score_domains(sorted(set(deferred)), grader_model)
            score_map = {s["domain"]: s for s in scored}
        for domain in deferred:
            entry = score_map.get(domain)
            if entry is None:
                fb_score, fb_tier = _fallback_score(domain)
                entry = {"domain": domain, "score": fb_score, "tier": fb_tier}
            breakdown.append(dict(entry))

    if not breakdown:
        return {"avg_authority_score": 0.0, "breakdown": []}

    avg = sum(b["score"] for b in breakdown) / len(breakdown)

    return {
        "avg_authority_score": round(avg, 3),
        "breakdown": sorted(breakdown, key=lambda x: -x["score"]),
    }


# ---------------------------------------------------------------------------
# 4. Subtopic Coverage
# ---------------------------------------------------------------------------

_SUBTOPICS_PROMPT = """
You are a research quality evaluator.

List the key subtopics that a comprehensive research report on the following
question must cover to be considered thorough.

Guidelines for choosing how many subtopics to list:
- Narrow or specific questions (e.g. a single fact, date, or person): 2-3 subtopics
- Moderate questions (e.g. a process, event, or comparison): 4-5 subtopics
- Broad or complex questions (e.g. a trend, field, or multi-factor topic): 6-7 subtopics

Return ONLY a JSON array of short subtopic strings (3-6 words each).
Do not include any explanation or extra text.

Question: {query}
""".strip()

_COVERAGE_ONE_PROMPT = """
You are a research quality evaluator.

Decide whether the single subtopic below is clearly and substantively addressed
in the research report (not merely mentioned in passing).

Subtopic: {subtopic}

Report:
{report}

Return ONLY a JSON object: {{"covered": true}} or {{"covered": false}}.
""".strip()

# A brief (simple-depth) report is a condensed industry overview, so judging it
# by the deep-report bar ("not merely mentioned in passing") penalises it for
# being brief rather than for missing content: a 5k-character brief legitimately
# states a subtopic's headline number or mechanism in one sentence. The rubric
# below asks the same question at the brief's own scope.
_COVERAGE_ONE_BRIEF_PROMPT = """
You are a research quality evaluator.

This is a CONDENSED industry brief, not a full deep-dive report. Decide whether
the single subtopic below is addressed in the brief. It counts as covered once
the brief gives the key figure, the key entity, or the key mechanism for it —
one or two sentences is enough. Answer false only when the brief never
addresses the subtopic, or name-drops the term with no content behind it.

Subtopic: {subtopic}

Brief:
{report}

Return ONLY a JSON object: {{"covered": true}} or {{"covered": false}}.
""".strip()

# Reports run ~5k-12k characters; a 12k window silently cut the tail of the
# longest ones (+2k chars was measured), and any subtopic discussed only there
# scored as missing.
_REPORT_WINDOW = 20000


async def _check_one_subtopic(
    subtopic: str, report: str, grader_model, depth: str = "deep"
) -> bool:
    """Judge a single subtopic's coverage independently (no batch effects)."""
    prompt = _COVERAGE_ONE_BRIEF_PROMPT if depth == "simple" else _COVERAGE_ONE_PROMPT
    try:
        resp   = await grader_model.ainvoke(
            prompt.format(subtopic=subtopic, report=report[:_REPORT_WINDOW]))
        result = _parse_json(resp.content)
        return bool(result.get("covered", False))
    except Exception:
        return False


async def subtopic_coverage(
    query: str, report: str, grader_model, subtopics=None, depth: str = "deep"
) -> dict:
    """
    LLM-judged coverage of expected subtopics (~2 calls, ~$0.02/query).

    Step 1: generate expected subtopics for the query (adaptive count).
    Step 2: check which subtopics the report covers.

    `subtopics`: optional pre-generated subtopic list. When provided, step 1 is
    skipped and coverage is judged against these exact subtopics — this fixes the
    subtopic set across calls (e.g. for perturbation testing, so coverage isn't
    confounded by re-generation drift).

    `depth`: ``deep`` or ``simple``. A brief is judged at its own scope (a
    headline figure or one sentence on the subtopic counts), so the metric
    measures omission instead of length.
    """
    if subtopics is None:
        try:
            resp1     = await grader_model.ainvoke(_SUBTOPICS_PROMPT.format(query=query))
            subtopics = _parse_json(resp1.content)
        except Exception:
            return {
                "expected_subtopics":     [],
                "covered":                [],
                "missing":                [],
                "subtopic_coverage_rate": None,
                "error":                  "Failed to parse subtopics from LLM",
            }

    # Judge each subtopic INDEPENDENTLY (one call each, concurrent) so a
    # subtopic's verdict isn't swayed by the others in the same batch.
    flags   = await asyncio.gather(
        *(_check_one_subtopic(s, report, grader_model, depth) for s in subtopics)
    )
    covered = [s for s, ok in zip(subtopics, flags) if ok]
    missing = [s for s, ok in zip(subtopics, flags) if not ok]

    total = len(subtopics)
    return {
        "expected_subtopics":     subtopics,
        "covered":                covered,
        "missing":                missing,
        "subtopic_coverage_rate": round(len(covered) / total, 3) if total else 0.0,
    }


# ---------------------------------------------------------------------------
# 5. Unsupported Claim Rate
# ---------------------------------------------------------------------------

_EXTRACT_CLAIMS_PROMPT = """
You are a fact-checking assistant.

Extract specific, verifiable factual claims from the research report below.
Focus on concrete statements: dates, numbers, names, causal relationships, statistics.
Exclude: opinions, vague generalisations, hedged statements, and section summaries.

Keep forecast statements when they carry a number, but tag them — the report
cannot be penalised for a labelled projection the same way it is for an
invented fact:
- Is the statement framed as a forecast/scenario for a future period
  ("预计 2030 年达到 X"、"到 2030 年 CAGR 为 Y%"、"if ..., then ... by 2030")?
  → set "projected": true
- Otherwise → set "projected": false
A number is NOT projected merely because it is a growth rate; it is projected
only when the period it describes lies in the future.

Guidelines for how many claims to extract:
- Short or narrow reports: 3-5 claims
- Typical research reports: 6-8 claims
- Long or multi-topic reports: up to 10 claims

Report (first 3000 characters):
{report}

Return ONLY a JSON array of objects like
[{{"claim": "...", "projected": false}}], no explanation or extra text.
""".strip()

_VERIFY_CLAIMS_PROMPT = """
You are a fact-checking assistant.

For each claim below, assign a credibility score (0.0–1.0) based on
how well the source context supports it.

Scoring rules:

score = 1.0  →  "supported"
  The context directly and explicitly states the claim.
  This is the ONLY valid score for claims containing specific data:
  numbers, percentages, dates, statistics, version numbers, or named figures.

score = 0.3–0.9  →  "inferred"
  The claim is a reasonable synthesis drawn from multiple parts of the context,
  but no single source states it explicitly.
  Only applicable to conceptual or summary statements — NEVER to data claims.
  Score higher when more authoritative sources (3+) support the inference (→ 0.75–0.9).
  Score lower when only 1–2 commercial sources loosely imply it (→ 0.3–0.5).

score = 0.5  →  "projected"
  The claim forecasts a future period (预计/到 20XX 年/CAGR ...). A forecast can
  never be "supported" — no source can state a future number. Use 0.5 when the
  forecast's baseline is consistent with the context, and 0.0 when even the
  baseline contradicts it. Never treat a projection as fabrication on its own.

score = 0.0  →  "unsupported"
  No traceable basis in context, contradicted, or specific data not found in context.

Important: do not use your own knowledge — only use the provided context.
Any historical/current claim with a specific number, date, or statistic not in
the context → score 0.0. Future-period forecasts follow the "projected" rule.

Claims:
{claims}

Source context (first 4000 characters):
{context}

Return ONLY a JSON array, one object per claim:
[
  {{"claim": "...", "category": "supported",   "score": 1.0,  "reason": "..."}},
  {{"claim": "...", "category": "inferred",    "score": 0.75, "reason": "..."}},
  {{"claim": "...", "category": "projected",   "score": 0.5,  "reason": "..."}},
  {{"claim": "...", "category": "unsupported", "score": 0.0,  "reason": "..."}}
]
""".strip()


# Evidence budget handed to the verifier. The old code passed the first 4000
# characters of the context, but a real research context is ~40k characters —
# so ~90% of the evidence was invisible and correctly-cited numbers were
# scored "unsupported" (an invented number and a real number that happens to
# sit late in the context looked identical to the grader). Instead of blind
# truncation, the verifier now gets the passage that actually mentions the
# claim's own numbers/terms.
VERIFY_CONTEXT_BUDGET = int(os.getenv("EVAL_VERIFY_CONTEXT_CHARS", "6000"))
_CLAIM_CONTEXT_WINDOW = 1200  # chars around each matched anchor

# How many claims to verify per report. Verification is one LLM call per claim,
# so it is the single most expensive part of grading — and its cost is linear
# in this number. 10 was the old ceiling and an unnecessary one: the extractor
# pads the tail with low-value claims (projected restatements, section-level
# summaries) that a 6-claim sample rarely includes. Sampling evenly across the
# list keeps early and late report sections represented, which matters because
# the extractor reads the report in order.
MAX_VERIFY_CLAIMS = int(os.getenv("EVAL_MAX_VERIFY_CLAIMS", "6"))


def _anchor_tokens(claim: str) -> list[str]:
    """Distinctive tokens from a claim, best identifiers first.

    Numbers with a unit/decimal and long CJK terms identify a passage far
    better than a bare year ("2022") or a common word ("产能"). Sorting by
    specificity matters: the window budget is small, so a generic token chosen
    first can crowd out the one token that would have located the evidence.
    """
    raw = re.findall(r"\d+(?:\.\d+)?%?|[A-Za-z]{2,}|[\u4e00-\u9fa5]{2,8}", claim)
    scored: list[tuple[int, str]] = []
    for token in set(raw):
        score = len(token)
        if re.fullmatch(r"(?:19|20)\d{2}", token):
            score -= 3          # a bare year matches almost every paragraph
        elif re.fullmatch(r"\d+", token):
            score -= 4          # a bare integer is weak on its own
        elif re.fullmatch(r"\d+(?:\.\d+)?%", token):
            score += 2          # percentages are distinctive
        scored.append((score, token))
    return [t for _, t in sorted(scored, reverse=True)[:12]]


def _relevant_evidence(claim: str, context_text: str, budget: int | None = None) -> str:
    """Pick the context passages most likely to support or refute ``claim``.

    A claim about "15.62 万元/吨" can only be checked against the paragraph that
    contains that number; handing the grader an unrelated opening section
    guarantees a false "unsupported". This extracts the passages around the
    claim's distinctive tokens and falls back to a head slice when nothing
    matches (a claim built entirely from generic words has no anchor to find).

    Every anchor token gets one window *before* any token gets a second one, so
    a frequent word cannot consume the whole budget on its first recurrence.
    """
    budget = budget or VERIFY_CONTEXT_BUDGET
    if len(context_text) <= budget:
        return context_text

    tokens = _anchor_tokens(claim)
    if not tokens:
        return context_text[:budget]

    # Paragraph-level retrieval, not fixed windows: a claim's tokens can be
    # thousands of characters apart in a real context ("硅料五虎" and its five
    # company names sit in different sentences), so a fixed-width window around
    # one hit cannot contain them all. Ranking whole paragraphs by how many
    # distinct anchor tokens they carry degrades gracefully instead.
    blocks = [b for b in re.split(r"\n{2,}|(?<=[。！？])\s*", context_text) if b.strip()]
    if not blocks:
        return context_text[:budget]

    scored = sorted(
        ((sum(1 for t in tokens if t in b), i) for i, b in enumerate(blocks)),
        key=lambda pair: (-pair[0], pair[1]),
    )
    parts: list[str] = []
    used = 0
    for score, idx in scored:
        if score == 0 or used >= budget:
            break
        snippet = blocks[idx]
        if used + len(snippet) > budget:
            snippet = snippet[: budget - used]
        parts.append(snippet)
        used += len(snippet)
    return "\n…\n".join(parts) or context_text[:budget]


async def _verify_one_claim(claim: str, context_text: str, grader_model) -> dict:
    """Score a single claim independently against the context (no batch effects)."""
    try:
        resp   = await grader_model.ainvoke(
            _VERIFY_CLAIMS_PROMPT.format(
                claims=json.dumps([claim], ensure_ascii=False),
                context=_relevant_evidence(claim, context_text),
            )
        )
        result = _parse_json(resp.content)
        if isinstance(result, list) and result:
            return result[0]
        if isinstance(result, dict):
            return result
    except Exception:
        pass
    return {"claim": claim, "category": "unsupported", "score": 0.0,
            "reason": "verification failed"}


def _normalize_extracted_claims(raw) -> tuple[list[str], dict[str, bool]]:
    """Normalize the extraction step's output to (claim strings, projected flags).

    Accepts both the legacy format (a list of strings) and the current format
    (objects with ``claim`` / ``projected``), so a grader that ignores the new
    schema still produces a usable claim set.
    """
    claims: list[str] = []
    projected: dict[str, bool] = {}
    for item in raw or []:
        if isinstance(item, str):
            text = item.strip()
            flag = False
        elif isinstance(item, dict):
            text = str(item.get("claim") or item.get("text") or "").strip()
            flag = bool(item.get("projected"))
        else:
            continue
        if not text or text in projected:
            continue
        claims.append(text)
        projected[text] = flag
    return claims, projected


def _sample_claims(claims: list[str], limit: int) -> list[str]:
    """Take at most ``limit`` claims, spread evenly across the extracted list.

    Verification is one call per claim, so this number *is* the grading bill.
    Taking the first N would bias every report toward whatever the extractor
    listed first (usually the opening section's market-size figures), so a
    defect discussed only in the later sections would never be sampled. Even
    spacing keeps the whole report represented at a fraction of the cost.
    """
    if limit <= 0 or len(claims) <= limit:
        return list(claims)
    step = len(claims) / limit
    picked = [claims[int(i * step)] for i in range(limit)]
    # Indices are strictly increasing for step > 1, so no duplicates; guard
    # against a different claim text collapsing to the same slot at the tail.
    seen: set[str] = set()
    out: list[str] = []
    for c in picked:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


async def unsupported_claim(report: str, context, grader_model, claims=None) -> dict:
    """
    Claim-level credibility scoring (~$0.02/query, 1 call per claim).

    Step 1: extract 3-10 verifiable claims, tagging future-period forecasts.
    Step 2: score each claim as supported (1.0), inferred (0.3-0.9),
            projected (0.5), or unsupported (0.0).

    Data claims (numbers/dates/stats) are strictly supported or unsupported —
    never inferred. A *labelled forecast* is scored ``projected`` rather than
    unsupported: no source can state a future number, so penalising it as
    fabrication would punish exactly the forward-looking analysis a research
    report is supposed to contain. ``projected_claim_rate`` reports how much of
    the report rests on forecasts, so a report that is mostly projection is
    visible instead of being silently rewarded.

    Returns avg_claim_score (overall credibility), unsupported_claim_rate (hard
    failures only), inferred_claim_rate, projected_claim_rate, and per-claim
    breakdown.

    `claims`: optional pre-extracted claim list. When provided, the extraction
    step is skipped and these exact claims are scored — this fixes the claim set
    across calls (e.g. for perturbation testing, so scoring isn't confounded by
    re-extraction drift).
    """
    context_text = context if isinstance(context, str) else json.dumps(context)

    projected_flags: dict[str, bool] = {}
    if claims is None:
        try:
            resp1  = await grader_model.ainvoke(_EXTRACT_CLAIMS_PROMPT.format(report=report[:12000]))
            claims, projected_flags = _normalize_extracted_claims(_parse_json(resp1.content))
        except Exception as e:
            return {
                "total_claims": 0, "avg_claim_score": None,
                "unsupported_claim_rate": None, "inferred_claim_rate": None,
                "projected_claim_rate": None,
                "breakdown": [], "error": f"Claim extraction failed: {e}",
            }

    if not claims:
        return {
            "total_claims": 0, "avg_claim_score": 0.0,
            "unsupported_claim_rate": 0.0, "inferred_claim_rate": 0.0,
            "projected_claim_rate": 0.0,
            "breakdown": [],
        }

    # Score each claim INDEPENDENTLY (one LLM call per claim, run concurrently).
    # Batch scoring let a corrupted/absurd claim shift the model's judgement of
    # unrelated claims in the same batch — so a claim's score depended on its
    # batch-mates. Independent scoring makes each claim's score self-contained.
    verify_set = _sample_claims(claims, MAX_VERIFY_CLAIMS)
    scored_claims = await asyncio.gather(
        *(_verify_one_claim(c, context_text, grader_model) for c in verify_set)
    )

    # The verify step may omit the category; fall back to the extraction tag so
    # a forecast is not silently counted as fabrication, and so a claim can never
    # fall out of every bucket (which would shrink the denominator).
    for c in scored_claims:
        if not c.get("category"):
            c["category"] = "projected" if projected_flags.get(c.get("claim")) else "unsupported"
        elif c["category"] == "unsupported" and projected_flags.get(c.get("claim")):
            # Extraction said forecast, verification said unsupported: a forecast
            # with no traceable baseline is still not a fabrication claim.
            c["category"] = "projected"

    supported_l   = [c for c in scored_claims if c.get("category") == "supported"]
    inferred_l    = [c for c in scored_claims if c.get("category") == "inferred"]
    projected_l   = [c for c in scored_claims if c.get("category") == "projected"]
    unsupported_l = [c for c in scored_claims if c.get("category") == "unsupported"]

    total     = len(scored_claims)
    avg_score = round(sum(float(c.get("score", 0.0)) for c in scored_claims) / total, 3) if total else 0.0

    return {
        "total_claims":           total,
        "supported_count":        len(supported_l),
        "inferred_count":         len(inferred_l),
        "projected_count":        len(projected_l),
        "unsupported_count":      len(unsupported_l),
        "avg_claim_score":        avg_score,
        "unsupported_claim_rate": round(len(unsupported_l) / total, 3) if total else 0.0,
        "inferred_claim_rate":    round(len(inferred_l)    / total, 3) if total else 0.0,
        "projected_claim_rate":   round(len(projected_l)   / total, 3) if total else 0.0,
        "breakdown": [
            {
                "claim":    c.get("claim"),
                "category": c.get("category"),
                "score":    float(c.get("score", 0.0)),
                "reason":   c.get("reason", ""),
            }
            for c in scored_claims
        ],
    }


# ---------------------------------------------------------------------------
# 6. Structure Compliance  (reuses the product's own report_spec)
# ---------------------------------------------------------------------------

def _report_headings(report: str) -> list[str]:
    """Markdown headings (h1–h4) from a report, without the leading hashes."""
    heads = []
    for line in (report or "").splitlines():
        m = re.match(r"^\s{0,3}(#{1,4})\s+(.+?)\s*#*\s*$", line)
        if m:
            heads.append(m.group(2).strip())
    return heads


def structure_compliance(report: str, depth: str = "deep") -> dict:
    """Does the report match the product's own chapter skeleton? ($0)

    Delegates to ``backend.report_spec.check_report`` so the eval and the product
    judge structure by the same rules — the eval must not invent a second
    notion of "well-structured".

    ``check_report`` separates hard invariants (摘要/核心结论/参考文献) from the
    industry-skeleton topics (市场规模/竞争格局…). Only the invariants decide
    ``ok``; the skeleton is reported as ``coverage``, because a non-industry
    query can legitimately use other chapter names.

    Args:
        report: markdown report.
        depth: ``deep`` or ``simple`` — selects which skeleton to compare against.

    Returns:
        ``{"structure_ok", "invariant_rate", "skeleton_coverage", "missing",
        "suggested", "depth"}``; ``structure_ok`` is the primary score input.
    """
    from backend.report_spec import check_report

    heads = _report_headings(report)
    body = report or ""
    result = check_report(
        headings=heads,
        has_summary=bool(re.search(r"^\s{0,3}#{1,4}\s*.*(执行摘要|摘要|executive summary)", body, re.I | re.M)),
        has_takeaways=bool(re.search(r"^\s{0,3}#{1,4}\s*.*(核心结论|关键结论|key (findings|takeaways))", body, re.I | re.M)),
        has_references=bool(re.search(r"^\s{0,3}#{1,4}\s*.*(参考文献|参考资料|资料来源|信息来源|references|bibliography|sources)", body, re.I | re.M)),
        depth=depth,
    )
    invariants = result["invariants"]
    kept = sum(1 for i in invariants if i["ok"])
    return {
        "structure_ok":   bool(result["ok"]),
        "invariant_rate": round(kept / len(invariants), 3) if invariants else 0.0,
        "skeleton_coverage": result["coverage"],
        "missing":        result["missing"],
        "suggested":      result["suggested"],
        "depth":          depth,
    }


# ---------------------------------------------------------------------------
# 7. Citation Pool Integrity  (reuses quality_guards.validate_citations)
# ---------------------------------------------------------------------------

def citation_pool_integrity(report: str, sources: list) -> dict:
    """Are the cited references backed by the retrieved pool? ($0)

    Stronger than ``citation_faithfulness``, which only catches "listed but never
    cited". This delegates to ``backend.stages.quality_guards.validate_citations``
    and additionally catches:

    - ``[n]`` in the body with no matching reference entry (编号越界 → 疑似编造引用)
    - a reference URL that is not in the evidence pool at all (致命)
    - same-domain-different-path (可修，待人工确认)

    Args:
        report: markdown report.
        sources: pool entries — either URL strings or dicts with ``url``/``raw_url``.

    Returns:
        ``{"citation_integrity", "fatal_count", "fixable_count", "total_refs"}``
        where ``citation_integrity`` = 1 - (fatal+fixable)/max(total_refs,1).

    Note: the writer sometimes emits two references chapters (e.g.
    ``## 信息来源`` and ``## 参考文献``) holding identical entries. Parsing the
    whole trailing section then double-counts every ref, which doubled
    ``total_refs`` and made uncited-entry ratios meaningless. Entries are
    de-duplicated by reference number here, matching what
    ``citation_faithfulness`` already does with a number set.
    """
    from backend.stages.quality_guards import validate_citations

    body, refs_section = _split_at_references(report or "")
    entries = _parse_reference_entries(refs_section)
    seen: set[int] = set()
    deduped: list[dict] = []
    for e in entries:
        if e["n"] in seen:
            continue
        seen.add(e["n"])
        deduped.append(e)
    refs = [{"n": e["n"], "text": e["text"], "url": (e["urls"] or [""])[0]}
            for e in deduped]
    pool = [{"url": s, "raw_url": s} if isinstance(s, str) else s
            for s in (sources or []) if s]

    check = validate_citations(body, refs, pool)
    total = max(check["total_refs"], 1)
    bad = check["fatal_count"] + check["fixable_count"]
    return {
        "citation_integrity": round(max(0.0, 1 - bad / total), 3),
        "citation_ok":        bool(check["ok"]),
        "fatal_count":        check["fatal_count"],
        "fixable_count":      check["fixable_count"],
        "total_refs":         check["total_refs"],
        "cited_count":        check["total_cited"],
        "fatal_issues":       check["fatal"][:10],
        "fixable_issues":     check["fixable"][:10],
    }


# ---------------------------------------------------------------------------
# 8. Numeric Claim Support  (reuses quality_guards.verify_numeric_claims)
# ---------------------------------------------------------------------------

def numeric_claim_support(report: str, context, claims: list[str] | None = None) -> dict:
    """Do the numbers in the report appear in the evidence pool? ($0)

    This is the metric that catches fabricated figures. ``unsupported_claim``
    relies on an LLM extracting 3–10 claims and explicitly excludes hedged /
    projection statements, so a whole invented forecast section can slip through.
    A mechanical number check has no such blind spot: if 1,300 / 1,800 / 2,400
    do not occur in the evidence at all, they were invented.

    Delegates to ``backend.stages.quality_guards.verify_numeric_claims``, whose
    verdicts are ``supported`` / ``partial`` / ``insufficient`` / ``qualitative``.

    Args:
        report: markdown report (used to pull numeric-bearing sentences when
            ``claims`` is not supplied).
        context: evidence pool — the scraped source text.
        claims: optional pre-extracted claims; when omitted, numeric-bearing
            lines are pulled straight from the report.

    Returns:
        ``{"numeric_support", "supported_count", "partial_count",
        "insufficient_count", "qualitative_count", "unsupported_numbers"}``
        where ``numeric_support`` = (supported + 0.5*partial) / scored.
    """
    from backend.stages.quality_guards import verify_numeric_claims

    context_text = context if isinstance(context, str) else json.dumps(context or "")
    if not context_text.strip():
        return skipped("no source context available")

    if claims is None:
        # Sentences carrying a digit, with markdown/citation noise stripped.
        candidates = []
        for line in _strip_code_fences(report or "").splitlines():
            line = re.sub(r"^\s{0,3}#{1,6}\s*", "", line).strip()
            line = re.sub(r"\[[\d,\s]{1,10}\]", "", line).strip()
            if len(line) >= 12 and re.search(r"\d", line):
                candidates.append(line)
        claims = candidates[:20]

    if not claims:
        return skipped("no numeric claims found in report")

    check = verify_numeric_claims(claims, [context_text])
    supported = check["supported_count"]
    partial = check["partial_count"]
    scored = supported + partial + check["insufficient_count"]
    unsupported_numbers = sorted({
        n for c in check["claims"] for n in (c.get("missing") or [])
    })

    return {
        "numeric_support":     round((supported + 0.5 * partial) / scored, 3) if scored else None,
        "supported_count":     supported,
        "partial_count":       partial,
        "insufficient_count":  check["insufficient_count"],
        "qualitative_count":   check["qualitative_count"],
        "checked_claims":      len(claims),
        "unsupported_numbers": unsupported_numbers[:20],
    }


# ---------------------------------------------------------------------------
# 9. Source Grade Distribution  (reuses quality_guards.grade_source)
# ---------------------------------------------------------------------------

def source_grade_distribution(sources: list) -> dict:
    """Share of tier-1 (authoritative) sources under the product's own rules. ($0)

    ``source_authority`` uses the eval's own domain regex; the product uses a
    different, three-tier table in ``quality_guards`` (1 级权威 / 2 级参考 /
    3 级拒收). Measuring both would report two different numbers for "source
    quality". This one asks the question the product asks: what fraction of the
    evidence pool is tier 1, and is anything tier 3 (reject) still present?

    Args:
        sources: pool entries — URL strings or dicts with ``url``/``raw_url``.

    Returns:
        ``{"tier1_share", "tier3_share", "grade_counts", "total_sources",
        "unclassified_share"}``. ``unclassified_share`` is the fraction of hosts
        the product has no rule for (``matched == "default"``): it separates "the
        retriever never surfaced an authoritative source" from "the grading table
        failed to recognise one". Without it a 0.0 tier1 share is ambiguous.
    """
    from backend.stages.quality_guards import grade_source

    counts = {"1": 0, "2": 0, "3": 0}
    unclassified = 0
    for s in sources or []:
        url = s if isinstance(s, str) else (s.get("url") or s.get("raw_url") or "")
        if not url:
            continue
        graded = grade_source(url)
        grade = str(graded.get("grade") or "2")
        counts[grade if grade in counts else "2"] += 1
        if graded.get("matched") == "default":
            unclassified += 1
    total = sum(counts.values())
    if not total:
        return skipped("no sources to grade")
    return {
        "tier1_share":          round(counts["1"] / total, 3),
        "tier3_share":          round(counts["3"] / total, 3),
        "grade_counts":         dict(counts),
        "total_sources":        total,
        "unclassified_share":   round(unclassified / total, 3),
    }


# ---------------------------------------------------------------------------
# 10. Golden Anchors  (dataset-supplied ground truth, not LLM-generated)
# ---------------------------------------------------------------------------

def _norm_text(text: str) -> str:
    """Lower-case and collapse whitespace/punctuation for anchor matching."""
    t = (text or "").lower()
    t = re.sub(r"[\s\u3000]+", "", t)
    return t


def _anchor_variants(fact: str) -> list[str]:
    """Split an anchor on ``|`` into accepted spellings of the same fact.

    Some domain facts have two equally canonical writings (``产能利用率`` /
    ``开工率`` in the polysilicon industry, ``颗粒硅`` / ``流化床法`` for the same
    process). A single literal anchor then scores a correct report as a miss for
    a wording choice, not for an omission. Alternates are for *the same fact
    spelled differently* — never for a weaker neighbouring claim, which would
    make the anchor stop measuring presence.
    """
    parts = [p.strip() for p in str(fact).split("|")]
    return [p for p in parts if p]


def golden_fact_recall(report: str, golden_facts: list[str]) -> dict:
    """Share of hand-written anchor terms that actually appear in the report. ($0)

    This is the ground-truthed counterpart to ``subtopic_coverage``. That metric
    asks an LLM "which subtopics does this report cover", so the denominator is
    regenerated per call and two runs of the same query are not comparable.
    Here the denominator is fixed in the dataset row — the same report always
    scores against the same anchors.

    Matching is deliberately literal (case- and whitespace-insensitive substring)
    because the anchors are domain terms with a canonical spelling
    (``TOPCon``, ``CDMO``, ``库卡``). It measures *presence*, not
    *correctness* — a report can mention ``PERC`` while misstating it, which is
    why ``forbidden_claim_hit`` exists as the paired negative check.

    An anchor may list accepted spellings separated by ``|`` (see
    ``_anchor_variants``); each anchor still counts once in the denominator.

    Args:
        report: markdown report.
        golden_facts: anchor terms from the dataset row.

    Returns:
        ``{"golden_fact_recall", "hit", "missed", "total_facts"}``; returns a
        skipped sentinel when the dataset row carries no anchors, so unlabelled
        queries do not silently score 0.
    """
    facts = [f for f in (golden_facts or []) if str(f).strip()]
    if not facts:
        return skipped("no golden_facts for this query")

    body = _norm_text(report)
    hit, missed = [], []
    for f in facts:
        variants = [v for v in _anchor_variants(f) if _norm_text(v)]
        (hit if any(_norm_text(v) in body for v in variants) else missed).append(f)
    return {
        "golden_fact_recall": round(len(hit) / len(facts), 3),
        "hit":                hit,
        "missed":             missed,
        "total_facts":        len(facts),
    }


def forbidden_claim_hit(report: str, forbidden_claims: list[str]) -> dict:
    """Did the report assert any of the known-wrong statements? ($0)

    Anchors in ``forbidden_claims`` are either a wrong statement written out
    (``"磷酸铁锂电池的正极含钴"``) or a short false proposition. This is a
    coarse lexical test, so it over-triggers on reports that *quote* the wrong
    statement in order to refute it — hence the snippet is returned for review
    rather than treated as a hard failure.

    Returns:
        ``{"forbidden_hit", "forbidden_rate", "hits"}`` where ``forbidden_hit``
        is 1.0 when the report is clean and 0.0 when any anchor matched
        (score is "higher = better" like every other metric).
    """
    claims = [c for c in (forbidden_claims or []) if str(c).strip()]
    if not claims:
        return skipped("no forbidden_claims for this query")

    body = _norm_text(report)
    # An anchor may be a full sentence; match on its distinctive head so a
    # paraphrase-heavy report still trips it, but never on 1-2 char fragments.
    hits = []
    for c in claims:
        key = _norm_text(c)
        if len(key) >= 6 and key in body:
            hits.append(c)
    rate = round(len(hits) / len(claims), 3)
    return {
        "forbidden_hit":  0.0 if hits else 1.0,
        "forbidden_rate": rate,
        "hits":           hits,
        "total_forbidden": len(claims),
    }


# ---------------------------------------------------------------------------
# Orchestration  (shared by run_eval.py and benchmark.py)
# ---------------------------------------------------------------------------

def skipped(reason: str) -> dict:
    """Sentinel returned when a metric can't run, so one failure doesn't abort."""
    return {"status": "skipped", "reason": reason}


def is_skipped(value) -> bool:
    return isinstance(value, dict) and value.get("status") == "skipped"


async def evaluate_report(
    report: str,
    sources: list,
    context,
    query: str,
    grader_model,
    *,
    run_subtopic: bool = True,
    run_unsupported: bool = True,
) -> dict:
    """Backwards-compatible dict view over the standardized `suite.evaluate()`.

    Returns `{metric_name: breakdown-dict | skipped-sentinel}`, plus `None` for
    metrics gated off by the flags — the shape run_eval/benchmark already expect.
    New code should prefer `suite.evaluate()`, which returns typed `MetricResult`
    objects carrying group / score / concept-alignment metadata.
    """
    # Local import breaks the metrics.py <-> suite.py import cycle.
    from evals.quality_eval.suite import evaluate as _suite_evaluate, default_metrics
    from evals.quality_eval.base import EvalSample

    sample  = EvalSample(query=query, report=report, sources=sources, context=context)
    results = await _suite_evaluate(
        sample, default_metrics(run_subtopic, run_unsupported), grader_model)

    out = {r.name: (skipped(r.reason) if r.skipped else r.breakdown) for r in results}
    out.setdefault("subtopic_coverage", None)     # None when gated off by flag
    out.setdefault("unsupported_claim", None)
    return out
