"""跨会话调研记忆与增量续研（第二阶段功能）。

本质是把「已通过审查（review.ok）的验收运行」沉淀为一条行业知识基座，
下一次同主题 / 邻近主题的调研先读记忆再检索，只补增量。这与 skills 的单点
能力有本质区别：skill 无持久化、无来源准入历史；这里依赖 SQLite 记忆表、
sources 表的分级字段、以及编排层才能做的「不重研 / 沿用 / 待复核」决策。

记忆结构（payload）
------------------
{
  "fp": 主题指纹,
  "topic": 规范化主题文本,
  "sources": [{"url","title","grade","grade_decision","published_at"}],
  "sections": [{"title","text"}],          # 已定稿章节，供增量续写参考
  "claims": [{"claim","verdict","evidence"}],  # 已验证主张（verdict=supported）
  "updated_at": ISO 时间
}
"""
from __future__ import annotations

import re
import time
from typing import Any, Optional

# 时效阈值：来源发布超过该天数即视为 stale，需要复核而非直接沿用（按天）
STALE_DAYS = 365

# 可复用的分级（P1 一手 / P2 严谨二手 / P3 可信报道），P4 归因观点 / P5 拒收不沿用
_REUSABLE_GRADES = {"P1", "P2", "P3"}


_HEADING_RE = re.compile(r"<h[1-6][^>]*>(.*?)</h[1-6]>", re.IGNORECASE | re.DOTALL)

_H2_RE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.IGNORECASE | re.DOTALL)


_H2_PLACEHOLDER = "\u0001"


def _extract_section_title(text: str) -> str:
    """从章节 HTML 段落中提取首个标题文本（报告 sections 无 title 字段时的兜底）。

    报告正文首个标题是 <h1>（整篇报告名），章节标题取其后第一个 <h2>。
    """
    if not text:
        return ""
    heading_texts: list[tuple[int, str]] = []
    for m in _HEADING_RE.finditer(text):
        title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if not title:
            continue
        level = int(m.group(0)[2])
        heading_texts.append((level, title))
    for level, title in heading_texts:
        if level == 1:
            continue
        return title
    return heading_texts[0][1] if heading_texts else ""


def _split_sections(text: str, fallback_title: str) -> list[dict[str, str]]:
    """按 <h2> 切分章节文本；无标题（如参考资料块）返回空，交由调用方保留原样。"""
    if not text or _H2_RE.search(text) is None:
        return [{"title": fallback_title, "text": text}] if (fallback_title and text) else []
    marks = list(_H2_RE.finditer(text))
    out: list[dict[str, str]] = []
    for i, m in enumerate(marks):
        title = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if not title:
            continue
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        body = text[m.end():end].strip()
        body = re.sub(r"^(<h1[^>]*>.*?</h1>)", "", body, flags=re.IGNORECASE | re.DOTALL).strip()
        out.append({"title": title, "text": body or text})
    return out


def _norm_topic(text: str) -> str:
    """主题规范化：小写、去空白与常见虚词标点，用于指纹比对。"""
    t = (text or "").lower()
    t = re.sub(r"[，,。.、；;：:！!？?（）()【】\[\]\s]+", "", t)
    return t


def topic_fingerprint(query: str) -> str:
    """主题指纹：稳定哈希（不依赖外部库），同主题命中同 fp。"""
    key = _norm_topic(query)
    if not key:
        return ""
    # FNV-1a 32 位：稳定、无依赖，足够区分主题
    h = 2166136261
    for ch in key:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    return f"m{h:08x}"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _parse_time(value: str) -> Optional[float]:
    """解析 ISO / 日期字符串为时间戳；失败返回 None。"""
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return time.mktime(time.strptime(value.strip()[:19], fmt))
        except (ValueError, TypeError):
            continue
    return None


def is_fresh(source: dict[str, Any], now: Optional[float] = None) -> bool:
    """来源是否仍在时效内。

    无发布时间时保守判为 stale（不编造时效），但可核查性不因此降级——
    这类来源仍需重新检索确认时效后再引用。
    """
    stamp = _parse_time(str(source.get("published_at") or ""))
    if stamp is None:
        return False
    now = now if now is not None else time.time()
    return (now - stamp) <= STALE_DAYS * 86400


def _is_section_ref(item: dict[str, Any]) -> bool:
    """是否为「参考资料 / 参考文献 / 信息来源」这类附录章节（不作为可复用正文）。"""
    title = str(item.get("title") or "").strip()
    return bool(re.search(r"参考(资料|文献)|信息来源|资料来源|参考文献", title))


def _useful_section(text: str, title: str) -> bool:
    """正文是否有实质内容（附录列表、空壳段落不算可复用章节）。"""
    if _is_section_ref({"title": title}):
        return False
    body = re.sub(r"<[^>]+>", "", text or "").strip()
    return len(body) >= 60


