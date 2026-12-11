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

import math
import re
import time
from typing import Any, Optional

# 时效阈值：来源发布超过该天数即视为 stale，需要复核而非直接沿用（按天）
STALE_DAYS = 365

# 可复用的分级：1/2 级入池来源可沿用；3 级拒收不沿用。
# 兼容历史已存来源的旧分级值（P1/P2/P3 可复用，P4/P5 不可复用），旧值随 365 天时效自然淘汰。
_REUSABLE_GRADES = {"1", "2", "P1", "P2", "P3"}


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


# 通用调研修饰字：行业/产业/市场/调研/分析/报告/发展/现状/趋势/前景/中国/全球/区域/研究 拆字
# 词法匹配时剔除含这些字的 2-gram，避免「行业调研」「市场分析」等通用后缀造成误命中
_TOPIC_STOP_CHARS = set("行业产市场调研分析报告发展现状趋势前景中国全球区域究")
_LEXICAL_THRESHOLD = 0.5

# 语义召回（bge-m3 余弦）：仅在词法未命中时兜底，避免每次 plan 都付 embedding 延迟
_SEM_HARD_THRESHOLD = 0.50  # 明显相关直接命中
_SEM_SOFT_THRESHOLD = 0.45  # 中等相关需配合 margin 才命中
_SEM_MARGIN = 0.10  # 最优与次优记忆的分差，防止在多记忆中随机挑一个


def _topic_ngrams(text: str, n: int = 2) -> set[str]:
    """规范化后取 n-gram，剔除含通用修饰字的项（用于主题相似度计算）。"""
    t = _norm_topic(text)
    if len(t) < n:
        return set()
    grams = set()
    for i in range(len(t) - n + 1):
        g = t[i:i + n]
        if any(ch in _TOPIC_STOP_CHARS for ch in g):
            continue
        grams.add(g)
    return grams


# n-gram 进程内缓存：gram 是 topic 文本的纯函数，记忆写少读多，跨调用复用
# （词法匹配的瓶颈是对每条记忆重算 gram；缓存后 N=2000 扫描从 ~10ms 降到 ~1ms）
_grams_cache: dict[str, set[str]] = {}


def _topic_ngrams_cached(text: str) -> set[str]:
    grams = _grams_cache.get(text)
    if grams is None:
        grams = _topic_ngrams(text)
        _grams_cache[text] = grams
    return grams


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


def _fuzzy_match_memory(
    query: str, topics: list[dict[str, Any]]
) -> Optional[tuple[str, float]]:
    """精确 fp 未命中时，按词法相似度召回邻近主题记忆，返回 (fp, score) 或 None。

    口径（score 取最优，阈值见 _LEXICAL_THRESHOLD）：
    - 精确等价 → 直接返回 (fp, 1.0)；
    - 规范化后一方包含另一方 → score=1.0（强信号，不依赖阈值）；
    - 否则取「剔除通用修饰字后的 2-gram overlap（Szymkiewicz-Simpson = 交集/较小集合）」；
    - score >= 阈值才视为候选，取最高者。
    入参 topics 为轻量 [{fp, topic}]，不含 payload（避免全量加载大 payload）。
    """
    q = _norm_topic(query)
    if len(q) < 2:
        return None
    q_grams = _topic_ngrams_cached(query)
    best_fp: Optional[str] = None
    best_score = 0.0
    for item in topics:
        topic = item.get("topic") or ""
        m = _norm_topic(topic)
        if len(m) < 2:
            continue
        if q == m:
            return (item["fp"], 1.0)
        if q in m or m in q:
            score = 1.0
        else:
            m_grams = _topic_ngrams_cached(topic)
            if not q_grams or not m_grams:
                continue
            score = len(q_grams & m_grams) / min(len(q_grams), len(m_grams))
        if score >= _LEXICAL_THRESHOLD and score > best_score:
            best_score = score
            best_fp = item["fp"]
    return (best_fp, best_score) if best_fp is not None else None


# ---- 语义召回（embedding 余弦）：惰性构建，仅词法漏召回时兜底 ----
_embeddings = None  # langchain embeddings 实例，惰性构建
_embeddings_tried = False  # 是否已尝试构建（失败后不再重试，避免反复打 API）
_emb_cache: dict[tuple[str, str], list[float]] = {}  # (fp, topic) -> 向量，进程内惰性缓存


def _get_embeddings():
    """惰性构建 embeddings 实例；配置缺失或构建失败返回 None（不影响词法路径）。"""
    global _embeddings, _embeddings_tried
    if _embeddings is not None:
        return _embeddings
    if _embeddings_tried:
        return None
    _embeddings_tried = True
    try:
        import os
        # 确保 .env 桥接已执行（EMBEDDING / OPENAI_API_KEY / OPENAI_BASE_URL）
        if not os.environ.get("EMBEDDING"):
            try:
                import backend.config.settings  # noqa: F401  触发 _bridge_env()
            except Exception:
                pass
        emb_str = os.environ.get("EMBEDDING", "")
        provider, _, model = emb_str.partition(":")
        if not provider or not model:
            return None
        from backend.memory.embeddings import Memory

        inst = Memory(provider, model).get_embeddings()
        _embeddings = inst
        return inst
    except Exception:
        return None


