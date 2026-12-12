"""报告映射：researcher 的 markdown 报告 → 前端 RealReport 结构。

前端 realApi.ts 的 RealReport：
  {topic, summary, coverage, partial, cagr,
   takeaways:[{text, strength, refs}],
   citations:[{title, source, date, strength}],
   sections:[{heading, kind, paragraphs, bullets, series, unit, bars, swot, risks}]}

researcher 产出 markdown 字符串 + sources 列表。
本模块解析 markdown 切分为 sections，sources 转为 citations。
swot/risks/bars/series 等结构化组件降级为 prose（前端自动回退到纯文本）。

参考资料：正文里的「参考资料」章节与解析出的 refs 合并成一份清单，
放在报告末尾（section heading = 「参考资料」），正文角标 [n] 仍可跳转到对应条目。

对应 skills/ 下两个报告 skill 的运行时实现：
- 解析与规范化（markdown→RealReport）：skills/report-markdown-normalizer
- 章节骨架合规校验：skills/report-structure-schema-check（骨架定义在 backend/report_spec.py）
"""
import json
import re
from typing import Any, Optional


def markdown_to_real_report(
    markdown_text: str,
    sources: Optional[list[dict[str, Any]]] = None,
    query: str = "",
    context: str = "",
    depth: str = "deep",
) -> dict[str, Any]:
    """把 researcher 的 markdown 报告转换为前端 RealReport 结构。

    整体 markdown → HTML（支持表格/代码块），存为单个 kind="markdown" 的 section，
    前端 report.ts 的 markdown 分支用 innerHTML 渲染。

    depth 决定结构校验用哪套骨架（见 backend/report_spec.py）。
    """
    import markdown as md

    # 标题去序号：模型常把 prompt 里的编号抄进标题（## 3. 市场规模与增长）。
    # 摘要/核心结论被剥离后正文首章序号就从「3.」开始，这里统一剥掉，
    # 序号交给排版层（前端 sec-index / 目录）生成。
    # 必须在抽取 takeaways / 参考文献之前处理，保证章节匹配不受序号影响。
    markdown_text = _strip_heading_numbers(markdown_text)

    takeaways = _extract_takeaways(markdown_text)

    # 正文里的「参考资料」章节：剥离出来，稍后与后端 refs 合并成一份「参考资料」清单
    body_md, ref_items = _extract_reference_items(markdown_text)

    # 前端已有独立展示区（摘要卡片 / KEY TAKEAWAYS / REF 引用区），
    # 剥离 markdown 中的同名章节，避免内容重复
    body = _strip_sections(body_md, _SUMMARY_HEADS)
    if takeaways:
        body = _strip_sections(body, _CONCLUSION_HEADS)

    # 剥离 LLM 直出的 chart-spec / charts JSON 围栏（已单独提取为 charts，
    # 留在正文会以代码块形式显示原始 JSON）
    body = _strip_chart_blocks(body)

    html = md.markdown(body, extensions=["tables", "fenced_code"])
    # ref_items 已由 _build_reference_section 合并进末尾清单，这里只做编号基准，不重复渲染
    html, refs = _linkify_inline_citations(html, context, sources, ref_items=ref_items)

    # refs 仍为空时用检索 sources 兜底，保证报告末尾有参考资料清单
    if not refs and sources:
        refs = _refs_from_sources(sources)
        # 此路径下正文 [n] 没有编号基准，需再按兜底清单把纯文本角标链接化
        html = _linkify_plain_citation_numbers(html, refs)

    # 统一补全发布时间：用来源 URL 回查 sources 里的 published_at
    date_map = _build_date_map(sources)
    refs = _attach_ref_dates(refs, date_map)

    sections = [{"heading": "", "kind": "markdown", "paragraphs": [html]}]
    ref_html = _build_reference_section(refs, ref_items)
    if ref_html:
        sections.append({"heading": "参考资料", "kind": "markdown", "paragraphs": [ref_html]})
    citations = (
        [
            {
                "title": r["label"],
                "source": r["url"],
                "date": r.get("date", ""),
                "strength": "inferred",
                "grade": _grade_of(r["url"], sources),
            }
            for r in refs
        ]
        if refs
        else _build_citations(sources)
    )
    summary = _extract_summary(markdown_text)
    if summary:
        # 摘要里的引用也换成编号，保持与正文一致（摘要为纯文本，[n] 由前端链接化）
        summary = _numericize_plain_text(summary, refs)
        summary = _normalize_plain_citations(summary)
    charts = _extract_charts(markdown_text)
    if not charts:
        # 兜底：从正文真实数值生成至少一张图表，保证报告含图表
        charts = _fallback_chart(markdown_text)
    structure = _check_structure(
        html,
        depth,
        has_summary=bool(summary),
        # 前端在 takeaways 为空时会从摘要回退生成核心结论，故摘要存在即视为满足
        has_takeaways=bool(takeaways) or bool(summary),
        has_references=bool(refs or ref_items),
        # 这些章节在正文里被剥离、由前端独立区块渲染，计入覆盖度避免误报未覆盖
        extra=_stripped_titles(
            has_summary=bool(summary),
            has_takeaways=bool(takeaways),
            has_references=bool(refs or ref_items),
        ),
    )

    # 质量守门（skills/citation-grounding-check + claim-verification 机械层）：
    # 结果并入 structure.quality，随报告一起返回，前端在格式体检条上展示
    from .quality_guards import validate_citations, verify_numeric_claims

    citation_check = validate_citations(html, refs, sources)
    claim_texts = [t.get("text") or "" for t in takeaways]
    if summary:
        claim_texts.append(summary)
    evidence_pool = [context or ""] + [s.get("title") or "" for s in sources or []]
    claim_check = verify_numeric_claims(claim_texts, evidence_pool)
    claim_issues = claim_check["partial_count"] + claim_check["insufficient_count"]
    structure["quality"] = {
        "citation_ok": bool(citation_check["ok"]),
        "citation_issues": citation_check["fatal_count"] + citation_check["fixable_count"],
        "claim_ok": claim_issues == 0,
        "claim_issues": claim_issues,
        "claim_supported": claim_check["supported_count"],
        "claim_total": (
            claim_check["supported_count"]
            + claim_check["partial_count"]
            + claim_check["insufficient_count"]
        ),
    }

    return {
        "topic": query or _extract_title(markdown_text),
        "summary": summary,
        "takeaways": takeaways,
        "charts": charts,
        "citations": citations,
        "sections": sections,
        "structure": structure,
        "coverage": min(1.0, len(sources or []) / 10) if sources else 0.5,
        "cagr": _extract_cagr(markdown_text),
        "partial": False,
    }


# CAGR 表述：显式缩写 + 中文说法（「年复合增长率」「年均增长率」等）
_CAGR_PATTERNS = (
    r"CAGR[^0-9%]{0,12}(\d+(?:\.\d+)?)\s*%",
    r"(?:年复合增长率|复合增长率|年均复合增长率|年均增长率)[^0-9%]{0,12}(\d+(?:\.\d+)?)\s*%",
)


