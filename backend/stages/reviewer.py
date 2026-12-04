"""报告审查 agent：交付前对最终报告做独立审查（机械层 + LLM 语义层）。

对应 skills/report-review：
- 机械层：复用 quality_guards（引用校验 / 数值主张）+ report_spec（结构体检），
  结果已由 report_mapper 算进 report.structure；这里轻量重调一次拿明细。
- 语义层：独立 LLM pass，与写作模型分离，唱反调——核验主张/引用是否真被
  检索证据池支撑，填补 citation-grounding-check / claim-verification 标注的
  「语义层尚未实现」缺口。

判定：fatal（必须返工）/ fixable（仅标注）。fatal 非空则由阶段机带反馈自动重写，
最多 MAX_REVIEW_ROUNDS 轮防死循环。语义层不可用时降级为纯机械层，不阻断交付。
"""
from __future__ import annotations

import time
from typing import Any

from .followup import _strip_html
from .planner import _parse_json

# 承重主张的语义结论 → fatal / fixable 映射
_SEMANTIC_FATAL = {"refute"}  # 被证据证伪
_SEMANTIC_LOAD_BEARING_FATAL = {"insufficient"}  # 承重主张无证据支撑

REVIEW_SYSTEM_PROMPT = (
    "你是独立的报告审查员，与报告写作模型完全分离。你的职责是唱反调："
    "核验报告中的主张与引用是否真的被检索证据池支撑。\n"
    "严格规则：\n"
    "- 只允许指出证据池能证实或证伪的问题；证据池里没有的信息，不得臆断为错误，只能标 insufficient（证据不足）；\n"
    "- verdict 只能取 supported / doubt / refute / insufficient 四者之一；\n"
    "- 不要改写报告，不要给写作建议以外的发挥；\n"
    "- 输出必须是严格 JSON，不要 markdown 代码块。"
)

REVIEW_PROMPT = """请审查下面这份调研报告，逐条核验承重主张是否被证据池支撑。

【报告承重主张（核心结论 + 摘要）】
{claims}

【报告正文（节选）】
{body}

【检索证据池：来源清单】
{sources}

【检索证据池：原始素材（节选）】
{context}

请仅输出 JSON，结构如下：
{{
  "findings": [
    {{
      "claim": "被核验的主张原文（尽量短，摘自报告）",
      "verdict": "supported | doubt | refute | insufficient",
      "load_bearing": true,
      "confidence": "high | medium | low",
      "evidence": "命中的证据片段或来源编号；无则留空",
      "conflict": false,
      "note": "简短说明（evidence 命中了什么 / 为什么存疑）"
    }}
  ]
}}

判定口径：
- supported：证据池有 ≥2 个独立来源一致支撑；
- refute：证据池内容直接与主张矛盾；
- insufficient：主张在证据池中找不到任何支撑（注意：不要因为证据池没有就判 refute，那是 insufficient）；
- doubt：有部分支撑但口径/年份/单位可能不可比，或单一来源支撑；
- load_bearing：该主张是否为报告核心结论或摘要里的承重判断（是则 true）。"""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _body_html(report: dict[str, Any]) -> str:
    sections = report.get("sections") or []
    if not isinstance(sections, list) or not sections:
        return ""
    first = sections[0]
    if not isinstance(first, dict):
        return ""
    paragraphs = first.get("paragraphs") or []
    if isinstance(paragraphs, list) and paragraphs:
        return str(paragraphs[0] or "")
    return ""