def build_memory_payload(run: dict[str, Any]) -> dict[str, Any]:
    """从一条已验收的 run 构造记忆 payload（只留可复用、带分级的来源）。"""
    sources: list[dict[str, Any]] = []
    for s in run.get("sources") or []:
        if not isinstance(s, dict):
            continue
        grade = str(s.get("grade") or "")
        if grade not in _REUSABLE_GRADES:
            continue
        url = str(s.get("url") or "").strip()
        if not url:
            continue
        sources.append({
            "url": url,
            "title": str(s.get("title") or url),
            "grade": grade,
            "grade_decision": str(s.get("grade_decision") or ""),
            "published_at": str(s.get("published_at") or ""),
        })

    report = run.get("report") or {}
    sections: list[dict[str, Any]] = []
    paragraph_items: list[str] = []
    if isinstance(report, dict):
        for sec in report.get("sections") or []:
            if not isinstance(sec, dict):
                continue
            for p in sec.get("paragraphs") or []:
                text = str(p).strip()
                if not text:
                    continue
                paragraph_items.append(text)
                title = str(sec.get("title") or sec.get("heading") or "").strip()
                if not title:
                    title = _extract_section_title(text)
                sections.append({"title": title, "text": text})
        # 整篇常把多个 <h2> 合并在同一段 HTML 中，逐段再按 <h2> 切分细化章节
        expanded: list[dict[str, Any]] = []
        for item in sections:
            heads = _split_sections(item.get("text") or "", item.get("title") or "")
            for head in heads:
                if _useful_section(head.get("text") or "", head.get("title") or ""):
                    expanded.append(head)
        if not expanded:
            for item in sections:
                if _useful_section(item.get("text") or "", item.get("title") or ""):
                    expanded.append(item)
        sections = expanded
        if isinstance(report.get("html"), str) and report["html"].strip():
            paragraph_items.append(report["html"])
        # 兜底：报告 sections 为空时，直接用整篇 HTML 按 <h2> 切分；
        # 若既无 sections 也无 html，则用已收集的段落文本切分
        if not sections and paragraph_items:
            sections = _split_sections("\n".join(paragraph_items), "")

    claims: list[dict[str, Any]] = []
    semantic = (run.get("review") or {}).get("semantic") or {}
    for f in semantic.get("findings") or []:
        if not isinstance(f, dict):
            continue
        if str(f.get("verdict") or "").lower() != "supported":
            continue
        claims.append({
            "claim": str(f.get("claim_full") or f.get("claim") or ""),
            "verdict": "supported",
            "evidence": str(f.get("evidence") or ""),
        })

    return {
        "fp": topic_fingerprint(str(run.get("intent") or "")),
        "topic": str(run.get("intent") or ""),
        "sources": sources,
        "sections": sections,
        "claims": claims,
        "updated_at": _now_iso(),
    }


def should_persist(run: dict[str, Any]) -> bool:
    """沉淀条件：运行通过审查（review.ok）且非达上限交付，且确有可复用来源。"""
    if str(run.get("status") or "") != "completed":
        return False
    review = run.get("review") or {}
    if not isinstance(review, dict) or not review.get("ok"):
        return False
    if str(review.get("status") or "") == "max_rounds_exceeded":
        return False
    payload = build_memory_payload(run)
    return bool(payload.get("sources") or payload.get("sections"))


def recall_memory(query: str, store: Any) -> Optional[dict[str, Any]]:
    """读取与当前 query 同主题的记忆；无 store 或无命中返回 None。"""
    if store is None:
        return None
    fp = topic_fingerprint(query)
    if not fp:
        return None
    try:
        return store.load_memory(fp)
    except Exception:
        return None


def incremental_view(memory: Optional[dict[str, Any]]) -> dict[str, Any]:
    """把记忆转成「增量决策视图」。

    三类可复用资产分开统计，避免「复用 N 章」被误解成直接照搬旧正文：
    - reuse_sources：P1-P3 且有发布时间且在 365 天内，可直接并入证据池、不重复检索；
    - stale_sources：陈旧或没有发布时间，需重新检索确认时效后再引用；
    - sections：已定稿章节标题，用于「结构可沿用」（跳过已完结维度、不重研），
      而不是把旧正文直接搬进新报告。
    """
    if not memory:
        return {
            "hit": False,
            "reuse_sources": [],
            "stale_sources": [],
            "sections": [],
            "claims": [],
        }
    reuse: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    for s in memory.get("sources") or []:
        if not isinstance(s, dict):
            continue
        item = {**s, "status": "fresh" if is_fresh(s) else "stale"}
        (reuse if item["status"] == "fresh" else stale).append(item)
    sections = [
        s
        for s in (memory.get("sections") or [])
        if isinstance(s, dict) and _useful_section(str(s.get("text") or ""), str(s.get("title") or ""))
    ]
    return {
        "hit": True,
        "reuse_sources": reuse,
        "stale_sources": stale,
        "sections": sections,
        "claims": list(memory.get("claims") or []),
    }


def persist_run_memory(run: dict[str, Any], store: Any) -> bool:
    """把一条验收运行沉淀进记忆（不满足条件则 no-op）。返回是否写入。"""
    if store is None or not should_persist(run):
        return False
    payload = build_memory_payload(run)
    fp = payload.get("fp") or ""
    if not fp:
        return False
    try:
        store.save_memory(fp, payload.get("topic") or "", str(run.get("run_id") or ""), payload)
        return True
    except Exception:
        return False


def memory_prompt_block(view: dict[str, Any]) -> str:
    """把增量视图转成规划 / 撰写用的 prompt 段落（无命中返回空串）。"""
    if not view or not view.get("hit"):
        return ""
    lines: list[str] = ["【历史调研记忆（同一主题此前已验收）】"]
    sections = view.get("sections") or []
    if sections:
        titles = "、".join(str(s.get("title") or "") for s in sections if s.get("title"))
        if titles:
            lines.append(f"- 已定稿章节（可沿用结构、不必从零重研）：{titles}")
    claims = view.get("claims") or []
    if claims:
        lines.append(f"- 已验证主张 {len(claims)} 条，聚焦尚未覆盖的新增事实，不要重复验证")
    reuse = view.get("reuse_sources") or []
    stale = view.get("stale_sources") or []
    if reuse:
        lines.append(
            f"- 可沿用来源 {len(reuse)} 条（P1-P3 且在时效内），无需重复检索："
            + "；".join(str(s.get("url") or "") for s in reuse[:6])
        )
    if stale:
        lines.append(
            f"- 待复核来源 {len(stale)} 条（陈旧/无发布时间），需重新检索确认时效后再引用"
        )
    return "\n".join(lines)