def _extract_cagr(markdown: str) -> Optional[str]:
    """从报告正文提取复合增长率（如「CAGR 约 82%」→ "82%"）。

    报告里没有这个指标时返回 None —— 前端会改用其它真实数据（如引用来源数），
    不再显示空的「三年 CAGR —」。
    """
    for pattern in _CAGR_PATTERNS:
        m = re.search(pattern, markdown, re.I)
        if m:
            value = float(m.group(1))
            if 0 <= value <= 1000:
                return f"{value:g}%"
    return None


def _build_org_url_map(
    context: str, sources: Optional[list[dict[str, Any]]] = None
) -> dict[str, str]:
    """从 research context 建立「机构名 → URL」映射。

    context 每个来源块形如：
        Source: https://example.com/x
        Title: 标题
        Content: 标题
        证券之星
        2026-05-12 ...
    机构名常出现在 Content 的前几行（如「证券之星」「毕马威KPMG」）。
    """
    org_map: dict[str, str] = {}
    if not context:
        return org_map

    blocks = re.split(r"(?m)^Source:\s*", context)
    for block in blocks[1:]:
        url_match = re.match(r"(\S+)", block)
        if not url_match:
            continue
        url = url_match.group(1).strip()
        if not url.startswith(("http://", "https://")):
            continue
        # 收集来源块里的机构名候选：仅 Content 前几行（作者/机构行）+ Title 分隔符尾部
        lines = [ln.strip() for ln in block[:1200].split("\n") if ln.strip()]
        candidates: list[str] = []
        for ln in lines[:8]:
            if ln.startswith(("Title:", "Content:")):
                cand = re.sub(r"^(?:Title|Content):\s*", "", ln).strip()
                # 标题常用 — _ | 分隔站点名，取最后一段作为机构名
                for sep in ("—", "－", "_", "|", "｜"):
                    if sep in cand:
                        tail = cand.rsplit(sep, 1)[-1].strip()
                        if 2 <= len(tail) <= 14:
                            candidates.append(tail)
            else:
                candidates.append(ln)
        for cand in candidates:
            # 机构名特征：2-14 字符，含中文或已知英文机构，不含日期/长句
            if 2 <= len(cand) <= 14 and not re.search(r"\d{4}[-/年]", cand):
                if re.search(r"[\u4e00-\u9fff]", cand) or re.search(
                    r"(?i)kpmg|pwc|spg|deloitte|ey|cn\w+", cand
                ):
                    if not re.search(r"文章|阅读|查看|发布于|来源|作者|相关|研究员|北京|上海", cand):
                        org_map.setdefault(cand, url)

    # 域名兜底：常见机构域名 → 中文名（context 里机构名埋在正文中段时）
    domain_orgs = {
        "spgchinaratings": "标普信评",
        "pwccn": "普华永道",
        "kpmg": "毕马威",
        "deloitte": "德勤",
        "ey.com": "安永",
        "nea.gov.cn": "国家能源局",
        "cnesa": "CNESA",
        "faxiangongchang": "天下工厂产业研究院",
        "infolink-group": "InfoLink",
        "cninsights": "中信证券研究",
    }
    # 从所有已知 URL（sources + 已提取映射）里按域名兜底
    all_urls = {v for v in org_map.values()}
    for s in sources or []:
        for key in ("url", "raw_url", "title"):
            val = s.get(key) if isinstance(s, dict) else None
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                all_urls.add(val)
    for domain, org in domain_orgs.items():
        for url in all_urls:
            if domain in url.lower():
                org_map[org] = url
                # 清除误抓：「国家能源局」散落在标普 PDF 正文被当作该 PDF 的机构名
                for k, v in list(org_map.items()):
                    if v == url and k != org and k in org:
                        org_map.pop(k, None)
                break
    return org_map


