"""调研报告格式规范（单一真源）。

生成端（prompt 注入）与校验端（report_mapper）共用这一份定义，避免规范与代码脱节：

- 章节骨架：simple 收敛版 / deep 全量
- 每章的呈现形式与建议图表类型
- 行内编号引用（[n]）与末尾参考文献规范

设计文档里的「报告结构」表（agent-core.md / docs/research-workflow）以本文件为准。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

__all__ = [
    "ChapterSpec",
    "CHAPTERS",
    "INVARIANTS",
    "CITATION_RULES",
    "CHART_RULES",
    "chapters_for_depth",
    "spec_prompt_block",
    "outline_prompt_block",
    "match_chapters",
    "check_report",
]


@dataclass(frozen=True)
class ChapterSpec:
    """单个章节的规范定义。

    两档差异通过三字段承载：
    - scope：控制章节有无（common 两档都有 / deep 仅深报）。
    - title_brief / form_brief：简报下的标题与呈现形式（空则回退 title / form），
      让共有章在简报里给「速览版」、深报里给「论证版」。
    - required / required_deep：分别控制简报 / 深报下缺失是否进入结构校验的
      建议清单（check_report 的 ok 仍只看 invariants 三元组，骨架章不判失败）。
    """

    key: str
    title: str
    scope: str  # common（两档都有） | deep（深度模式专属）
    form: str  # 深报呈现形式（简报回退到此）
    title_brief: str = ""  # 简报标题，空则回退 title
    form_brief: str = ""  # 简报呈现形式，空则回退 form
    charts: tuple[str, ...] = ()  # 建议图表类型：trend/compare/share/swot/risk/timeline
    keywords: tuple[str, ...] = ()  # 标题关键词（结构校验用）
    required: bool = True  # 简报下缺失是否进入建议清单
    required_deep: bool = True  # 深报下缺失是否进入建议清单（默认同 required）
    simple: bool = True  # 简报是否保留该章（False=仅深报出现，用于压缩简版章节数）


CHAPTERS: tuple[ChapterSpec, ...] = (
    ChapterSpec(
        key="summary",
        title="执行摘要",
        scope="common",
        form="核心指标 + 一段摘要（全文浓缩，供决策者快速阅读）",
        form_brief="主题一句定性 + 市场规模 + 3年CAGR + 一句核心判断",
        keywords=("执行摘要", "摘要"),
    ),
    ChapterSpec(
        key="method",
        title="研究方法与证据分级",
        scope="deep",
        form="信源分级（1/2/3 级）+ 证据强度标注（实锤/推断/共识/分歧）",
        keywords=("研究方法", "证据分级", "信源"),
        required=False,
        required_deep=True,  # 深报下缺失即进建议清单（可溯源承诺的前置）
    ),
    ChapterSpec(
        key="takeaways",
        title="核心结论",
        scope="common",
        form="3-4 条结论，每条标注证据强度与引用编号",
        form_brief="3 条结论，每条标注证据强度与引用编号",
        keywords=("核心结论", "关键结论", "核心要点", "要点"),
    ),
    ChapterSpec(
        key="definition",
        title="行业定义与宏观环境",
        scope="deep",  # 简报并入执行摘要，不独立成章
        form="文字段落（定义 / 发展阶段 / PEST 四维）",
        keywords=("行业定义", "宏观环境", "产业定义"),
        required=False,
        required_deep=True,
    ),
    ChapterSpec(
        key="market",
        title="市场规模与增长",
        scope="common",
        form="历年规模 + 预测 + CAGR + 供需 + 折线图",
        form_brief="速览：当年规模 + 3年CAGR + 折线图 + 2-3 行说明（不展开供需/预测分项）",
        charts=("trend",),
        keywords=("市场规模", "规模", "景气度"),
    ),
    ChapterSpec(
        key="chain",
        title="产业链图谱",
        scope="deep",
        form="要点清单（上中下游 + 价值分布 + 壁垒）",
        keywords=("产业链",),
        required=False,
        required_deep=False,  # 深报推荐：素材充分才出，缺失只提示未覆盖
    ),
    ChapterSpec(
        key="competition",
        title="竞争格局",
        scope="common",
        form="头部份额 + 集中度 + 波特五力 + 条形图",
        form_brief="速览：头部 3-5 家份额 + 条形图 + 一句格局判断 + 2-3 行说明",
        charts=("compare",),
        keywords=("竞争格局", "市场份额", "集中度"),
    ),
    ChapterSpec(
        key="trend",
        title="趋势研判",
        scope="deep",
        form="要点清单（演进方向 + 结构性变化）",
        keywords=("趋势", "演进", "研判"),
        required=False,
        required_deep=False,
    ),
    ChapterSpec(
        key="risk",
        title="风险提示",
        scope="common",
        form="要点清单 / 风险矩阵（关键风险 + 制约因素）",
        title_brief="风险与机会",
        form_brief="双栏要点：关键风险 2-3 条 + 潜在机会 2-3 条",
        charts=("risk",),
        keywords=("风险", "挑战", "机会"),
        simple=True,  # 简报保留风险章（独立成「风险与机会」），简版共 7 章
    ),
    ChapterSpec(
        key="swot",
        title="SWOT 分析",
        scope="deep",
        form="四象限矩阵",
        charts=("swot",),
        keywords=("swot", "优劣势"),
        required=False,
        required_deep=False,
    ),
    ChapterSpec(
        key="conclusion",
        title="结论与建议",
        scope="common",
        form="文字段落（结论 + 投资评级 + 可执行建议）",
        form_brief="一句结论 + 2 条可执行建议 + 关键风险与机会各 1-2 条（并入风险提示）",
        keywords=("结论与建议", "结论和建议", "结论及建议", "结论", "建议"),
    ),
    ChapterSpec(
        key="references",
        title="信息来源",
        scope="common",
        form="编号参考文献清单（[n] 机构/作者 (年份). 标题. 原文）",
        form_brief="精简 [n] 编号清单（5-10 条，含标题与原文链接）",
        keywords=("参考文献", "信息来源", "参考资料"),
    ),
)

INVARIANTS: tuple[tuple[str, str], ...] = (
    ("summary", "执行摘要"),
    ("takeaways", "核心结论"),
    ("references", "参考文献"),
)

CITATION_RULES = (
    "- 正文行内一律使用 [n] 编号引用（如 [1][2]），编号按正文首次出现顺序递增，"
    "同一来源全文复用同一编号；\n"
    "- 绝对不要在正文括号里写「机构名，日期」「(Publisher, Year)」这类作者—年份标注（会打断阅读）；\n"
    "- 报告末尾给出「参考文献」章节，每条严格按「[n] 机构/作者 (年份). 标题. [原文](url)」书写，"
    "方括号编号即正文角标编号，条目顺序与正文 [n] 一一对应；\n"
    "- 参考资料必须是按编号逐条书写的行，禁止用 -、• 无序符号，禁止只有「1.」这种无序号的自动列表；"
    "每条都要带原文链接，查不到年份写 (n.d.)，不要编造。"
)

CHART_RULES = (
    "- 报告必须至少包含 1 张图表；按数据形态选择最合适的图表类型：\n"
    "  · 规模绝对值 + 增速/渗透率 → trend（折线/面积趋势，可含预测）；\n"
    "  · 区域/渠道/客群 TopN 排名、头部对比 → compare（条形对比）；\n"
    "  · 占比构成 → share（环形图）；阶段演进/路线 → timeline（路线图）；\n"
    "  · 5-8 个维度的综合能力对比（企业与竞品评分） → radar（能力雷达）；\n"
    "  · 层级逐级流失（转化、TAM-SAM-SOM） → funnel（漏斗图）；\n"
    "  · 玩家份额 × 增速 × 体量三维对比 → bubble（竞争气泡图）。\n"
    "- 图表数据必须来自正文中的真实数字，不要臆造；若正文缺少集中表格，也要把零散数值整理成一张图表呈现；\n"
    "- 在报告正文之后、参考文献之前，用 ```chart-spec 代码块输出图表数据（JSON），前端据此渲染；"
    "格式见下方示例。"
)

# chart-spec 代码块的 JSON 结构示例（与后端 report_mapper._extract_chart_spec / 前端 report.ts 对齐）
CHART_SPEC_EXAMPLE = (
    "```chart-spec\n"
    '{\n'
    '  "charts": [\n'
    '    {\n'
    '      "type": "trend",\n'
    '      "title": "市场规模走势",\n'
    '      "subtitle": "2022-2026 年（含预测）",\n'
    '      "section": "市场规模",\n'
    '      "unit": "亿元",\n'
    '      "points": [{"label": "2022", "value": 100}, {"label": "2026", "value": 320}],\n'
    '      "note": "数据来源：[1]"\n'
    '    },\n'
    '    {\n'
    '      "type": "radar",\n'
    '      "title": "头部企业能力对比",\n'
    '      "section": "竞争格局",\n'
    '      "axes": ["产品力", "渠道力", "品牌力", "技术研发", "服务能力"],\n'
    '      "series": [\n'
    '        {"label": "本企业", "values": [85, 72, 68, 90, 78]},\n'
    '        {"label": "头部竞品", "values": [78, 88, 92, 75, 70]}\n'
    '      ]\n'
    '    },\n'
    '    {\n'
    '      "type": "funnel",\n'
    '      "title": "用户转化漏斗",\n'
    '      "section": "商业模式",\n'
    '      "unit": "万",\n'
    '      "steps": [\n'
    '        {"label": "曝光触达", "value": 100, "display": "100 万"},\n'
    '        {"label": "付费转化", "value": 1.2, "display": "1.2 万"}\n'
    '      ]\n'
    '    },\n'
    '    {\n'
    '      "type": "bubble",\n'
    '      "title": "竞争格局气泡",\n'
    '      "section": "竞争格局",\n'
    '      "xAxis": "市场份额（%）",\n'
    '      "yAxis": "增速（%）",\n'
    '      "points": [\n'
    '        {"label": "企业A", "x": 32, "y": 12, "r": 860},\n'
    '        {"label": "企业B", "x": 22, "y": 18, "r": 480}\n'
    '      ]\n'
    '    }\n'
    '  ]\n'
    '}\n'
    "```\n"
    "（type 支持 trend / compare / share / timeline / radar / funnel / bubble；"
    "radar 的 values 顺序与 axes 一一对应、统一 0-100；bubble 的 r 代表体量（如营收）。"
    "数值必须取自正文真实数据，选不准类型时优先 trend / compare。）"
)


def chapters_for_depth(depth: str = "deep") -> list[ChapterSpec]:
    """按报告深度返回章节骨架。

    简报（simple）取 common 且 simple=True 的章节（共 7 章）；
    深报（deep）取全部章节。
    """
    deep = (depth or "deep").lower() == "deep"
    if deep:
        return [c for c in CHAPTERS]
    return [c for c in CHAPTERS if c.scope == "common" and c.simple]


def spec_prompt_block(
    depth: str = "deep", language: str = "chinese", include_skeleton: bool = True
) -> str:
    """生成注入给写作模型的格式规范段落。

    include_skeleton=False 用于「已审核大纲」场景：此时章节标题以大纲为唯一真源，
    不能再把规范骨架塞给模型，否则模型会混用两套标题（大纲 vs 骨架）。
    """
    deep = (depth or "deep").lower() == "deep"
    # 简报速览版（title_brief/form_brief）仅对中文 simple 生效；
    # 英文模式与深报一律用论证版（title/form），避免中文标题混入英文报告。
    use_brief = (not deep) and (language or "").lower().startswith("ch")
    rows = []
    for c in chapters_for_depth(depth):
        title = (c.title_brief or c.title) if use_brief else c.title
        form = (c.form_brief or c.form) if use_brief else c.form
        # 骨架不用「1. 2. 3.」编号：模型会把编号抄进 markdown 标题，
        # 而执行摘要/核心结论会被前端独立渲染并剥离，正文首章序号就变成「3.」
        rows.append(f"· {title} —— {form}")
    skeleton = "\n".join(rows)
    skeleton_block = (
        f"- 章节骨架（保持顺序，标题可细化但不要增删章节）：\n{skeleton}\n"
        if include_skeleton
        else ""
    )
    skeleton_block_en = (
        f"- Chapter skeleton (keep this order; you may refine titles but do not add/remove chapters):\n{skeleton}\n"
        if include_skeleton
        else ""
    )
    if (language or "").lower().startswith("ch"):
        return (
            "【报告格式规范（必须遵守，违反即不合格）】\n"
            "★ 硬性要求：正文引用必须是 [n] 数字编号；参考文献必须是「[n] 机构/作者 (年份). 标题. [原文](url)」编号清单；报告至少含 1 张图表。\n"
            f"{skeleton_block}"
            f"{CITATION_RULES}\n"
            f"{CHART_RULES}\n"
            f"chart-spec 示例：\n{CHART_SPEC_EXAMPLE}\n"
            "- 章节标题不要自带「1.」「2.」「一、」这类序号（序号由排版自动生成）；"
            "不要写目录；不要写与正文重复的摘要段落。"
        )
    return (
        "[REPORT FORMAT SPEC (must follow — violations fail)]\n"
        "★ HARD REQUIREMENTS: in-text citations must be numeric [n]; the reference list must be a numbered 1. 2. 3. list; the report must include at least 1 chart.\n"
        f"{skeleton_block_en}"
        "- Use numeric in-text citations like [1][2]; the same source keeps the same number.\n"
        "- Never write '(Publisher, Year)' or '（机构，年份）' inside the running text.\n"
        "- End the report with a 'References' chapter listing every cited source as a numbered list (1. 2. 3.), ordered by citation number; do NOT use bullet points.\n"
        "- The report MUST contain at least one chart based on real numbers from the report body. Output chart data in a ```chart-spec fenced JSON block.\n"
        "- Pick the chart type by data shape: absolute size + growth → trend; TopN ranking / head-to-head → compare; composition → share; staged evolution → timeline; multi-dimension capability scores (5-8 axes, 0-100) → radar; stage-by-stage attrition → funnel; share × growth × size → bubble.\n"
        "- Do NOT prefix section headings with numbers like '1.' '2.' (numbering is generated by the layout); no table of contents; no duplicated summary paragraph."
    )


def outline_prompt_block(depth: str = "deep") -> str:
    """生成注入给大纲模型的章节清单提示。"""
    deep = (depth or "deep").lower() == "deep"
    items = []
    for c in chapters_for_depth(depth):
        title = c.title if deep else (c.title_brief or c.title)
        # 不带数字编号：避免模型把序号写进章节标题
        items.append(f"- {title}")
    return "建议章节（可细化标题、可按素材丰富度合并相邻章节，但不得缺少必需章节）：\n" + "\n".join(items)


def match_chapters(
    headings: Sequence[str], depth: str = "deep", extra: Sequence[str] = ()
) -> dict:
    """把报告实际标题匹配到规范章节，返回匹配/缺失情况。

    Args:
        headings: 报告里出现的标题文本（h1~h4）。
        depth: 报告深度，simple 只校验收敛版骨架。
        extra: 正文之外已经渲染的区块标题（如执行摘要），视为已满足。

    Returns:
        {"matched": {key: heading}, "missing": [title], "ok": bool, "coverage": float}
    """
    specs = chapters_for_depth(depth)
    heads = [h.strip() for h in list(extra or []) + list(headings or []) if h and h.strip()]

    # 每个标题归属到「关键词最长」的规范章节，避免「结论」被核心结论抢先匹配
    owner: dict[str, str] = {}
    for head in heads:
        best: tuple[str, str] | None = None
        for spec in specs:
            for kw in spec.keywords:
                if kw and kw in head and (best is None or len(kw) > len(best[1])):
                    best = (spec.key, kw)
        if best and head not in owner:
            owner[head] = best[0]

    matched: dict[str, str] = {}
    used: set[str] = set()
    for head in heads:
        key = owner.get(head)
        if not key or key in matched or head in used:
            continue
        matched[key] = head
        used.add(head)

    deep = (depth or "deep").lower() == "deep"
    missing = [
        (c.title if deep else (c.title_brief or c.title))
        for c in specs
        if (c.required_deep if deep else c.required) and c.key not in matched
    ]
    return {
        "matched": matched,
        "missing": missing,
        "ok": not missing,
        "coverage": round(len(matched) / len(specs), 3) if specs else 0.0,
    }


def check_report(
    headings: Sequence[str] = (),
    has_summary: bool = False,
    has_takeaways: bool = False,
    has_references: bool = False,
    depth: str = "deep",
) -> dict:
    """体检一份报告：必需要素是否齐备 + 推荐主题覆盖度。

    必需要素（摘要 / 核心结论 / 参考文献）与主题无关，缺失即判定不通过；
    推荐主题（市场规模、竞争格局…）只是行业调研的常见骨架，任意主题的报告
    都可能用别的章节名，因此只统计覆盖度，不作为失败项。

    Returns:
        {"ok", "invariants", "missing", "suggested", "coverage", "matched", "depth"}
    """
    flags = {
        "summary": has_summary,
        "takeaways": has_takeaways,
        "references": has_references,
    }
    invariants = [
        {"key": key, "label": label, "ok": bool(flags.get(key))}
        for key, label in INVARIANTS
    ]
    missing = [i["label"] for i in invariants if not i["ok"]]
    covered = match_chapters(headings, depth=depth)
    return {
        "ok": not missing,
        "invariants": invariants,
        "missing": missing,
        "suggested": covered["missing"],
        "coverage": covered["coverage"],
        "matched": covered["matched"],
        "depth": depth,
    }