def _refs_from_report(report: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in report.get("citations") or []:
        if not isinstance(c, dict):
            continue
        out.append({"label": c.get("title") or c.get("source") or "", "url": c.get("source") or ""})
    return out


def _load_bearing_claims(report: dict[str, Any]) -> list[str]:
    claims: list[str] = []
    for t in report.get("takeaways") or []:
        if isinstance(t, dict) and t.get("text"):
            claims.append(str(t["text"]))
    summary = report.get("summary")
    if summary:
        claims.append(_strip_html(str(summary))[:400])
    return claims


def _mechanical_review(report: dict[str, Any], sources: list[dict[str, Any]], context: str) -> dict[str, Any]:
    """机械层：重调 validate_citations / verify_numeric_claims 拿明细，结构直接读 report.structure。"""
    from .quality_guards import validate_citations, verify_numeric_claims

    body_html = _body_html(report)
    refs = _refs_from_report(report)
    citation = validate_citations(body_html, refs, sources)

    claim_texts = _load_bearing_claims(report)
    evidence_pool = [context or ""] + [str(s.get("title") or "") for s in sources or []]
    claim = verify_numeric_claims(claim_texts, evidence_pool)

    structure = report.get("structure") or {}
    return {
        "citation": citation,
        "claim": claim,
        "structure": {
            "ok": bool(structure.get("ok")),
            "missing": list(structure.get("missing") or []),
            "suggested": list(structure.get("suggested") or []),
            "coverage": float(structure.get("coverage") or 0.0),
            "invariants": list(structure.get("invariants") or []),
        },
    }


def _pick_model(cfg: Any) -> tuple[str, str]:
    model = getattr(cfg, "smart_llm_model", None) or ""
    provider = getattr(cfg, "smart_llm_provider", None) or ""
    if model and provider:
        return model, provider
    return cfg.fast_llm_model, cfg.fast_llm_provider


async def _semantic_review(report: dict[str, Any], sources: list[dict[str, Any]], context: str, cfg: Any) -> dict[str, Any]:
    """语义层：独立 LLM pass。任何异常降级为 ran=False，不抛错。"""
    result: dict[str, Any] = {"ran": False, "model": "", "findings": [], "fatal": [], "fixable": []}
    body = _strip_html(_body_html(report))[:5000]
    claims = "\n".join(f"- {c}" for c in _load_bearing_claims(report)) or "（无）"
    src_lines = []
    for i, s in enumerate(sources or [], start=1):
        if not isinstance(s, dict):
            continue
        title = str(s.get("title") or s.get("url") or "")[:80]
        url = str(s.get("url") or "")
        grade = str(s.get("grade") or "")
        src_lines.append(f"[{i}] {title} {url} {grade}".strip())
    src_block = "\n".join(src_lines[:15]) or "（无来源）"
    ctx_block = (context or "")[:6000] or "（无原始素材）"

    prompt = REVIEW_PROMPT.format(claims=claims, body=body or "（无正文）", sources=src_block, context=ctx_block)
    model, provider = _pick_model(cfg)
    result["model"] = model

    try:
        from backend.utils.llm import create_chat_completion

        content = await create_chat_completion(
            model=model,
            messages=[
                {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            llm_provider=provider,
            stream=False,
            websocket=None,
            max_tokens=getattr(cfg, "fast_token_limit", 2000) or 2000,
            llm_kwargs=getattr(cfg, "llm_kwargs", {}) or {},
        )
    except Exception as exc:  # 语义层不可用：降级
        result["raw_error"] = str(exc)
        return result

    if not content:
        result["raw_error"] = "LLM 返回空"
        return result

    data = _parse_json(content)
    findings = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(findings, list):
        result["raw_error"] = "LLM 输出缺少 findings 数组"
        return result

    result["ran"] = True
    for f in findings:
        if not isinstance(f, dict):
            continue
        verdict = str(f.get("verdict") or "").strip().lower()
        load_bearing = bool(f.get("load_bearing"))
        item = {
            # claim 截断只用于 prompt / 摘要展示，缺口命中改用下方完整原文
            "claim": str(f.get("claim") or "")[:120],
            "claim_full": str(f.get("claim") or ""),
            "verdict": verdict,
            "load_bearing": load_bearing,
            "confidence": str(f.get("confidence") or ""),
            "evidence": str(f.get("evidence") or "")[:200],
            "conflict": bool(f.get("conflict")),
            "note": str(f.get("note") or "")[:200],
        }
        result["findings"].append(item)
        if verdict in _SEMANTIC_FATAL or (load_bearing and verdict in _SEMANTIC_LOAD_BEARING_FATAL):
            result["fatal"].append(item)
        elif verdict in ("doubt", "insufficient") or item["confidence"] == "low":
            result["fixable"].append(item)
    return result


def _finding(dim: str, code: str, issue: str, detail: str = "", suggestion: str = "", ref: str = "") -> dict[str, Any]:
    item: dict[str, Any] = {"dim": dim, "code": code, "issue": issue}
    if detail:
        item["detail"] = detail
    if suggestion:
        item["suggestion"] = suggestion
    if ref:
        item["ref"] = ref
    return item


def _classify(mechanical: dict[str, Any], semantic: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    fatal: list[dict[str, Any]] = []
    fixable: list[dict[str, Any]] = []

    # citation
    cit = mechanical.get("citation") or {}
    for f in cit.get("fatal") or []:
        fatal.append(_finding(
            "citation", f.get("issue") or "citation_fatal",
            f"引用[{f.get('n')}] {f.get('issue')}",
            f.get("detail") or "", f.get("suggestion") or "", ref=f"[{f.get('n')}]"
        ))
    for f in cit.get("fixable") or []:
        fixable.append(_finding(
            "citation", f.get("issue") or "citation_fixable",
            f"引用[{f.get('n')}] {f.get('issue')}",
            f.get("detail") or "", f.get("suggestion") or "", ref=f"[{f.get('n')}]"
        ))

    # structure：必需要素缺失 = fatal；推荐主题未覆盖 = fixable
    struct = mechanical.get("structure") or {}
    for label in struct.get("missing") or []:
        fatal.append(_finding(
            "structure", "missing_invariant", f"缺少必需要素：{label}",
            detail="报告体检判定该必需要素缺失",
            suggestion=f"补充「{label}」相关内容",
        ))
    for s in struct.get("suggested") or []:
        fixable.append(_finding(
            "structure", "suggested_missing", f"推荐主题未覆盖：{s}",
            suggestion=f"可考虑补充「{s}」章节",
        ))

    # claim 机械：partial/insufficient 只标注，不判 fatal
    claim = mechanical.get("claim") or {}
    for c in claim.get("claims") or []:
        v = c.get("verdict")
        if v in ("partial", "insufficient"):
            fixable.append(_finding(
                "claim", f"numeric_{v}",
                "数值主张在证据池找不到同形数字" if v == "insufficient" else "数值主张部分数字在证据池找不到同形数字",
                detail=str(c.get("text") or "")[:160],
                suggestion="核对口径/单位/年份是否换算差异，确属缺口则补检索",
            ))

    # semantic
    for f in semantic.get("fatal") or []:
        is_refute = f.get("verdict") == "refute"
        # code 区分两种致命：refute（被证伪，只能改写）vs evidence_gap（缺证据，可补检索）
        code = f"semantic_{f.get('verdict') or 'fatal'}"
        fatal.append(_finding(
            "semantic", code,
            f"语义核验：主张「{f.get('claim') or ''}」" + ("被证据证伪" if is_refute else "无证据支撑（承重主张）"),
            detail=f.get("note") or "",
            suggestion="返工：删除或改写该主张，并用证据池真实来源重新支撑",
        ))
    for f in semantic.get("fixable") or []:
        fixable.append(_finding(
            "semantic", f"semantic_{f.get('verdict') or 'fixable'}",
            f"语义核验：主张「{f.get('claim') or ''}」存疑/证据不足",
            detail=f.get("note") or f.get("evidence") or "",
            suggestion="补充独立来源交叉验证，或标注为推测",
        ))

    return fatal, fixable


def _build_feedback(fatal: list[dict[str, Any]], fixable: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    if fatal:
        lines.append("致命问题（必须修复，否则不合格）：")
        for i, f in enumerate(fatal, 1):
            lines.append(f"{i}. [{f.get('dim')}] {f.get('issue')}。{f.get('suggestion') or ''}")
    if fixable:
        lines.append("可修问题（尽量修复）：")
        for i, f in enumerate(fixable[:8], 1):
            lines.append(f"{i}. [{f.get('dim')}] {f.get('issue')}。{f.get('suggestion') or ''}")
    return "\n".join(lines)


def compact_for_frontend(review: dict[str, Any]) -> dict[str, Any]:
    """公开别名：审查摘要子集（前端体检条消费）。"""
    return _compact_for_frontend(review)


def embed_review(report: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
    """把审查摘要嵌进 report.structure.review，返回 report 的浅拷贝。"""
    out = dict(report or {})
    structure = out.get("structure")
    if not isinstance(structure, dict):
        structure = {}
    structure = dict(structure)
    structure["review"] = _compact_for_frontend(review)
    out["structure"] = structure
    return out


def _compact_for_frontend(review: dict[str, Any]) -> dict[str, Any]:
    """嵌入 report.structure.review 的摘要子集（前端体检条消费）。"""
    keys = ("dim", "code", "issue", "detail", "suggestion", "ref")
    return {
        "round": review.get("round", 1),
        "status": review.get("status", "pass"),
        "ok": bool(review.get("ok")),
        "fatal_count": int(review.get("fatal_count") or 0),
        "fixable_count": int(review.get("fixable_count") or 0),
        "semantic_ran": bool((review.get("semantic") or {}).get("ran")),
        "fatal": [
            {k: f.get(k) for k in keys if f.get(k)}
            for f in (review.get("fatal") or [])[:10]
        ],
        "fixable": [
            {k: f.get(k) for k in keys if f.get(k)}
            for f in (review.get("fixable") or [])[:10]
        ],
    }


def _base_result(round_num: int) -> dict[str, Any]:
    return {
        "round": round_num,
        "status": "pass",
        "ok": True,
        "fatal_count": 0,
        "fixable_count": 0,
        "fatal": [],
        "fixable": [],
        "mechanical": {"citation": {}, "claim": {}, "structure": {}},
        "semantic": {"ran": False, "model": "", "findings": [], "fatal": [], "fixable": []},
        "feedback": "",
        "created_at": _now(),
    }


async def review_report(run: dict[str, Any], *, cfg: Any = None, max_rounds: int = 2) -> dict[str, Any]:
    """审查一份已完成的报告。返回统一审查结果 dict（任何异常都降级，不抛错）。

    Args:
        run: 会话记录，需含 report / sources；context 通过 load_context(run_id) 读取。
        cfg: researcher Config；为 None 时自动 get_cfg()。
        max_rounds: 最大返工轮次；round_num > max_rounds 时 status=max_rounds_exceeded。
    """
    from .runner import get_cfg, load_context

    report = run.get("report") or {}
    if not isinstance(report, dict):
        report = {}
    run_id = str(run.get("run_id") or "")
    sources = run.get("sources") or []
    if not isinstance(sources, list):
        sources = []
    round_num = int(run.get("review_rounds") or 0) + 1
    base = _base_result(round_num)
    # 简报（simple）只跑机械层（引用/数值/结构），跳过语义 LLM pass：
    # 简版本就轻量，全量语义审查会显著拖长总时长且收益有限。
    is_simple = (str(run.get("depth") or "simple").lower() != "deep")

    try:
        if cfg is None:
            cfg = get_cfg()
        context = load_context(run_id)
        mechanical = _mechanical_review(report, sources, context)
        base["mechanical"] = mechanical
        if is_simple:
            semantic = {"ran": False, "model": "", "findings": [], "fatal": [], "fixable": [], "skipped": "simple"}
        else:
            semantic = await _semantic_review(report, sources, context, cfg)
        base["semantic"] = semantic
        fatal, fixable = _classify(mechanical, semantic)
    except Exception as exc:  # 审查本身异常：不阻断交付，标记 error
        base["status"] = "error"
        base["ok"] = True  # 审查失败不阻断，只在前端标注「审查异常」
        base["semantic"]["raw_error"] = str(exc)
        return base

    base["fatal"] = fatal
    base["fixable"] = fixable
    base["fatal_count"] = len(fatal)
    base["fixable_count"] = len(fixable)
    base["ok"] = len(fatal) == 0

    if base["ok"]:
        base["status"] = "pass"
        base["feedback"] = ""
    elif round_num > max_rounds:
        base["status"] = "max_rounds_exceeded"
        base["feedback"] = ""
    else:
        base["status"] = "rework"
        base["feedback"] = _build_feedback(fatal, fixable)
    return base


# 缺口提取：只认语义层「无证据支撑」的承重主张（refute 是证伪，补检索无效，必须改写）
_GAP_VERDICT = "insufficient"


def _context_subtask_map(context: str) -> list[tuple[int, str]]:
    """解析证据池的「## 子任务 N：<任务>」分段，返回 [(N, 任务文本)]（N 从 1 起）。"""
    import re

    out: list[tuple[int, str]] = []
    for line in (context or "").splitlines():
        m = re.match(r"^## 子任务\s*(\d+)\s*：\s*(.+?)\s*$", line.strip())
        if m:
            out.append((int(m.group(1)), m.group(2).strip()))
    return out


def extract_evidence_gaps(review: dict[str, Any], context: str) -> list[dict[str, Any]]:
    """从审查结果中提取「证据缺口」子任务清单（回流式重检索的定向目标）。

    缺口来源：semantic.findings 中 verdict=insufficient 且 load_bearing 的主张。
    归属子任务：用主张文本在「## 子任务 N：…」分段内做命中，命中不到则归到全部子任务。

    Args:
        review: review_report 的返回 dict（需含 semantic.findings）。
        context: 证据池原文（load_context 读出的分段素材）。
    Returns:
        [{"subtask": int, "task": str, "claims": [str, ...], "queries": [str, ...]}]
        仅包含有缺口的子任务；按子任务序号升序。
    """
    semantic = review.get("semantic") or {}
    findings = semantic.get("findings") or []
    gaps = [
        f for f in findings
        if isinstance(f, dict)
        and str(f.get("verdict") or "").lower() == _GAP_VERDICT
        and bool(f.get("load_bearing"))
    ]
    if not gaps:
        return []

    segments = _context_subtask_map(context)
    if not segments:
        # 无分段（单 Agent 兜底路径）：所有缺口归入一个虚拟子任务
        return [{
            "subtask": 0,
            "task": "",
            "claims": [str(g.get("claim_full") or g.get("claim") or "") for g in gaps],
            "queries": [str(g.get("claim_full") or g.get("claim") or "") for g in gaps],
        }]

    grouped: dict[int, dict[str, Any]] = {}
    for seg_idx, (num, task) in enumerate(segments):
        start = (context or "").find(f"## 子任务 {num}")
        end = (context or "").find(f"## 子任务 {segments[seg_idx + 1][0]}") if seg_idx + 1 < len(segments) else len(context or "")
        body = (context or "")[start:end] if start >= 0 else ""
        for g in gaps:
            claim = str(g.get("claim_full") or g.get("claim") or "")
            if claim and claim in body:
                slot = grouped.setdefault(num, {"subtask": num, "task": task, "claims": [], "queries": []})
                slot["claims"].append(claim)
                slot["queries"].append(claim)

    # 命中不到任何分段的缺口：全部落到首个子任务，避免被丢弃
    orphan = []
    for g in gaps:
        claim = str(g.get("claim_full") or g.get("claim") or "")
        if not any(claim in (slot.get("claims") or []) for slot in grouped.values()):
            orphan.append(claim)
    if orphan and segments:
        num, task = segments[0]
        slot = grouped.setdefault(num, {"subtask": num, "task": task, "claims": [], "queries": []})
        slot["claims"].extend(orphan)
        slot["queries"].extend(orphan)

    return [grouped[k] for k in sorted(grouped)]