def _linkify_inline_citations(
    html: str,
    context: str,
    sources: Optional[list[dict[str, Any]]] = None,
    ref_items: Optional[list[dict[str, Any]]] = None,
) -> tuple[str, list[dict[str, str]]]:
    """把正文里的「（机构名，日期）」改成编号角标 [n]，并返回参考文献清单。

    - 正文只留 [n]，不再出现机构名与日期，避免打断阅读；
    - 角标可点击跳转到报告末尾的参考文献列表；
    - LLM 直出的纯文本 [n] 角标转成可点击链接，编号以正文「参考文献 /
      信息来源」章节的条目顺序为基准（ref_items）；
    - 裸 URL 仍然转成可点击链接。
    """
    from html.parser import HTMLParser

    # 以正文献目清单为编号基准：ref_items[i] 固定占编号 i+1
    base_refs: list[dict[str, str]] = []
    for item in ref_items or []:
        text = re.sub(r"https?://\S+", "", item.get("text") or "")
        text = text.strip(" ；;，,、-")
        if not text:
            continue
        urls = item.get("urls") or []
        base_refs.append({"label": text, "url": urls[0] if urls else ""})

    org_map = _build_org_url_map(context, sources)
    cands: list[dict[str, str]] = list(base_refs)  # 候选引用（稍后按出现顺序编号）
    cand_index: dict[str, int] = {}
    for i, r in enumerate(cands):
        if r["url"]:
            cand_index[r["url"]] = i

    def add_cand(label: str, url: str) -> int:
        """登记候选引用，相同来源复用同一条。"""
        key = url or label
        if key in cand_index:
            return cand_index[key]
        # 无 URL 的引用按机构名匹配基准条目，避免同一来源产生两条参考文献
        if not url and base_refs:
            name = re.split(r"[,，;；]", label)[0].strip()
            if len(name) >= 2:
                for i, r in enumerate(cands[: len(base_refs)]):
                    rl = r.get("label") or ""
                    if name in rl or rl in name:
                        cand_index[key] = i
                        return i
        cand_index[key] = len(cands)
        cands.append({"label": label, "url": url})
        return cand_index[key]

    def token(label: str, url: str) -> str:
        # 去掉「数据来源：」这类前缀，避免同一来源产生两条参考文献
        label = re.sub(r"^(数据来源|资料来源|来源)\s*[:：]\s*", "", label).strip()
        return f"\x00C{add_cand(label, url)}\x00"

    # 1) 已经是「机构名，日期」链接的 → 占位标记
    def link_repl(m: re.Match[str]) -> str:
        href = m.group(1)
        text = m.group(2).strip()
        if not _is_cite_label(text):
            return m.group(0)
        return token(text, href)

    html = re.sub(r'<a\s+href="([^"]+)"[^>]*>([^<]{1,60})</a>', link_repl, html)

    # 2) 纯文本「（机构名，日期）」/「（机构名，日期；机构名2，日期2）」→ 编号角标
    cite_re = re.compile(r"（([^（）]{2,80})）")

    base_n = len(base_refs)

    def num_repl(m: re.Match[str]) -> str:
        n = int(m.group(1))
        if 1 <= n <= base_n:
            label = cands[n - 1]["label"]
            return (
                f'<a class="cite-ref" href="#ref-{n}" data-ai-ref="ref-{n}" '
                f'title="{html_escape(label)}">[{n}]</a>'
            )
        return m.group(0)

    class _Linkifier(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=False)
            self.out: list[str] = []
            self.skip = 0  # 在 <a>/<script>/<style> 内不处理

        def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
            if tag in ("a", "script", "style"):
                self.skip += 1
            attr_s = " ".join(f'{k}="{v or ""}"' for k, v in attrs)
            self.out.append(f"<{tag}{(' ' + attr_s) if attr_s else ''}>")

        def handle_endtag(self, tag: str) -> None:
            if tag in ("a", "script", "style") and self.skip > 0:
                self.skip -= 1
            self.out.append(f"</{tag}>")

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
            attr_s = " ".join(f'{k}="{v or ""}"' for k, v in attrs)
            self.out.append(f"<{tag}{(' ' + attr_s) if attr_s else ''}/>")

        def handle_data(self, data: str) -> None:
            if self.skip == 0:
                # 0) LLM 直出的纯文本 [n] 角标 → 可点击链接（编号与 ref_items 对齐）
                if base_n and "[" in data:
                    data = re.sub(r"\[(\d{1,2})\]", num_repl, data)
                # 1) 裸 URL 文本 → 可点击链接（参考来源章节里的 URL）
                if "http://" in data or "https://" in data:
                    url_re = re.compile(r"(https?://[^\s<>\"'，。；）)]+)")
                    data = url_re.sub(
                        lambda m: f'<a href="{html_escape(m.group(1))}" target="_blank" rel="noopener noreferrer">{html_escape(m.group(1))}</a>',
                        data,
                    )
            if self.skip == 0 and ("（" in data or "(" in data):

                def repl(m: re.Match[str]) -> str:
                    inner = m.group(1)
                    parts = [p.strip() for p in re.split(r"[；;]", inner) if p.strip()]
                    linked: list[str] = []
                    for part in parts:
                        if re.fullmatch(r"\x00C\d+\x00", part):
                            linked.append(part)  # 已是占位标记，去掉外层括号
                            continue
                        lm = re.search(r'href="([^"]+)"[^>]*>([^<]{1,80})</a>', part)
                        if lm and not lm.group(2).startswith("http"):
                            # 括号内的链接视为引用，登记为编号（标题过长时截断）
                            label = lm.group(2).strip()
                            linked.append(token(label[:30], lm.group(1)))
                            continue
                        if not _is_cite_label(part):
                            return m.group(0)  # 不是「机构，日期」形式，整段原样保留
                        name = re.split(r"[,，]", part)[0].strip()
                        url = org_map.get(name)
                        if not url:
                            for k, v in org_map.items():
                                if name and (name in k or k in name):
                                    url = v
                                    break
                        linked.append(token(part.replace(" ", ""), url))
                    return "".join(linked)

                def repl_half(m: re.Match[str]) -> str:
                    # 半角括号用途极广（公式、括注、英文括注），仅当内容是「机构,年份」引用标记时才转换
                    inner = m.group(1).strip()
                    if not _is_cite_label(inner):
                        return m.group(0)
                    name = re.split(r"[,，]", inner)[0].strip()
                    url = org_map.get(name)
                    if not url:
                        for k, v in org_map.items():
                            if name and (name in k or k in name):
                                url = v
                                break
                    return token(inner.replace(" ", ""), url)

                data = cite_re.sub(repl, data)
                data = re.sub(r"\(([^()]{2,80})\)", repl_half, data)
            self.out.append(data)

        def handle_entityref(self, name: str) -> None:
            self.out.append(f"&{name};")

        def handle_charref(self, name: str) -> None:
            self.out.append(f"&#{name};")

        def handle_comment(self, data: str) -> None:
            self.out.append(f"<!--{data}-->")

    p = _Linkifier()
    p.feed(html)
    html = "".join(p.out)

    # 去掉包裹引用角标的外层括号（角标可能跨标签，故在拼装后统一处理）
    html = re.sub(r"（\s*((?:\x00C\d+\x00)+)\s*）", r"\1", html)

    # 3) 编号：基准条目（ref_items）固定占 1..N，其余按正文首次出现顺序接续编号，
    #    保证 [n] 与参考文献列表一致
    order: list[int] = list(range(base_n))
    number: dict[int, int] = {i: i + 1 for i in range(base_n)}
    for m in re.finditer(r"\x00C(\d+)\x00", html):
        idx = int(m.group(1))
        if idx not in number:
            number[idx] = len(order) + 1
            order.append(idx)

    def token_repl(m: re.Match[str]) -> str:
        idx = int(m.group(1))
        n = number[idx]
        label = cands[idx]["label"]
        return (
            f'<a class="cite-ref" href="#ref-{n}" data-ai-ref="ref-{n}" '
            f'title="{html_escape(label)}">[{n}]</a>'
        )

    html = re.sub(r"\x00C(\d+)\x00", token_repl, html)
    html = re.sub(r"（\s*((?:<a class=\"cite-ref\"[^>]*>\[\d+\]</a>)+)\s*）", r"\1", html)
    refs = [cands[i] for i in order]
    return html, refs


def _linkify_plain_citation_numbers(
    html: str, refs: Optional[list[dict[str, str]]] = None
) -> str:
    """把正文纯文本 [n] 角标转成跳到参考文献的可点击链接。

    用于「正文没有「参考文献」章、参考资料由 sources 兜底生成」的场景：
    此时 `_linkify_inline_citations` 没有编号基准，正文 [n] 会残留纯文本。
    编号基准即传入 refs 的顺序（1..N），越界编号保持原样。
    """
    refs = refs or []
    if not refs or "[" not in html:
        return html

    # 先摘掉已有链接，避免把 <a> 内的 [n] 二次链接化
    saved: list[str] = []

    def _protect(m: re.Match[str]) -> str:
        saved.append(m.group(0))
        return f"\x01{len(saved) - 1}\x01"

    tmp = re.sub(r"<a\b[^>]*>.*?</a>", _protect, html, flags=re.S | re.I)

    def _num(m: re.Match[str]) -> str:
        n = int(m.group(1))
        if not 1 <= n <= len(refs):
            return m.group(0)
        label = html_escape(refs[n - 1].get("label") or "")
        return (
            f'<a class="cite-ref" href="#ref-{n}" data-ai-ref="ref-{n}" '
            f'title="{label}">[{n}]</a>'
        )

    tmp = re.sub(r"\[(\d{1,2})\]", _num, tmp)
    return re.sub(r"\x01(\d+)\x01", lambda m: saved[int(m.group(1))], tmp)


def _is_cite_label(text: str) -> bool:
    """判断链接文本是否为「机构名，日期」形式的引用标记。"""
    t = text.strip()
    if "，" not in t and "," not in t:
        return False
    m = re.match(r"^[^，,；;（）()]{2,24}[，,]\s*(\d{4}[^（）()]{0,12})?$", t)
    return bool(m and m.group(1))


