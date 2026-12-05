"""调研质量守门（机械校验层）。

对应 skills/ 下三个 quality skill 的运行时实现：
- grade_source / grade_sources：来源准入与分级（skills/source-triage-grading）
- validate_citations：引用存在性与内容一致性（skills/citation-grounding-check）
- verify_numeric_claims：承重主张的数值支撑核验（skills/claim-verification 的机械层）

设计原则（来自 skill 定义）：
- 不确定时降级而非升级；拒收一个来源远比用错一个来源便宜；
- 按独立来源计数，不按转载数量计数；
- 校验结论必须可解释（每条带 reason），致命失败不允许静默降级。
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

__all__ = [
    "grade_source",
    "grade_sources",
    "validate_citations",
    "verify_numeric_claims",
    "validate_reference_format",
]

# ---------------------------------------------------------------------------
# 来源准入与分级
# ---------------------------------------------------------------------------

# 分级 → 准入决策：P1-P3 接受；P4 降级使用（须归因，不作事实依据）；P5 拒收
_GRADE_DECISION = {
    "P1": "accept",
    "P2": "accept",
    "P3": "accept",
    "P4": "downgrade",
    "P5": "reject",
}

# P1 一手记录：政府/监管/交易所/国际组织
_P1_HOSTS = (
    "gov.cn", ".gov", ".gov.uk", "europa.eu", "un.org", "worldbank.org",
    "imf.org", "oecd.org", "who.int", "wto.org", "cninfo.com.cn",
    "sse.com.cn", "szse.cn", "neeq.com.cn", "sec.gov", "fed.us", "ecb.europa.eu",
)
_P1_TITLE = (
    "招股书", "年报", "年度报告", "财务报告", "财报", "政府公告", "国务院", "工信部",
    "发改委", "统计局", "证监会", "央行", "中国人民银行", "监管文件", "征求意见稿",
)

# P2 严谨二手：学术 / 顶级行研 / 四大与咨询
_P2_HOSTS = (
    "arxiv.org", ".edu", ".edu.cn", "cnki.net", "cnki.com.cn", "wanfangdata.com.cn",
    "nature.com", "science.org", "sciencedirect.com", "springer.com", "ieeexplore.ieee.org",
    "ssrn.com", "mckinsey.com", "bcg.com", "bain.com", "gartner.com", "idc.com",
    "forrester.com", "pwc.com", "deloitte.com", "ey.com", "kpmg.com",
    "iresearch.com.cn", "iimedia.cn", "leadleo.com", "frost.com", "statista.com",
)

# P3 可信报道：主流财经/行业媒体（署名、有信源引述）
_P3_HOSTS = (
    "reuters.com", "bloomberg.com", "ft.com", "wsj.com", "nytimes.com", "economist.com",
    "bbc.com", "caixin.com", "21jingji.com", "yicai.com", "cls.cn", "stcn.com",
    "thepaper.cn", "jiemian.com", "xinhuanet.com", "people.com.cn", "news.cn",
    "cctv.com", "cnr.cn", "techcrunch.com", "theverge.com", "arstechnica.com",
    "36kr.com", "eeo.com.cn", "nbd.com.cn", "electrek.co", "insideevs.com",
    "sina.com.cn", "163.com", "sohu.com", "qq.com", "ifeng.com", "cnbc.com",
)

# P4 归因观点：自媒体/专栏/社区——观点须归因到人或机构，不作事实依据
_P4_HOSTS = (
    "mp.weixin.qq.com", "weixin.qq.com", "zhihu.com", "zhuanlan.zhihu.com",
    "medium.com", "substack.com", "juejin.cn", "blog.csdn.net", "csdn.net",
    "jianshu.com", "sspai.com", "infoq.cn", "geekpark.net", "tmtpost.com",
    "iyiou.com", "pencilnews.cn", "huxiu.com",
)

# P5 无归因衍生：百科/文库/内容农场——默认拒收
_P5_HOSTS = (
    "baike.baidu.com", "wenku.baidu.com", "zhidao.baidu.com", "docin.com",
    "doc88.com", "mbalib.com", "renrendoc.com", "book118.com", "taodocs.com",
    "doc.mbalib.com", "wenku8.com", "baidu wenku", "fandom.com", "wikia.com",
)
_P5_TITLE = ("百度文库", "道客巴巴", "豆丁网", "原创力文档", "人人文库")


def _host(url: str) -> str:
    try:
        host = (urlparse(url or "").netloc or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def grade_source(url: str, title: str = "") -> dict[str, str]:
    """给单个来源打分级标签 + 准入决策。

    优先级：显式 P5（内容农场）> P1 > P2 > P4（具体自媒体域名）> P3（通用门户）> 未识别默认降级。
    不确定时降级而非升级（skill 停止条件）。
    """
    host = _host(url)
    title = title or url or ""

    if any(h in host for h in _P5_HOSTS) or any(t in title for t in _P5_TITLE):
        return {
            "grade": "P5",
            "decision": "reject",
            "reason": "无归因衍生来源（百科/文库/聚合站），拒收",
        }
    if any(h in host for h in _P1_HOSTS) or any(t in title for t in _P1_TITLE):
        return {"grade": "P1", "decision": "accept", "reason": "一手记录（官方/监管/交易所/国际组织）"}
    if any(h in host for h in _P2_HOSTS):
        return {"grade": "P2", "decision": "accept", "reason": "严谨二手（学术/顶级行研/咨询机构）"}
    # P4（具体自媒体域名）先于 P3（通用门户，如 qq.com）判定，避免被通用规则抢先匹配
    if any(h in host for h in _P4_HOSTS):
        return {"grade": "P4", "decision": "downgrade", "reason": "归因观点（自媒体/专栏），使用时须归因、不作事实依据"}
    if any(h in host for h in _P3_HOSTS):
        return {"grade": "P3", "decision": "accept", "reason": "可信报道（主流媒体）"}
    return {
        "grade": "P4",
        "decision": "downgrade",
        "reason": f"未识别来源（{host or '无效URL'}），按归因观点降级使用",
    }


def grade_sources(sources: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """批量分级：返回 (保留列表, 拒收列表)。

    保留的来源就地附加 grade / grade_decision / grade_reason 字段。
    """
    kept: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        url = s.get("url") or s.get("raw_url") or ""
        title = s.get("title") or ""
        g = grade_source(url, title)
        marked = {**s, "grade": g["grade"], "grade_decision": g["decision"], "grade_reason": g["reason"]}
        (rejected if g["decision"] == "reject" else kept).append(marked)
    return kept, rejected


# ---------------------------------------------------------------------------
# 引用存在性与内容一致性
# ---------------------------------------------------------------------------

def _norm_url(url: str) -> str:
    u = (url or "").strip().lower()
    u = u.split("#", 1)[0].split("?", 1)[0]
    return u[:-1] if u.endswith("/") else u


_INTEXT_RE = re.compile(r"\[(\d{1,2})\]")


def validate_citations(
    body_html: str, refs: list[dict[str, Any]], sources: list[dict[str, Any]]
) -> dict[str, Any]:
    """校验报告引用的编号对齐与来源在证据池。

    Checks（对应 skill 的判断原则）：
    - 正文 [n] 必须有对应参考文献 n（缺失 = 致命，疑似编造引用）；
    - 每条参考文献应至少被正文引用一次（未引用 = 可修）；
    - 参考文献 URL 应能对应到证据池中的来源（完全不在池中 = 致命；
      同域不同路径 = 可修，待人工确认）。

    Returns:
        {"ok", "total_refs", "total_cited", "fatal": [...], "fixable": [...],
         "fatal_count", "fixable_count"}
    """
    cited = {int(m) for m in _INTEXT_RE.findall(body_html or "")}
    pool = {_norm_url(s.get("url") or s.get("raw_url") or "") for s in sources or []}
    pool_domains = {_host(u) for u in pool if u}

    fatal: list[dict[str, Any]] = []
    fixable: list[dict[str, Any]] = []
    for idx, r in enumerate(refs or [], start=1):
        url = _norm_url(r.get("url") or "")
        if idx in cited:
            if url and url not in pool:
                if _host(url) in pool_domains:
                    fixable.append({
                        "n": idx,
                        "issue": "同域不同路径",
                        "detail": f"参考文献[{idx}] 的 URL 与证据池来源同域但路径不同，待人工确认",
                        "suggestion": "核对是否为同一来源的转写，确认后更新证据池或替换引用",
                    })
                else:
                    fatal.append({
                        "n": idx,
                        "issue": "来源不在证据池",
                        "detail": f"参考文献[{idx}] 的 URL ({url}) 不在检索证据池中，疑似编造引用",
                        "suggestion": "返工：删除该引用或替换为证据池内的真实来源，不允许静默降级",
                    })
        else:
            fixable.append({
                "n": idx,
                "issue": "未被正文引用",
                "detail": f"参考文献[{idx}] 未被正文任何 [n] 引用",
                "suggestion": "批量修复：从参考文献列表移除，或补上正文引用",
            })
    for n in sorted(cited - set(range(1, len(refs or []) + 1))):
        fatal.append({
            "n": n,
            "issue": "编号越界",
            "detail": f"正文引用 [{n}] 不存在对应参考文献（共 {len(refs or [])} 条）",
            "suggestion": "返工：补齐该编号的参考文献或删除正文引用",
        })
    return {
        "ok": not fatal,
        "total_refs": len(refs or []),
        "total_cited": len(cited),
        "fatal": fatal,
        "fixable": fixable,
        "fatal_count": len(fatal),
        "fixable_count": len(fixable),
    }


# ---------------------------------------------------------------------------
# 参考资料条目格式校验（阶段三审查用）
# ---------------------------------------------------------------------------

# 目标格式：[n] 机构/作者 (年份). 标题. [原文](url)
_REF_FORMAT_OK_RE = re.compile(r"^\[(\d{1,2})\]\s+\S+")
_REF_BULLET_RE = re.compile(r"^(?:[-*+•·]|（|\(|【|\[原文\])")
_REF_NUM_PREFIX_RE = re.compile(r"^(?:\d{1,2}\s*[.)、．]\s*|\[\d{1,2}\]\s*)")


def validate_reference_format(refs: list[dict[str, Any]]) -> dict[str, Any]:
    """校验参考资料条目是否为目标格式：[x] 机构/作者 (年份). 标题. 原文。

    refs 输入为 report_mapper 解析出的清单（label / url / date）。

    判定口径：
    - 缺 URL：fatal（无可溯源原文链接，等于无法核验）；
    - 条目不是「[n] 开头」：fatal（编号被浏览器列表序号覆盖、或被改写成 1. 形式，
      正文角标将无法与清单对齐）；
    - 缺标题（只剩机构/网址）：fixable；
    - 缺年份：fixable（日期可由 sources 回填，缺失不阻断）；
    - 出现无序列表符号、全角括号等非法前缀：fixable。

    Returns:
        {"ok", "total", "issue_count", "fatal": [...], "fixable": [...]}
    """
    fatal: list[dict[str, Any]] = []
    fixable: list[dict[str, Any]] = []
    for idx, r in enumerate(refs or [], start=1):
        label = str(r.get("label") or "").strip()
        url = str(r.get("url") or "").strip()
        n = f"[{idx}]"
        if not url:
            fatal.append({
                "n": idx,
                "issue": "缺原文链接",
                "detail": f"参考资料{n}「{label[:60]}」没有原文 URL，无法溯源",
                "suggestion": f"返工：为{n}补上证据池中的真实来源链接",
            })
            continue
        if not _REF_FORMAT_OK_RE.match(label):
            fatal.append({
                "n": idx,
                "issue": "编号前缀缺失",
                "detail": f"参考资料{n}条目未以「{n}」开头（疑似被列表自动序号覆盖或写成 1. 形式）",
                "suggestion": f"返工：条目改为「{n} 机构/作者 (年份). 标题. 原文」格式",
            })
            continue
        if _REF_BULLET_RE.match(label):
            fixable.append({
                "n": idx,
                "issue": "非法前缀",
                "detail": f"参考资料{n}条目以无序列表符号或括号开头",
                "suggestion": "去掉 - * • （ ( 【 等前缀，统一用 [n] 编号开头",
            })
        body = _REF_NUM_PREFIX_RE.sub("", label)
        # 「机构/作者 (年份). 标题.」：按句点切段，至少要有机构与标题两段
        segments = [s for s in re.split(r"[.。]\s*", body) if s.strip()]
        if len(segments) < 2:
            fixable.append({
                "n": idx,
                "issue": "标题缺失",
                "detail": f"参考资料{n}只有「{body[:40]}」，缺少「机构 (年份). 标题.」",
                "suggestion": "补上机构/作者、年份与标题，格式：[x] 机构/作者 (年份). 标题. 原文",
            })
        elif not re.search(r"(\d{4}|n\.d\.|佚名|不详)", body):
            fixable.append({
                "n": idx,
                "issue": "缺年份",
                "detail": f"参考资料{n}未标注发布年份",
                "suggestion": "补上 (年份)，查不到写 (n.d.)，不要编造年份",
            })
    return {
        "ok": not fatal,
        "total": len(refs or []),
        "issue_count": len(fatal) + len(fixable),
        "fatal": fatal,
        "fixable": fixable,
        "fatal_count": len(fatal),
        "fixable_count": len(fixable),
    }


# ---------------------------------------------------------------------------
# 承重主张的数值支撑核验（机械层）
# ---------------------------------------------------------------------------

# 数字 + 可选单位（% / 万亿 / 亿 / 万）；逗号/空格归一化后匹配
_NUM_TOKEN_RE = re.compile(r"\d[\d,，]*(?:\.\d+)?\s*(?:%|万亿|亿美元|亿|万|‰)?")


def verify_numeric_claims(
    claims: list[str], evidence_texts: list[str]
) -> dict[str, Any]:
    """核验承重主张里的数值是否能在证据池中找到支撑。

    证据池 = 检索 context + 来源标题（独立于报告正文，避免自我印证）。
    结论四态中的机械子集：supported / partial(存疑) / insufficient / qualitative。

    注意：这是主张核验的机械下界——数字找不到只代表「证据池中没有同形数字」，
    可能是单位换算/口径差异，verdict=partial/insufficient 时应触发独立核验 pass
    （或标注「待加强」），而不是直接判死。
    """
    evidence = "".join(t or "" for t in evidence_texts or [])
    evidence_norm = re.sub(r"[,，\s]", "", evidence)
    results: list[dict[str, Any]] = []
    counts = {"supported": 0, "partial": 0, "insufficient": 0, "qualitative": 0}
    for text in claims or []:
        if not (text or "").strip():
            continue
        tokens = [re.sub(r"[\s,，]", "", m.group(0)) for m in _NUM_TOKEN_RE.finditer(text)]
        tokens = [t for t in tokens if t and not set(t) <= {"."}]
        if not tokens:
            counts["qualitative"] += 1
            results.append({"text": text, "verdict": "qualitative", "numbers": [], "missing": []})
            continue
        missing = [t for t in tokens if t not in evidence_norm]
        if not missing:
            verdict = "supported"
        elif len(missing) < len(tokens):
            verdict = "partial"
        else:
            verdict = "insufficient"
        counts[verdict] += 1
        results.append({"text": text, "verdict": verdict, "numbers": tokens, "missing": missing})
    return {
        "claims": results,
        "supported_count": counts["supported"],
        "partial_count": counts["partial"],
        "insufficient_count": counts["insufficient"],
        "qualitative_count": counts["qualitative"],
    }