def _cosine(a: list[float], b: list[float]) -> float:
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def _semantic_match_memory(
    query: str, store: Any
) -> Optional[tuple[str, float]]:
    """词法未命中时的语义兜底：bge-m3 余弦相似度，返回 (fp, score) 或 None。

    记忆向量进程内惰性缓存（按 (fp, topic) 寻址，topic 变更自动失效）；
    query + 缺失记忆向量一次 batch 编码（~0.4s）。命中规则：
    - best >= 0.50 直接命中；或
    - best >= 0.45 且与次优分差 >= 0.10（避免在多记忆里随机挑一个）。
    任何异常（API 不可用等）返回 None，降级为无命中，不影响主流程。
    """
    emb = _get_embeddings()
    if emb is None:
        return None
    try:
        topics = store.all_memory_topics()
        if not topics:
            return None
        missing = [t for t in topics if (t["fp"], t["topic"]) not in _emb_cache]
        # query + 缺失记忆向量一次 batch 编码，省一次往返
        vecs = emb.embed_documents([query] + [t["topic"] for t in missing])
        q_vec = vecs[0]
        for t, v in zip(missing, vecs[1:]):
            _emb_cache[(t["fp"], t["topic"])] = v
        scored: list[tuple[str, float]] = []
        for t in topics:
            v = _emb_cache.get((t["fp"], t["topic"]))
            if v is None:
                continue
            scored.append((t["fp"], _cosine(q_vec, v)))
        if not scored:
            return None
        scored.sort(key=lambda x: x[1], reverse=True)
        best_fp, best = scored[0]
        second = scored[1][1] if len(scored) > 1 else 0.0
        if best >= _SEM_HARD_THRESHOLD or (
            best >= _SEM_SOFT_THRESHOLD and (best - second) >= _SEM_MARGIN
        ):
            return (best_fp, best)
        return None
    except Exception:
        return None


def recall_memory(query: str, store: Any) -> Optional[dict[str, Any]]:
    """读取与当前 query 同主题的记忆；无 store 或无命中返回 None。

    两级召回（先快后慢）：
    1. 精确主题指纹 → 直接返回；
    2. 词法相似度（子串 / 剔通用字 2-gram overlap，~1ms）→ 命中则返回；
    3. 词法未命中时才调 embedding 做语义兜底（~0.4s），让「创新药」也能复用
       「生物医药行业调研」的成果。常见词法命中路径不付语义延迟。
    词法/语义匹配只用轻量 topic 列表选出 fp，命中才加载单条 payload（避免全量解析）。
    命中的 payload 运行时注入 _match（不写库、不改签名），仅供验证与可观测。
    """
    if store is None:
        return None
    fp = topic_fingerprint(query)
    if not fp:
        return None
    try:
        hit = store.load_memory(fp)
        if hit:
            hit["_match"] = {"reason": "exact", "score": 1.0}
            return hit
        # 精确未命中 → 词法召回邻近主题（存储口径仍是精确 fp，仅召回放宽）
        matched = _fuzzy_match_memory(query, store.all_memory_topics())
        if matched:
            hit_fp, score = matched
            mem = store.load_memory(hit_fp)
            if mem:
                mem["_match"] = {"reason": "lexical", "score": round(score, 3)}
                return mem
        # 词法未命中 → 语义兜底（embedding 余弦，~0.4s；仅此处付费，词法命中路径不受影响）
        sem = _semantic_match_memory(query, store)
        if sem:
            hit_fp, score = sem
            mem = store.load_memory(hit_fp)
            if mem:
                mem["_match"] = {"reason": "semantic", "score": round(score, 3)}
                return mem
        return None
    except Exception:
        return None


def incremental_view(memory: Optional[dict[str, Any]]) -> dict[str, Any]:
    """把记忆转成「增量决策视图」。

    三类可复用资产分开统计，避免「复用 N 章」被误解成直接照搬旧正文：
    - reuse_sources：1/2 级（含旧 P1-P3）且有发布时间且在 365 天内，可直接并入证据池、不重复检索；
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
            f"- 可沿用来源 {len(reuse)} 条（1/2 级且在时效内），无需重复检索："
            + "；".join(str(s.get("url") or "") for s in reuse[:6])
        )
    if stale:
        lines.append(
            f"- 待复核来源 {len(stale)} 条（陈旧/无发布时间），需重新检索确认时效后再引用"
        )
    return "\n".join(lines)