def _numericize_plain_text(text: str, refs: list[dict[str, str]]) -> str:
    """把纯文本里的「（机构名，日期）」换成已有参考文献的编号。"""
    if not text:
        return text
    index: dict[str, int] = {}
    for i, ref in enumerate(refs, start=1):
        index.setdefault(ref.get("label", ""), i)

    def repl(m: re.Match[str]) -> str:
        inner = m.group(1)
        parts = [p.strip() for p in re.split(r"[；;]", inner) if p.strip()]
        out: list[str] = []
        for part in parts:
            n = index.get(part)
            if n and _is_cite_label(part):
                out.append(f"[{n}]")
            else:
                out.append(part)
        if not out or len("".join(out)) == 0:
            return m.group(0)
        if "[" not in "".join(out):
            return m.group(0)
        return "".join(out)

    return re.sub(r"（([^（）]{2,80})）", repl, text)


def _normalize_plain_citations(text: str) -> str:
    """统一纯文本引用角标格式：［1］→[1]、[1,2]/[1、2]/[1-3] → [1][2] / [1][2][3]。

    前端按 [n] 逐个链接化（report.ts linkifySummary / assistant.ts linkifyRefs），
    这里先归一，保证同一报告里角标样式一致且都能点击。
    """
    if not text:
        return text
    text = text.replace("［", "[").replace("］", "]")

    def repl(m: re.Match[str]) -> str:
        nums = [int(n) for n in re.findall(r"\d+", m.group(1))]
        return "".join(f"[{n}]" for n in nums)

    return re.sub(r"\[\s*(\d+(?:\s*[,，、\-–—]\s*\d+)*)\s*\]", repl, text)


def _extract_headings(html: str) -> list[str]:
    """抽取渲染后 HTML 里的标题文本（h1~h4）。"""
    heads: list[str] = []
    for m in re.finditer(r"<h([1-4])[^>]*>(.*?)</h\1>", html, re.S | re.I):
        text = re.sub(r"<[^>]+>", "", m.group(2))
        text = (
            text.replace("&amp;", "&")
            .replace("&quot;", '"')
            .replace("&#39;", "'")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
            .strip()
        )
        if text:
            heads.append(text)
    return heads


def _stripped_titles(
    has_summary: bool, has_takeaways: bool, has_references: bool
) -> list[str]:
    """正文被剥离、前端独立渲染的区块标题（计入结构覆盖度）。"""
    titles: list[str] = []
    if has_summary:
        titles.append("执行摘要")
    if has_takeaways:
        titles.append("核心结论")
    if has_references:
        titles.append("参考文献")
    return titles


def _check_structure(
    html: str,
    depth: str = "deep",
    has_summary: bool = False,
    has_takeaways: bool = False,
    has_references: bool = False,
    extra: Optional[list[str]] = None,
) -> dict[str, Any]:
    """报告体检：必需要素（摘要/核心结论/参考文献）+ 推荐主题覆盖度。

    规范模块来自 backend/report_spec.py；不可用时返回放行结果。
    """
    try:
        from backend.report_spec import check_report
    except Exception:  # pragma: no cover - 规范模块缺失时不阻断报告生成
        return {
            "ok": True,
            "invariants": [],
            "missing": [],
            "suggested": [],
            "coverage": 0.0,
            "matched": {},
            "depth": depth,
        }

    result = check_report(
        headings=_extract_headings(html),
        has_summary=has_summary,
        has_takeaways=has_takeaways,
        has_references=has_references,
        depth=depth,
        extra=extra or (),
    )
    result["depth"] = depth
    return result


def _build_date_map(sources: Optional[list[dict[str, Any]]]) -> dict[str, str]:
    """建立「URL → 发布时间」映射，用于回查引用条目的日期。

    sources 里的 published_at 由检索器（Tavily published_date）或抓取页
    解析（JSON-LD / meta / <time>）得到，统一规整为 YYYY-MM-DD。
    """
    date_map: dict[str, str] = {}
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        date = (s.get("published_at") or "").strip()
        if not date:
            continue
        for key in ("url", "raw_url"):
            url = (s.get(key) or "").strip()
            if url:
                date_map.setdefault(url, date)
    return date_map


def _attach_ref_dates(
    refs: list[dict[str, str]], date_map: dict[str, str]
) -> list[dict[str, str]]:
    """给每条引用按 URL 回查补上 date 字段（查不到就留空，不编造）。"""
    out: list[dict[str, str]] = []
    for r in refs:
        url = (r.get("url") or "").strip()
        r = dict(r)
        r["date"] = date_map.get(url, "") if url else ""
        out.append(r)
    return out


def _build_reference_section(
    refs: list[dict[str, str]], extra_items: Optional[list[dict[str, Any]]] = None
) -> str:
    """生成报告末尾的参考资料列表 HTML（编号与正文角标一致）。

    extra_items：正文「参考资料」章节里的条目，会被合并进同一张清单
    （条目文字取正文里的详细版本，链接取后端解析出的原文地址）。
    """
    entries = _merge_reference_items(refs, extra_items or [])
    if not entries:
        return ""
    items = []
    for e in entries:
        attr = f' id="{e["id"]}"' if e.get("id") else ""
        date_html = (
            f' <span class="ref-date">{html_escape(e["date"])}</span>'
            if e.get("date")
            else ""
        )
        items.append(f"<li{attr}>{e['html']}{date_html}</li>")
    return (
        '<div class="ref-list"><div class="ref-title">参考资料 SOURCES</div>'
        f"<ol>{''.join(items)}</ol></div>"
    )


def _ref_link_html(url: str) -> str:
    """参考文献条目的「原文」链接。"""
    if not url:
        return ""
    return (
        f' <a class="ref-link" href="{html_escape(url)}" target="_blank" '
        'rel="noopener noreferrer">原文</a>'
    )


