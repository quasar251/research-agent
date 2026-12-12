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

import asyncio
import os
import re
import time
from typing import Any, Callable, Optional

from .followup import _strip_html
from .planner import _parse_json

# 语义审查的墙钟预算（秒）：超时降级为机械层结论，避免「报告已可见」还让用户干等审查。
SEMANTIC_REVIEW_TIMEOUT = int(os.environ.get("REVIEW_SEMANTIC_TIMEOUT", "45"))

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
- load_bearing：该主张是否为报告核心结论或摘要里的承重判断（是则 true）。

重要说明：
- 下方的「原始素材」是按与承重主张相关度挑选的节选，不一定包含每条主张的原文措辞；
  请按**语义等价**判断：只要素材中出现同一指标/同一主体/同一口径的数据（哪怕表述不同、单位换算后一致），
  即视为该主张有支撑，不得判 insufficient。
- 只有在**通篇节选中确实找不到任何相关数据或论述**时，才判 insufficient。
- 把「证据节选中没看到」与「证据池本来就没有」区分开：若某主张明显指向素材里的同一份数据表/榜单，
  应判 supported 或 doubt，而非 insufficient。
- **框架性 / 归纳性 / 趋势判断类主张**（如「呈现三大特征」「增长逻辑从单轮驱动切换为三轮驱动」
  「未来五年格局将分化」）是对分散证据的综合概括，素材里不会有整句原话。只要素材中存在
  构成该判断的要素数据或论述（哪怕分散在不同段落），即判 supported 或 doubt，**严禁判 insufficient**；
  只有在通篇素材完全找不到任何相关要素时，才判 insufficient。"""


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


# 证据片段挑选：把原始素材按行切成小块，按与承重主张的关键词重叠打分，选出最相关的若干块。
# 目的：避免简单取 context 前缀，导致市占率/企业排名/采购数据等主张的证据被截在 4000 字之外，
# 语义审查因「看不到证据」而误判为 insufficient（进而误报致命、触发无谓返工）。
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _tokens(text: str) -> set[str]:
    """粗粒度分词：中文取 2-gram，英文/数字取整词，用于相关性打分。"""
    out: set[str] = set()
    for num in _NUM_RE.findall(text or ""):
        out.add(num)
    cjk = "".join(ch for ch in (text or "") if _CJK_RE.match(ch))
    for i in range(len(cjk) - 1):
        out.add(cjk[i : i + 2])
    for word in re.findall(r"[A-Za-z]{2,}", text or ""):
        out.add(word.lower())
    return out


# 通用无区分度词：几乎每份行业报告都会出现，不能作为「主张有证据支撑」的判据，
# 否则任何框架性主张都能靠「行业/市场/中国」这类词误命中，校验失效。
_CLAIM_STOP_TOKENS = {
    "行业", "市场", "中国", "报告", "分析", "研究", "发展", "趋势", "规模",
    "增长", "企业", "公司", "产品", "技术", "政策", "环境", "目前", "当前",
    "未来", "近年", "年来", "我们", "可以", "需要", "进行", "通过", "以及",
    "相关", "其中", "包括", "对于", "由于", "因此", "然而", "同时", "此外",
    "整体", "产业", "领域", "方面", "问题", "情况", "过程", "阶段", "时期",
}


def _content_tokens(text: str) -> set[str]:
    """提取有区分度的实义 token（剔除通用停用词），用于主张-证据池命中校验。"""
    return {t for t in _tokens(text or "") if t not in _CLAIM_STOP_TOKENS}


# 「证据池有相关素材」的判据：claim 的任意实义词在证据池中出现即视为有支撑线索。
# 框架性/归纳性主张（如「三大特征」「三轮驱动切换」）在证据池里不会有整句原话，
# 但只要存在构成该判断的要素数据，即视为有支撑，不应判 insufficient 致命
# （否则会触发「补检索也补不出整句归纳」的无效返工循环，白烧 1~2 分钟）。
# 只有当 claim 连一个相关实义词都找不到时（纯无中生有），才允许判致命走补检索。


def _claim_has_evidence(claim: str, evidence_tokens: set[str]) -> bool:
    """主张是否在证据池中找到任何相关素材（任意实义词命中即视为有支撑线索）。"""
    toks = _content_tokens(claim)
    if not toks or not evidence_tokens:
        return False
    return bool(toks & evidence_tokens)


def _select_relevant_context(context: str, claims: list[str], budget: int = 14000) -> str:
    """从素材中挑选与承重主张最相关的片段，按预算拼接（含每条命中的数量标注）。

    片段以「## 子任务 N：」分段为粗单元；若单段过长，再按空行/句子切成块。
    打分 = 与任一承重主张共享的 token 数（数字命中加权），只为把含关键数据的段落排到前面。
    """
    if not context:
        return ""
    # 目标 token 集合：全部承重主张的并集 + 每个主张单独集合
    claim_tokens = [(_tokens(c), _tokens(c)) for c in claims]
    all_tokens: set[str] = set()
    for ct, _ in claim_tokens:
        all_tokens |= ct

    # 切块：先按分段标题保持语义，再按空行细分，块过大时按句号再切
    raw_blocks: list[str] = []
    for seg in re.split(r"(?=^##\s*子任务\s*\d+\s*：)", context, flags=re.M):
        seg = seg.strip()
        if not seg:
            continue
        for blk in re.split(r"\n{2,}", seg):
            blk = blk.strip()
            if not blk:
                continue
            if len(blk) > 1600:
                raw_blocks.extend(s.strip() for s in re.split(r"(?<=[。！？\n])", blk) if s.strip())
            else:
                raw_blocks.append(blk)

    scored: list[tuple[float, int, str]] = []
    for idx, blk in enumerate(raw_blocks):
        bt = _tokens(blk)
        overlap = len(bt & all_tokens)
        hit_claims = sum(1 for ct, _ in claim_tokens if ct and len(bt & ct) >= 2)
        num_bonus = sum(1 for n in _NUM_RE.findall(blk) if n in all_tokens)
        score = overlap + 2 * hit_claims + 1.5 * num_bonus
        scored.append((score, idx, blk))

    # 先按相关度排序挑块，再按原文顺序回排（保持素材阅读顺序，避免语义错乱）
    scored.sort(key=lambda x: (-x[0], x[1]))
    picked: list[tuple[int, str]] = []
    used = 0
    for score, idx, blk in scored:
        if used + len(blk) > budget and picked:
            continue
        picked.append((idx, blk))
        used += len(blk)
        if used >= budget:
            break
    picked.sort(key=lambda x: x[0])
    return "\n\n".join(blk for _, blk in picked)


def _mechanical_review(
    report: dict[str, Any],
    sources: list[dict[str, Any]],
    context: str,
    on_progress: Optional[Callable[..., None]] = None,
) -> dict[str, Any]:
    """机械层：重调 validate_citations / verify_numeric_claims 拿明细，结构直接读 report.structure。

    on_progress 按检查项细分上报（citation / claims / structure / charts），
    前端据此逐项点亮「报告审查」进度条。
    """
    from .quality_guards import validate_citations, validate_reference_format, verify_numeric_claims

    def step(task: str) -> None:
        if on_progress is None:
            return
        try:
            on_progress(task)
        except Exception:
            pass

    step("checking_citations")
    body_html = _body_html(report)
    refs = _refs_from_report(report)
    citation = validate_citations(body_html, refs, sources)

    step("checking_reference_format")
    ref_format = validate_reference_format(refs)

    step("checking_claims")
    claim_texts = _load_bearing_claims(report)
    evidence_pool = [context or ""] + [str(s.get("title") or "") for s in sources or []]
    claim = verify_numeric_claims(claim_texts, evidence_pool)

    step("checking_structure")
    structure = report.get("structure") or {}

    step("checking_charts")
    charts = _check_charts(report)

    return {
        "citation": citation,
        "reference_format": ref_format,
        "claim": claim,
        "charts": charts,
        "structure": {
            "ok": bool(structure.get("ok")),
            "missing": list(structure.get("missing") or []),
            "suggested": list(structure.get("suggested") or []),
            "coverage": float(structure.get("coverage") or 0.0),
            "invariants": list(structure.get("invariants") or []),
        },
    }


def _check_charts(report: dict[str, Any]) -> dict[str, Any]:
    """图表有效性检查：每张图至少有一个可渲染的数据系列，否则前端会渲染为空卡片。"""
    charts = report.get("charts") or []
    if not isinstance(charts, list):
        charts = []
    total = len(charts)
    invalid: list[str] = []
    for chart in charts:
        if not isinstance(chart, dict):
            invalid.append("（未知图表）")
            continue
        ctype = str(chart.get("type") or "")
        title = str(chart.get("title") or ctype or "图表")
        ok = True
        if ctype in ("trend", "bubble"):
            ok = isinstance(chart.get("points"), list) and bool(chart.get("points"))
        elif ctype in ("compare", "share", "timeline", "funnel"):
            for key in ("items", "steps", "points"):
                v = chart.get(key)
                if isinstance(v, list) and v:
                    ok = True
                    break
            else:
                ok = False
        elif ctype == "radar":
            axes = chart.get("axes")
            series = chart.get("series")
            ok = (
                isinstance(axes, list)
                and len(axes) >= 3
                and isinstance(series, list)
                and any(isinstance(s, dict) and s.get("values") for s in series)
            )
        if not ok:
            invalid.append(title)
    return {"total": total, "invalid": invalid, "ok": not invalid}


def _pick_model(cfg: Any) -> tuple[str, str]:
    model = getattr(cfg, "smart_llm_model", None) or ""
    provider = getattr(cfg, "smart_llm_provider", None) or ""
    if model and provider:
        return model, provider
    return cfg.fast_llm_model, cfg.fast_llm_provider


async def _semantic_review(
    report: dict[str, Any],
    sources: list[dict[str, Any]],
    context: str,
    cfg: Any,
    on_task: Optional[Callable[..., None]] = None,
) -> dict[str, Any]:
    """语义层：独立 LLM pass。任何异常降级为 ran=False，不抛错。

    语义审查是「交付前的异步复核」，用户此时已能看到报告，因此设置墙钟预算：
    超时即降级为纯机械层结论（ran=False），不让审查把阶段三拖成分钟级。
    """
    result: dict[str, Any] = {"ran": False, "model": "", "findings": [], "fatal": [], "fixable": []}
    body = _strip_html(_body_html(report))[:3500]
    claim_list = _load_bearing_claims(report)
    claims = "\n".join(f"- {c}" for c in claim_list) or "（无）"
    src_lines = []
    for i, s in enumerate(sources or [], start=1):
        if not isinstance(s, dict):
            continue
        title = str(s.get("title") or s.get("url") or "")[:80]
        url = str(s.get("url") or "")
        grade = str(s.get("grade") or "")
        src_lines.append(f"[{i}] {title} {url} {grade}".strip())
    src_block = "\n".join(src_lines[:24]) or "（无来源）"
    # 证据池按承重主张相关度挑选片段，而非简单取前缀：
    # 报告数据主张（市占率 / 企业排名 / 采购金额）往往埋在中后段素材里，
    # 取前缀会让审查员「看不到证据」而误判 insufficient。
    ctx_block = _select_relevant_context(context or "", claim_list, budget=14000) or "（无原始素材）"
    # 证据池实义词全集（预计算一次）：用于给 insufficient 主张做机械层佐证校验。
    # 审查员看不到整句原话时倾向判 insufficient，但框架性/归纳性主张本就没有整句原话，
    # 只要证据池存在构成要素即视为有支撑，不应触发无效返工。
    evidence_tokens = _content_tokens(context or "")

    prompt = REVIEW_PROMPT.format(claims=claims, body=body or "（无正文）", sources=src_block, context=ctx_block)
    model, provider = _pick_model(cfg)
    result["model"] = model

    if on_task is not None:
        try:
            on_task("checking_claims")
        except Exception:
            pass

    try:
        from backend.utils.llm import create_chat_completion

        coro = create_chat_completion(
            model=model,
            messages=[
                {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            llm_provider=provider,
            stream=False,
            websocket=None,
            max_tokens=getattr(cfg, "fast_token_limit", 1400) or 1400,
            llm_kwargs=getattr(cfg, "llm_kwargs", {}) or {},
            # Mechanical JSON verdicts over an evidence pool; DeepSeek's
            # chain-of-thought only adds billed tokens and latency here.
            thinking=False,
        )
        try:
            content = await asyncio.wait_for(coro, timeout=SEMANTIC_REVIEW_TIMEOUT)
        except asyncio.TimeoutError:
            result["raw_error"] = f"审查超时（>{SEMANTIC_REVIEW_TIMEOUT}s），交付机械层结论"
            return result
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
        # 机械层佐证校验：insufficient 主张若在证据池里能找到相关实义素材，
        # 说明只是「没有整句原话」（典型如框架性/归纳性判断），而非真的缺证据，
        # 降级为 fixable，不判致命——否则会触发补检索也补不出整句归纳的无效返工。
        has_evidence = _claim_has_evidence(item["claim_full"], evidence_tokens)
        # 致命门槛：
        # - refute（被证据直接证伪）永远致命，必须返工；
        # - 承重主张 insufficient 仅在证据池完全找不到任何相关素材时才致命（纯无中生有）；
        #   框架性/归纳性主张本就无整句原话，只要有要素命中即降级为 fixable，
        #   避免触发「补检索也补不出整句归纳」的无效返工循环。
        #   （不再看 confidence：模型对框架主张常误给 high，该信号不可靠。）
        insufficient_fatal = (
            load_bearing
            and verdict in _SEMANTIC_LOAD_BEARING_FATAL
            and not has_evidence
        )
        if verdict in _SEMANTIC_FATAL or insufficient_fatal:
            result["fatal"].append(item)
        elif verdict in ("doubt", "insufficient") or item["confidence"] == "low":
            if has_evidence and verdict in _SEMANTIC_LOAD_BEARING_FATAL:
                item["note"] = (item["note"] + "（证据池存在相关素材，未找到整句原话支撑，已降为可修）").strip()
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

    # reference_format：参考资料条目格式（[x] 机构/作者 (年份). 标题. 原文）
    refmt = mechanical.get("reference_format") or {}
    for f in refmt.get("fatal") or []:
        fatal.append(_finding(
            "reference_format", str(f.get("issue") or "reference_format"),
            f"参考资料[{f.get('n')}] {f.get('issue')}",
            f.get("detail") or "", f.get("suggestion") or "", ref=f"[{f.get('n')}]"
        ))
    for f in refmt.get("fixable") or []:
        fixable.append(_finding(
            "reference_format", str(f.get("issue") or "reference_format"),
            f"参考资料[{f.get('n')}] {f.get('issue')}",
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
        "mechanical": {"citation": {}, "reference_format": {}, "claim": {}, "structure": {}},
        "semantic": {"ran": False, "model": "", "findings": [], "fatal": [], "fixable": []},
        "feedback": "",
        "created_at": _now(),
    }


async def review_report(
    run: dict[str, Any],
    *,
    cfg: Any = None,
    max_rounds: int = 2,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """审查一份已完成的报告。返回统一审查结果 dict（任何异常都降级，不抛错）。

    Args:
        run: 会话记录，需含 report / sources；context 通过 load_context(run_id) 读取。
        cfg: researcher Config；为 None 时自动 get_cfg()。
        max_rounds: 最大返工轮次；round_num > max_rounds 时 status=max_rounds_exceeded。
        on_progress: 审查里程碑回调（同步），用于在长耗时期间向前端反馈「正在审查什么」。
    """
    from .runner import get_cfg, load_context

    def notify(task: str, index: int = 0, total: int = 0) -> None:
        if on_progress is None:
            return
        try:
            on_progress({"task": task, "index": index, "total": total})
        except Exception:
            pass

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
        notify("mechanical", 1, 2)
        mechanical = _mechanical_review(report, sources, context, on_progress=notify)
        base["mechanical"] = mechanical
        if is_simple:
            semantic = {"ran": False, "model": "", "findings": [], "fatal": [], "fixable": [], "skipped": "simple"}
        else:
            notify("semantic", 2, 2)
            semantic = await _semantic_review(
                report, sources, context, cfg, on_task=notify
            )
        base["semantic"] = semantic
        fatal, fixable = _classify(mechanical, semantic)
    except Exception as exc:  # 审查本身异常：回退机械层单跑降级（docs/fallback.md §3.4）
        # 不阻断交付，但也不把机械层成果一并丢弃：尽力只跑机械层，
        # 补齐 fatal/fixable 等下游依赖字段，并标记为 degraded（可人工复核）。
        base["status"] = "degraded"
        base["ok"] = True  # 审查失败不阻断交付，前端据 status 标注「审查降级」
        base["semantic"]["raw_error"] = str(exc)
        mechanical_solo: dict[str, Any] = {}
        try:
            from .runner import load_context

            ctx = load_context(run_id)
            mechanical_solo = _mechanical_review(report, sources, ctx)
        except Exception:
            mechanical_solo = {}
        base["mechanical"] = mechanical_solo or base.get("mechanical") or {}
        solo_fatal: list[dict[str, Any]] = []
        solo_fixable: list[dict[str, Any]] = []
        try:
            solo_fatal, solo_fixable = _classify(base["mechanical"], base.get("semantic") or {})
        except Exception:
            solo_fatal, solo_fixable = [], []
        base["fatal"] = solo_fatal
        base["fixable"] = solo_fixable
        base["fatal_count"] = len(solo_fatal)
        base["fixable_count"] = len(solo_fixable)
        base["feedback"] = ""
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
    # 分段边界用「带冒号的分段标题」定位：直接 find "## 子任务 1" 会先命中 "## 子任务 10"，
    # 导致分段被截断、缺口主张归错子任务（补检索就跑偏）。
    # 与 _context_subtask_map 的解析口径保持一致（逐行 strip 后匹配）。
    offset = 0
    head_starts: list[int] = []
    for line in (context or "").splitlines(keepends=True):
        if re.match(r"^## 子任务\s*\d+\s*：", line.strip()):
            head_starts.append(offset + (len(line) - len(line.lstrip())))
        offset += len(line)
    for seg_idx, (num, task) in enumerate(segments):
        if seg_idx >= len(head_starts):
            continue
        start = head_starts[seg_idx]
        end = head_starts[seg_idx + 1] if seg_idx + 1 < len(head_starts) else len(context or "")
        body = (context or "")[start:end]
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