"""报告格式规范（backend/report_spec.py）的一致性测试。

规范是生成端 prompt 与校验端 mapper 的单一真源，这里守住三件事：
1. 章节骨架按 depth 收敛（simple 不含 deep 专属章节）；
2. 引用规范（[n] 编号 + 参考文献）确实出现在写作 prompt 里；
3. 结构校验能正确识别缺失章节，且不会把「结论与建议」误判给「核心结论」。
"""

from backend.report_spec import (
    CHAPTERS,
    chapters_for_depth,
    match_chapters,
    outline_prompt_block,
    spec_prompt_block,
)


def test_depth_scopes_chapter_skeleton():
    deep = {c.key for c in chapters_for_depth("deep")}
    simple = {c.key for c in chapters_for_depth("simple")}

    assert "swot" in deep and "chain" in deep and "trend" in deep
    assert "swot" not in simple and "chain" not in simple and "trend" not in simple
    # 深报专属章节（关键假设 / 跟踪催化剂）不出现在简版
    assert "assumptions" in deep and "catalysts" in deep
    assert "assumptions" not in simple and "catalysts" not in simple
    assert simple < deep
    # 公共章节两档都在
    for key in ("summary", "market", "competition", "risk", "conclusion", "references"):
        assert key in deep and key in simple


def test_spec_prompt_block_contains_citation_and_chart_rules():
    block = spec_prompt_block(depth="simple", language="chinese")

    assert "[n]" in block
    assert "参考文献" in block
    assert "不要在正文括号里写" in block
    assert "折线" in block  # 图表呈现形式
    # simple 模式下不出现 deep 专属章节
    assert "SWOT" not in block
    assert "产业链图谱" not in block


def test_spec_prompt_block_english_variant():
    block = spec_prompt_block(depth="deep", language="english")

    assert "REPORT FORMAT SPEC" in block
    assert "[1][2]" in block
    assert "References" in block


def test_outline_prompt_block_lists_all_required_chapters():
    block = outline_prompt_block(depth="simple")
    # 简报下章节取速览标题（title_brief 优先），与 outline_prompt_block 口径一致
    titles = [c.title_brief or c.title for c in chapters_for_depth("simple")]

    for title in titles:
        assert title in block


def test_match_chapters_detects_missing():
    headings = [
        "2026年储能行业研究报告",
        "一、市场规模与行业景气度",
        "二、竞争格局重塑",
        "三、风险提示",
    ]
    result = match_chapters(headings, depth="simple", extra=["执行摘要", "参考文献"])

    assert result["ok"] is False
    assert "结论与行动建议" in result["missing"]
    assert "市场规模与增长" not in result["missing"]
    assert result["coverage"] < 1


def test_match_chapters_prefers_longest_keyword():
    """「结论与建议」应归到结论章节，而不是被核心结论抢走。"""
    headings = ["核心结论", "结论与建议"]
    result = match_chapters(headings, depth="simple")

    assert result["matched"]["takeaways"] == "核心结论"
    assert result["matched"]["conclusion"] == "结论与建议"


def test_match_chapters_full_report_is_ok():
    headings = [c.title for c in chapters_for_depth("simple")]
    result = match_chapters(headings, depth="simple")

    assert result["ok"] is True
    assert result["missing"] == []


def test_spec_chapters_have_keywords_and_forms():
    for spec in CHAPTERS:
        assert spec.keywords, f"{spec.key} 缺少匹配关键词"
        assert spec.form, f"{spec.key} 缺少呈现形式"


def test_mapper_reports_structure_check():
    """适配层产出体检结果：必需要素缺失才判定不通过。"""
    from backend.stages.report_mapper import markdown_to_real_report

    markdown = "# 2026年储能行业研究报告\n\n## 一、市场规模与增长\n\n正文内容。\n"
    report = markdown_to_real_report(markdown, depth="simple")

    structure = report["structure"]
    assert structure["depth"] == "simple"
    # 摘要存在 → 核心结论视为满足（前端会从摘要回退生成）；仅参考文献缺失
    assert structure["ok"] is False
    assert structure["missing"] == ["参考文献"]
    assert "市场规模与增长" not in structure["missing"]
    assert "市场规模与增长" not in structure["suggested"]


def test_reference_chapter_is_not_duplicated_in_body():
    """带括号注释的参考资料标题也必须被剥离，否则正文与末尾清单重复。"""
    from backend.stages.report_mapper import markdown_to_real_report

    markdown = (
        "# 2026年光伏行业研究报告\n\n## 一、市场规模与增长\n\n正文 [1]。\n\n"
        "## 参考文献（References）\n\n"
        "1. 机构B (2024). 报告B. [原文](https://b.example)\n"
    )
    report = markdown_to_real_report(markdown, query="光伏", context="", sources=[])

    body = report["sections"][0]["paragraphs"][0]
    # 章节标题不能再留在正文（否则会渲染成第二个「参考文献」章）
    assert "<h2>参考文献" not in body
    assert "<h2>信息来源" not in body
    # 条目只以角标 title 的形式出现在正文里，不能再渲染成列表
    assert "<li" not in body and "<ol" not in body
    # 条目被合并进末尾统一渲染的清单，且只出现一次
    headings = [s["heading"] for s in report["sections"]]
    assert headings.count("参考资料") == 1
    ref_html = report["sections"][headings.index("参考资料")]["paragraphs"][0]
    assert ref_html.count("https://b.example") == 1


def test_duplicate_reference_chapters_are_merged():
    """模型同时写「信息来源」和「参考文献」时，两章条目都并入末尾清单。"""
    from backend.stages.report_mapper import markdown_to_real_report

    markdown = (
        "# 报告\n\n## 一、市场格局\n\n正文 [1][2]。\n\n"
        "## 信息来源\n\n1. 机构A (2024). 报告A. [原文](https://a.example)\n\n"
        "## 参考文献（References）\n\n"
        "1. 机构B (2024). 报告B. [原文](https://b.example)\n"
    )
    report = markdown_to_real_report(markdown, query="q", context="", sources=[])

    body = report["sections"][0]["paragraphs"][0]
    assert "<h2>信息来源" not in body and "<h2>参考文献" not in body
    headings = [s["heading"] for s in report["sections"]]
    assert headings.count("参考资料") == 1
    ref_html = report["sections"][headings.index("参考资料")]["paragraphs"][0]
    assert "https://a.example" in ref_html
    assert "https://b.example" in ref_html


def test_reference_heading_matcher_does_not_eat_content_chapters():
    """普通内容章节（如「数据来源与口径」）不能被当成参考资料章剥掉。"""
    from backend.stages.report_mapper import _REF_TITLE_RE

    for title in ("## 市场规模与增长", "## 竞争格局", "## 数据来源与口径", "## 主要结论"):
        assert not _REF_TITLE_RE.match(title), title


def test_check_report_only_flags_invariants():
    """自定义主题的报告不应被判为缺章节（主题只是建议）。"""
    from backend.report_spec import check_report

    result = check_report(
        headings=["2026中国数字营销趋势报告", "1. 市场格局：结构性矛盾", "2. AI重构营销全链路"],
        has_summary=True,
        has_takeaways=True,
        has_references=True,
        depth="simple",
    )

    assert result["ok"] is True
    assert result["missing"] == []
    # 主题覆盖度只是参考值，不影响判定
    assert result["coverage"] < 1
    assert result["suggested"]