def _merge_reference_items(
    refs: list[dict[str, str]], items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """把正文「参考资料」条目与后端 refs 合并成一份清单。

    以带锚点的后端 refs 为主干（正文角标 [n] 要能跳到对应条目），
    匹配上的条目用正文里的详细标题；正文里多出来的条目追加在末尾。
    """
    used: set[int] = set()
    matched: dict[int, int] = {}

    # 1) URL 精确匹配
    for i, ref in enumerate(refs):
        url = ref.get("url") or ""
        if not url:
            continue
        for j, item in enumerate(items):
            if j not in used and url in item["urls"]:
                matched[i] = j
                used.add(j)
                break

    # 2) 机构名匹配（正文条目里出现同一机构名即认为是同一来源）
    for i, ref in enumerate(refs):
        if i in matched:
            continue
        org = re.split(r"[,，;；]", ref.get("label") or "")[0].strip()
        if len(org) < 2:
            continue
        norm_org = re.sub(r"\s+", "", org)
        for j, item in enumerate(items):
            if j in used:
                continue
            if norm_org in re.sub(r"\s+", "", item["text"]):
                matched[i] = j
                used.add(j)
                break

    entries: list[dict[str, Any]] = []
    for i, ref in enumerate(refs):
        url = ref.get("url") or ""
        if i in matched:
            item = items[matched[i]]
            # 条目自带链接时不再重复挂「原文」
            html = _render_ref_item(item["text"]) + ("" if item["urls"] else _ref_link_html(url))
        else:
            html = html_escape(ref.get("label") or "") + _ref_link_html(url)
        entries.append({"id": f"ref-{i + 1}", "html": html, "date": ref.get("date", "")})

    # 正文里未被后端 refs 覆盖的条目：追加在末尾
    for j, item in enumerate(items):
        if j in used:
            continue
        entries.append({"id": "", "html": _render_ref_item(item["text"])})
    return entries


def _render_ref_item(text: str) -> str:
    """把参考资料条目渲染成 HTML（markdown 链接 / 裸 URL 可点击）。"""
    links: list[str] = []

    def _md_link(m: re.Match[str]) -> str:
        links.append(
            f'<a href="{html_escape(m.group(2))}" target="_blank" rel="noopener noreferrer">'
            f"{html_escape(m.group(1))}</a>"
        )
        return f"\x00L{len(links) - 1}\x00"

    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _md_link, text)
    text = html_escape(text)
    text = re.sub(
        r"(https?://[^\s<>\"'，。；）)]+)",
        r'<a href="\1" target="_blank" rel="noopener noreferrer">\1</a>',
        text,
    )
    text = re.sub(r"\x00L(\d+)\x00", lambda m: links[int(m.group(1))], text)
    return text.strip()


# 正文「参考资料」章节：标题行（Markdown 标题或加粗段落）与条目
# 兼容「## 12. 信息来源」「## 参考文献（References）」「### 信息来源 (Sources)」
# 这类带序号 / 括号注释的标题。遗漏任何一种都会让该章陪在正文里，
# 与末尾统一渲染的参考资料清单重复（甚至在校验时被算成两份引用）。
_REF_TITLE_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*\*|__)?\s*(?:\d{1,2}\s*[.)、．]\s*)?"
    r"(?:参考(?:资料|文献)来?源?|資料來源|信息来源|资料来源"
     r"|參考文獻|references?|sources?)"
    r"(?:\s*[:：]?\s*[（(【\[][^）)】\]]{0,20}[）)】\]])?"  # （References）(Sources)
    r"(?:\s+[A-Za-z][A-Za-z &/-]{0,20})?"               # 参考资料 Sources
    r"(?:\s*[:：])?\s*(?:\*\*|__)?\s*$",
    re.IGNORECASE,
)
_REF_ITEM_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)、]\s*)(.+?)\s*$")


def _extract_reference_items(markdown_text: str) -> tuple[str, list[dict[str, Any]]]:
    """剥离正文里的「参考资料」章节，取出其中的条目。

    返回 (剥离后的正文, [{"text": 纯文本, "urls": [url, ...]}])。
    标题既支持 Markdown 标题（## 参考资料），也支持加粗段落（**参考资料**）。

    模型有时会同时写出「信息来源」和「参考文献」两章。全部剥离（条目合并），
    否则剩下那一章会陪在正文里，和末尾统一渲染的清单重复。
    """
    lines = markdown_text.split("\n")
    kept: list[str] = []
    items: list[dict[str, Any]] = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if _REF_TITLE_RE.match(stripped):
            skipping = True  # 进入参考资料章节，标题行本身丢弃
            continue
        if skipping:
            if re.match(r"^#{1,6}\s", stripped) or _REF_TITLE_RE.match(stripped):
                skipping = False  # 下一个标题：章节结束，该行按普通正文处理
            else:
                m = _REF_ITEM_RE.match(stripped)
                if m:
                    text = _clean_inline_md(m.group(1))
                    if text:
                        urls = re.findall(r"https?://[^\s<>\"'，。；）)]+", text)
                        items.append({"text": text, "urls": urls})
                continue
        kept.append(line)
    return "\n".join(kept), items


def html_escape(text: str) -> str:
    """最小 HTML 转义（用于属性值/文本）。"""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# 章节标题匹配（用于剥离与前端独立展示区重复的章节）
_SUMMARY_HEADS = (r"摘要", r"内容摘要", r"abstract", r"executive summary")
# 只剥「核心结论」类章节（前端 KEY TAKEAWAYS 独立展示）。
# 不要用单字「结论」做匹配：「结论与建议」会被整章误删，最终报告比审核大纲少一章。
_CONCLUSION_HEADS = (
    r"核心结论",
    r"关键结论",
    r"核心要点",
    r"主要结论",
    r"核心判断",
    r"key\s*takeaways?",
)

# markdown 标题行自带的序号：「## 3. xxx」「## 一、xxx」。
# 3.1 这类小数编号不算（\.(?!\d) 防止把「3.1」剥成「1」）。
_HEADING_NUM_RE = re.compile(
    r"^(#{1,6})[ \t]*(?:\d{1,2}(?:\.(?!\d)|[、)．])|[一二三四五六七八九十]{1,3}[、.])[ \t]*",
    re.M,
)


def _strip_heading_numbers(markdown_text: str) -> str:
    """剥掉 markdown 标题自带的中英文序号（编号由排版层统一生成）。"""
    return _HEADING_NUM_RE.sub(r"\1 ", markdown_text)
_REFERENCE_HEADS = (
    r"参考文献",
    r"參考文獻",
    r"参考资料",
    r"资料来源",
    r"信息来源",
    r"references",
)


def _strip_sections(markdown_text: str, patterns: tuple[str, ...]) -> str:
    """剥离标题匹配 patterns 的章节（含标题行及其下内容，直到下一个标题）。

    用于避免与前端独立展示区（摘要卡片 / KEY TAKEAWAYS / REF 引用区）内容重复。
    """
    out: list[str] = []
    skipping = False
    for line in markdown_text.split("\n"):
        stripped = line.strip()
        if re.match(r"^#{1,6}\s", stripped):
            title = re.sub(r"^#{1,6}\s*", "", stripped)
            if any(re.search(p, title, re.IGNORECASE) for p in patterns):
                skipping = True
                continue
            if skipping:
                # 遇到下一个标题则恢复收集
                skipping = False
        if skipping:
            continue
        out.append(line)
    return "\n".join(out)


def _parse_sections(markdown: str) -> list[dict[str, Any]]:
    """解析 markdown，按 ## / ### 标题切分 sections。"""
    sections: list[dict[str, Any]] = []
    current_heading = ""
    current_lines: list[str] = []

    for line in markdown.split("\n"):
        if line.startswith("## ") or line.startswith("### "):
            if current_heading or current_lines:
                sections.append(_build_section(current_heading, current_lines))
            current_heading = line.lstrip("# ").strip()
            current_lines = []
        else:
            current_lines.append(line)

    if current_heading or current_lines:
        sections.append(_build_section(current_heading, current_lines))

    # 如果没有 ## 标题，把整个 markdown 作为一个 section
    if not sections:
        sections.append(_build_section("概述", markdown.split("\n")))

    return sections


def _build_section(heading: str, lines: list[str]) -> dict[str, Any]:
    """构建单个 section：解析段落和列表项。"""
    text = "\n".join(lines).strip()
    # 按空行分段
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    # 提取列表项
    bullets = [
        l.lstrip("-* ").strip()
        for l in lines
        if l.strip().startswith("- ") or l.strip().startswith("* ")
    ]

    # 尝试识别 swot / risks 结构（researcher 有时产出）
    swot = _try_extract_swot(heading, lines)
    risks = _try_extract_risks(heading, lines)

    kind = "prose"
    if swot:
        kind = "swot"
    elif risks:
        kind = "risk"

    section: dict[str, Any] = {
        "heading": heading or "概述",
        "kind": kind,
        "paragraphs": paragraphs,
        "bullets": bullets,
    }
    if swot:
        section["swot"] = swot
    if risks:
        section["risks"] = risks
    return section


def _try_extract_swot(heading: str, lines: list[str]) -> Optional[dict[str, list[str]]]:
    """如果标题含 SWOT，尝试从列表项分类提取。"""
    if not re.search(r"swot", heading, re.IGNORECASE):
        return None
    swot: dict[str, list[str]] = {"strengths": [], "weaknesses": [], "opportunities": [], "threats": []}
    current_key = None
    for l in lines:
        text = l.strip()
        if re.search(r"优势|strength", text, re.IGNORECASE):
            current_key = "strengths"
        elif re.search(r"劣势|weakness", text, re.IGNORECASE):
            current_key = "weaknesses"
        elif re.search(r"机会|opportun", text, re.IGNORECASE):
            current_key = "opportunities"
        elif re.search(r"威胁|threat", text, re.IGNORECASE):
            current_key = "threats"
        elif (text.startswith("- ") or text.startswith("* ")) and current_key:
            swot[current_key].append(text.lstrip("-* ").strip())
    # 至少有一项才返回
    if any(swot.values()):
        return swot
    return None


def _try_extract_risks(heading: str, lines: list[str]) -> Optional[list[dict[str, Any]]]:
    """如果标题含风险/risk，尝试提取风险项。"""
    if not re.search(r"风险|risk", heading, re.IGNORECASE):
        return None
    risks: list[dict[str, Any]] = []
    for l in lines:
        text = l.strip()
        if text.startswith("- ") or text.startswith("* "):
            risks.append({"name": text.lstrip("-* ").strip(), "likelihood": 3, "impact": 3})
    return risks if risks else None


def _build_citations(sources: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """把 researcher sources 转换为前端 RealCitation。"""
    result = []
    for s in sources or []:
        result.append(
            {
                "title": s.get("title", s.get("raw_url", "")),
                "source": s.get("url", s.get("raw_url", "")),
                "date": s.get("published_at", "") or "",
                "strength": "inferred",
                "grade": str(s.get("grade") or ""),
            }
        )
    return result


def _grade_of(url: str, sources: Optional[list[dict[str, Any]]]) -> str:
    """按 URL 回查来源等级（1/2/3 级，兼容历史 P1-P5），供前端展示权威/辅助来源占比。"""
    if not url or not sources:
        return ""
    for s in sources:
        if (s.get("url") or s.get("raw_url") or "") == url:
            return str(s.get("grade") or "")
    return ""


def _extract_takeaways(markdown: str) -> list[dict[str, Any]]:
    """提取核心结论（要点/结论类标题下的列表项或结论段落）。"""
    takeaways: list[dict[str, Any]] = []
    lines = markdown.split("\n")
    in_section = False

    def _push(text: str) -> None:
        cleaned = _strip_takeaway_prefix(_clean_inline_md(text))
        if not cleaned or _is_lead_in(cleaned):
            return
        head = re.split(r"[。；;]", cleaned)[0].strip()
        if len(head) >= 10 and not _is_lead_in(head):
            takeaways.append({"text": head + "。", "strength": "inferred", "refs": []})

    for line in lines:
        stripped = line.strip()
        if re.match(r"^#{1,6}\s", stripped):
            in_section = bool(
                re.search(r"要点|结论|核心判断|总结|takeaway|key\s", stripped, re.IGNORECASE)
            )
            # 「结论与建议」「总结与展望」是正文论证章，不是要点摘要章，
            # 否则建议条目会被当成核心结论，与正文章节内容重复。
            if re.search(r"建议|展望|风险", stripped):
                in_section = False
            continue
        if not in_section:
            continue
        if stripped.startswith("- ") or stripped.startswith("* "):
            _push(stripped[2:].strip())
        elif len(stripped) > 12:
            # 结论段落：模型可能把多条要点写成「第一，…第二，…」的整段文字，
            # 先按「第X，」分段，逐条清洗后再取首句，避免整段被塞成一条结论。
            for seg in _TAKEAWAY_SEGMENT_RE.split(stripped):
                if seg.strip():
                    _push(seg.strip())
        if len(takeaways) >= 4:
            break

    # 报告没有明确的「结论」章节时，从摘要拆句兜底，避免前端整块跳过核心结论
    if not takeaways:
        summary = _extract_summary(markdown)
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", summary)
        text = _clean_inline_md(text)
        for sentence in re.split(r"(?<=[。！？])", text):
            item = sentence.strip()
            if 12 <= len(item) <= 140 and not _is_lead_in(item):
                takeaways.append({"text": item, "strength": "inferred", "refs": []})
            if len(takeaways) >= 4:
                break
    return takeaways[:4]


_CHART_TYPES = {"trend", "compare", "share", "timeline", "radar", "funnel", "bubble"}

# 各图表类型的主数据字段：前端按 type 读取该字段，缺失会导致渲染崩溃
_CHART_PRIMARY_FIELD = {
    "trend": "points",
    "bubble": "points",
    "compare": "items",
    "share": "items",
    "timeline": "items",
    "funnel": "steps",
    "radar": "axes",
}
# LLM 常统一输出 points（元素为 {label, value}）；这些类型的主字段结构与之兼容，可直接复用
_POINTS_COMPAT_TYPES = {"compare", "share", "funnel"}

# LLM 直出的图表 JSON 围栏：chart-spec / charts 直接剥离；json 围栏仅在
# 内容确为 {"charts": [...]} 图表结构时剥离
# 注意：模型常在语言标记后直接跟 JSON（```chart-spec {"charts":[...]），
# 语言标记与 JSON 之间可能是同行空格也可能换行，因此用 [ \t\r\n]* 而非强制 \n
_JSON_FENCE_RE = re.compile(r"```json[ \t\r\n]*(.*?)[ \t\r\n]*```\s*", re.S | re.I)
# chart 围栏主体：从语言标记后到下一个 ``` 为止（避免非贪婪花括号匹配截断嵌套 JSON）
_CHART_FENCE_BODY_RE = re.compile(r"```(?:chart-spec|charts)[ \t\r\n]*((?:(?!```).)*)```\s*", re.S | re.I)


def _strip_chart_blocks(markdown: str) -> str:
    """把正文中的图表 JSON 围栏剥离，避免以代码块形式显示原始 JSON。"""

    def json_repl(m: re.Match[str]) -> str:
        try:
            data = json.loads(m.group(1))
        except (json.JSONDecodeError, TypeError):
            return m.group(0)
        if isinstance(data, dict) and isinstance(data.get("charts"), list):
            return ""
        return m.group(0)

    out = _CHART_FENCE_BODY_RE.sub("", markdown)
    out = _JSON_FENCE_RE.sub(json_repl, out)
    return out


def _refs_from_sources(sources: list[dict[str, Any]]) -> list[dict[str, str]]:
    """无正文参考文献时，用检索 sources 兜底生成参考资料条目。"""
    refs: list[dict[str, str]] = []
    for s in sources[:12]:
        url = (s.get("url") or s.get("raw_url") or "").strip()
        label = (s.get("title") or url).strip()
        if len(label) > 80:
            label = label[:80] + "…"
        if not label:
            continue
        refs.append({"label": label, "url": url})
    return refs


def _extract_charts(markdown: str) -> list[dict[str, Any]]:
    """优先读取显式 chart-spec 代码块；没有则把报告里的数值表格转成图表（可多张）。"""
    spec = _extract_chart_spec(markdown)
    if spec:
        return spec
    return _tables_to_charts(markdown)


def _extract_chart_spec(markdown: str) -> list[dict[str, Any]]:
    # 兼容「语言标记后同行跟 JSON」的写法；收集全部 chart-spec 围栏（模型可能分多段输出）
    fences = [raw for raw in _CHART_FENCE_BODY_RE.findall(markdown) if raw.strip()]
    if not fences:
        return []
    charts: list[Any] = []
    for raw in fences:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        part = data.get("charts") if isinstance(data, dict) else data
        if isinstance(part, list):
            charts.extend(part)
    if not charts:
        return []

    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()  # 去重：模型可能把同一批图重复输出到多个围栏
    for chart in charts:
        if not isinstance(chart, dict) or chart.get("type") not in _CHART_TYPES:
            continue
        ctype = chart.get("type")
        # name -> label 兼容（LLM 可能用 name 代替 label）
        for key in ("items", "points", "steps"):
            for item in chart.get(key) or []:
                if isinstance(item, dict) and "label" not in item and "name" in item:
                    item["label"] = item.pop("name")
        # LLM 常统一输出 points：对元素结构兼容的类型，缺主字段时用 points 补齐，
        # 否则前端按 type 读取 items/steps 会拿到 undefined 而渲染崩溃
        primary = _CHART_PRIMARY_FIELD.get(ctype)
        if primary and ctype in _POINTS_COMPAT_TYPES and not chart.get(primary):
            pts = chart.get("points")
            if isinstance(pts, list) and pts:
                chart[primary] = pts
        # radar 归一化：前端需要 axes 为字符串数组 + series[{label,values}]。
        # LLM 有时把 axes 写成 [{label,value}]，或只给 axes 不给 series，需在此修复，否则前端渲染为空
        if ctype == "radar":
            _normalize_radar(chart)
        # 主数据字段缺失或为空 → 丢弃坏图表，绝不透传给前端
        if primary:
            val = chart.get(primary)
            if not isinstance(val, list) or not val:
                continue
        data_for_sig = chart.get(primary) if primary else chart.get("points")
        sig = (
            ctype,
            str(chart.get("title") or "").strip(),
            json.dumps(data_for_sig, sort_keys=True, ensure_ascii=False, default=str),
        )
        if sig in seen:
            continue
        seen.add(sig)
        result.append(chart)
    return result


def _normalize_radar(chart: dict[str, Any]) -> None:
    axes = chart.get("axes")
    if not isinstance(axes, list):
        return
    # axes 元素为对象 {label/name, value} 时，拆成字符串轴标签 + 一条默认系列
    obj_axes = [a for a in axes if isinstance(a, dict)]
    if obj_axes and len(obj_axes) == len(axes):
        labels = [(a.get("label") or a.get("name") or "").strip() for a in obj_axes]
        values = [a.get("value") for a in obj_axes]
        chart["axes"] = labels
        if not chart.get("series") and all(isinstance(v, (int, float)) for v in values):
            chart["series"] = [{"label": chart.get("title", "评分"), "values": values}]
        return
    # axes 已是字符串：仅在缺 series 时，从 points 兜底造一条系列
    if not chart.get("series"):
        pts = chart.get("points")
        if isinstance(pts, list) and pts and all(
            isinstance(p, dict) and isinstance(p.get("value"), (int, float)) for p in pts
        ):
            chart["series"] = [{"label": chart.get("title", "评分"), "values": [p["value"] for p in pts]}]
            if [p.get("label") for p in pts] == chart["axes"]:
                chart.pop("points", None)


_NUMERIC_CELL_RE = re.compile(
    r"^[\s约~～<>≥≤+\-]*([\d,]+(?:\.\d+)?)\s*"
    r"(?:%|％|亿元|亿美元|万元|万亿|亿|倍|个|家|起|项|篇|人|名|座|款|分|年|/5)?"
    r"[\s）)]*$"
)

# 评分/等级类列（风险可能性、影响打分等）虽是数字，但画成对比条形图没有信息量，跳过
_SCORE_HEADER_RE = re.compile(r"可能性|影响|评分|得分|等级|强度|权重")


def _numeric_cell_value(cell: str) -> Optional[float]:
    """仅当单元格「基本就是一个数值（可带单位）」时返回值，否则返回 None。

    用于筛掉「推进差异化管线…」这类含数字但实际是文字说明的单元格，
    避免把文本列误当成数值列而生成语义错乱的图表。
    """
    if not isinstance(cell, str):
        return None
    match = _NUMERIC_CELL_RE.match(cell.strip())
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def _tables_to_charts(markdown: str, limit: int = 3) -> list[dict[str, Any]]:
    """把报告中所有「数值列清晰」的 markdown 表格各转成一张对比图（最多 limit 张）。

    只取真正是数字的列（`_numeric_cell_value`），文本列不再误判；每张表取数值
    最完整的一列出图，标题按列名去重，避免同一张表反复出图。
    """
    lines = markdown.split("\n")
    total = len(lines)
    charts: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    heading = ""
    i = 0
    while i < total and len(charts) < limit:
        line = lines[i]
        head = re.match(r"^#{1,4}\s+(.*)$", line.strip())
        if head:
            heading = head.group(1).strip()
            i += 1
            continue
        if not line.strip().startswith("|") or i + 1 >= total:
            i += 1
            continue
        header = _split_md_row(line)
        sep = lines[i + 1].strip()
        if len(header) < 2 or "-" not in sep or not re.match(r"^\|?[\s:\-|]+\|?$", sep):
            i += 1
            continue

        rows: list[list[str]] = []
        j = i + 2
        while j < total and lines[j].strip().startswith("|"):
            cells = _split_md_row(lines[j])
            if len(cells) == len(header):
                rows.append(cells)
            if len(rows) >= 12:
                break
            j += 1
        i = j if j > i else i + 1

        if len(rows) < 2:
            continue

        best_col: Optional[int] = None
        best_values: list[tuple[str, float, str]] = []
        for col in range(1, len(header)):
            if _SCORE_HEADER_RE.search(header[col]):
                continue
            values: list[tuple[str, float, str]] = []
            for row in rows:
                number = _numeric_cell_value(row[col])
                if number is not None:
                    values.append((row[0], number, row[col]))
            if len(values) >= 2 and len(values) > len(best_values):
                best_col, best_values = col, values
        if best_col is None:
            continue

        title = f"{header[best_col]}对比"
        if title in seen_titles:
            continue
        seen_titles.add(title)
        unit = _guess_unit(best_values[0][2]) or _header_unit(header[best_col])
        charts.append({
            "type": "compare",
            "title": title,
            "subtitle": "由报告中的数值表格自动生成",
            "section": heading,
            "unit": unit,
            "items": [{"label": label, "value": value} for label, value, _ in best_values],
            "note": f"数据来源：报告表格「{header[0]} / {header[best_col]}」。",
        })
    return charts


# 兜底图表：从正文中抽取「数值 + 单位」的真实数据，保证报告至少含一张图表
_FALLBACK_UNIT_RE = re.compile(r"([\d,]+(?:\.\d+)?)\s*(%|％|倍|亿元|亿美元|万元|万亿|亿|万|个|家|起|项|篇|人|名|座|款)")


def _fallback_chart(markdown: str, limit: int = 3) -> list[dict[str, Any]]:
    """无 chart-spec / 数值表格时，从正文真实数值中兜底生成对比图（按单位分桶，最多 limit 张）。

    只使用报告原文中出现的真实数字，不臆造；不同单位各出一张，避免整篇只有一张图。
    """
    text_lines: list[str] = []
    in_code = False
    for line in markdown.split("\n"):
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if in_code or s.startswith("#") or s.startswith("|"):
            continue
        text_lines.append(line)
    text = "\n".join(text_lines)

    buckets: dict[str, list[tuple[str, float]]] = {}
    for m in _FALLBACK_UNIT_RE.finditer(text):
        raw_val, unit = m.group(1), m.group(2)
        try:
            value = float(raw_val.replace(",", ""))
        except ValueError:
            continue
        # 取数值前 22 字符内的末尾名词短语作为标签
        start = max(0, m.start() - 22)
        ctx = re.sub(r"\s+", "", text[start:m.start()])
        lm = re.search(r"([\u4e00-\u9fffA-Za-z0-9（）()]{2,16})$", ctx)
        label = (lm.group(1) if lm else raw_val).strip("（）()，。；：:、 ")
        if len(label) < 2:
            label = f"指标{raw_val}"
        buckets.setdefault(unit, []).append((label, value))

    charts: list[dict[str, Any]] = []
    for unit, points in sorted(buckets.items(), key=lambda kv: -len(kv[1])):
        seen: dict[str, float] = {}
        for label, value in points:
            seen.setdefault(label, value)
        items = [{"label": k, "value": v} for k, v in seen.items()]
        if len(items) < 2:
            continue
        charts.append({
            "type": "compare",
            "title": f"关键指标对比（{unit}）",
            "subtitle": "由正文真实数值自动生成",
            "section": "正文数据",
            "unit": unit,
            "items": items[:6],
            "note": "数据来源：报告正文（数值取自原文）。",
        })
        if len(charts) >= limit:
            break
    return charts


def _split_md_row(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _guess_unit(cell: str) -> str:
    cleaned = re.sub(r"[\d.,]+", "", cell)
    cleaned = re.sub(r"[—\-~至到]+", "", cleaned).strip()
    return cleaned[:12]


def _header_unit(header: str) -> str:
    """从表头括号里取单位，如「规模（亿元）」→「亿元」。"""
    match = re.search(r"[（(]([^）)]{1,12})[）)]", header or "")
    return match.group(1).strip() if match else ""


# 引导语特征（如「综合以上分析，本报告作出以下判断：」），不作为核心结论
_LEAD_IN_RE = re.compile(r"综上|综合|以下判断|如下|总而言之|换言之|总体来看|如上所述|具体而言")

# 核心结论里模型会误加的章节式前缀标签（如「本章核心判断：」），以及「第一，」这类行文序号，
# 抽取时都要剥掉，保证前端 KEY TAKEAWAYS 是干净的独立结论句。
_TAKEAWAY_LABEL_RE = re.compile(
    r"^\s*(?:本章核心判断|核心判断|本章要点|核心要点|本章结论|核心结论|本章小结|要点|结论)\s*[:：]\s*"
)
_TAKEAWAY_ORDINAL_RE = re.compile(r"^\s*第[一二三四五六七八九十]+[、,，.．]?\s*")
# 段内残留的行文序号（「…主线。第一，结构分化：…」），主语序号后若紧跟「，」一律剥除
_TAKEAWAY_INNER_ORDINAL_RE = re.compile(r"(?:^|(?<=[。；;，,、]))\s*第[一二三四五六七八九十]+[、,，.．]\s*")
# 仅在句末标点后、紧接「第二，」这类序号处切分，避免把「排名第一，…」误切开
_TAKEAWAY_SEGMENT_RE = re.compile(r"(?<=[。；;])\s*(?=第[一二三四五六七八九十]+[、,，.．])")


def _strip_takeaway_prefix(text: str) -> str:
    """剥掉结论条目开头的「本章核心判断：」「第一，」等标签/序号。

    模型偶尔会把序号写在段内（「…三条主线。第一，结构分化：…」），
    清洗后再扫一遍「第一，/第二、」这类行文序号，保证结论句干净。
    """
    text = _TAKEAWAY_LABEL_RE.sub("", text or "").strip()
    text = _TAKEAWAY_ORDINAL_RE.sub("", text).strip()
    text = _TAKEAWAY_INNER_ORDINAL_RE.sub("", text).strip()
    return text


def _is_lead_in(text: str) -> bool:
    """判断是否为引导语（短且无实质结论），不计入核心结论。"""
    if len(text) > 45:
        return False
    return bool(_LEAD_IN_RE.search(text)) or text.endswith(("：", ":"))


def _clean_inline_md(text: str) -> str:
    """去掉行内 markdown 标记（**加粗**、*斜体*、`代码`），避免要点里出现残留标记。"""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"\*([^*]+?)\*", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    return text.strip()


def _extract_summary(markdown: str) -> str:
    """提取报告摘要：第一段非标题、非列表的文本。"""
    for line in markdown.split("\n"):
        line = line.strip()
        if line and not line.startswith("#") and not line.startswith("-") and not line.startswith("*"):
            return line
    return ""


def _extract_title(markdown: str) -> str:
    """提取报告标题：第一个 # 标题。"""
    for line in markdown.split("\n"):
        if line.startswith("# "):
            return line[2:].strip()
    return ""