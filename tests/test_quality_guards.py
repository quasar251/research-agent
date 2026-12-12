"""quality_guards 三项机械校验的单元测试。

对应 skills/{source-triage-grading, citation-grounding-check, claim-verification}。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.stages.quality_guards import (  # noqa: E402
    grade_source,
    grade_sources,
    validate_citations,
    validate_reference_format,
    verify_numeric_claims,
)


# ---------------------------------------------------------------------------
# grade_source：来源准入与分级
# ---------------------------------------------------------------------------


class TestGradeSource:
    def test_tier1_official(self):
        g = grade_source("https://www.miit.gov.cn/xxx", "工信部文件")
        assert g["grade"] == "1" and g["decision"] == "accept"

    def test_tier1_filing_by_title(self):
        g = grade_source("https://example.com/report.pdf", "宁德时代2025年年度报告")
        assert g["grade"] == "1"

    def test_tier1_research(self):
        g = grade_source("https://arxiv.org/abs/2401.12345")
        assert g["grade"] == "1" and g["decision"] == "accept"

    def test_tier2_media(self):
        g = grade_source("https://www.reuters.com/article/x")
        assert g["grade"] == "2" and g["decision"] == "accept"

    def test_tier2_self_media_accept(self):
        g = grade_source("https://mp.weixin.qq.com/s/abc")
        assert g["grade"] == "2" and g["decision"] == "accept"

    def test_tier3_baike_reject(self):
        g = grade_source("https://baike.baidu.com/item/x")
        assert g["grade"] == "3" and g["decision"] == "reject"

    def test_unknown_defaults_to_tier2_not_rejected(self):
        g = grade_source("https://some-unknown-site.example.com/a")
        assert g["grade"] == "2" and g["decision"] == "accept"

    def test_unknown_is_marked_default(self):
        """Rule hits and the fallback are both tier 2, but consumers must be able
        to tell "a host we classified" from "never seen this host" — the eval's
        authority scorer defers the latter to the LLM instead of scoring 0.55."""
        unknown = grade_source("https://some-unknown-site.example.com/a")
        known   = grade_source("https://pdf.dfcfw.com/a.pdf")
        assert unknown["matched"] == "default"
        assert known["matched"] == "rule"

    def test_tier1_chinese_brokerage_research(self):
        # 券商研究所 PDF 是中文行业研究的主要严谨二手源，此前只有英文/学术白名单，
        # 导致 source_grade_tier1 常年为 0。
        for url in (
            "https://pdf.dfcfw.com/pdf/H3_AP20240101.pdf",
            "https://www.guosen.com.cn/report/1.pdf",
            "https://www.swsresearch.com/a",
        ):
            g = grade_source(url)
            assert g["grade"] == "1" and g["matched"] == "rule", url

    def test_tier1_official_statistics_and_association(self):
        for url in (
            "http://www.stats.gov.cn/sj/zxfb/2024.html",
            "http://www.customs.gov.cn/a",
            "http://www.caam.org.cn/b",
        ):
            assert grade_source(url)["grade"] == "1", url

    def test_tier1_by_research_title(self):
        g = grade_source("https://example.com/x.pdf", "2026年光伏行业深度研究报告")
        assert g["grade"] == "1" and g["matched"] == "rule"

    def test_brokerage_ugc_subdomain_denied_to_tier2(self):
        """东方财富主域在 1 级清单里，但「财富号」是自媒体发文，股吧是 UGC。"""
        for url in (
            "https://caifuhao.eastmoney.com/news/20240101",
            "https://guba.eastmoney.com/news,300750,1.html",
        ):
            g = grade_source(url)
            assert g["grade"] == "2" and g["decision"] == "accept", url
            assert g["matched"] == "rule", url

    def test_tier3_ugc_communities_reject(self):
        """个人专栏/社区问答必须与研报区分开，否则权威度指标失去区分度。"""
        for url in (
            "https://zhuanlan.zhihu.com/p/123",
            "https://xueqiu.com/1234/5678",
            "https://www.jianshu.com/p/abc",
            "https://baijiahao.baidu.com/s?id=1",
            "https://b2bwiki.baidu.com/article/1",
        ):
            g = grade_source(url)
            assert g["grade"] == "3" and g["decision"] == "reject", url

    def test_tier3_path_rule_matches_path_not_just_host(self):
        """``sohu.com/a/`` only covers搜狐的自媒体发文路径：整站不拒收（也有正规署名
        报道），所以规则必须同时看 host 与 path。此前只拿 host 比较，该条永不命中。"""
        for url in (
            "https://www.sohu.com/a/123456_789",
            "https://m.sohu.com/a/2",
        ):
            g = grade_source(url)
            assert g["grade"] == "3" and g["matched"] == "rule", url

    def test_tier3_path_rule_leaves_other_paths_alone(self):
        g = grade_source("https://www.sohu.com/news/1")
        assert g["grade"] == "2" and g["matched"] == "default"

    def test_grade_sources_split(self):
        kept, rejected = grade_sources(
            [
                {"url": "https://www.gov.cn/a", "title": "政策"},
                {"url": "https://wenku.baidu.com/b", "title": "文档"},
            ]
        )
        assert len(kept) == 1 and kept[0]["grade"] == "1"
        assert len(rejected) == 1 and rejected[0]["grade"] == "3"


# ---------------------------------------------------------------------------
# validate_citations：引用存在性与内容一致性
# ---------------------------------------------------------------------------


class TestValidateCitations:
    SOURCES = [
        {"url": "https://www.reuters.com/a", "title": "r1"},
        {"url": "https://arxiv.org/abs/1", "title": "r2"},
    ]

    def test_ok(self):
        refs = [
            {"label": "a", "url": "https://www.reuters.com/a"},
            {"label": "b", "url": "https://arxiv.org/abs/1"},
        ]
        out = validate_citations("正文 <a>[1]</a> 和 [2]", refs, self.SOURCES)
        assert out["ok"] and out["fatal_count"] == 0 and out["fixable_count"] == 0

    def test_cited_number_out_of_range_fatal(self):
        refs = [{"label": "a", "url": "https://www.reuters.com/a"}]
        out = validate_citations("正文 [1] 与 [5]", refs, self.SOURCES)
        assert not out["ok"] and out["fatal"][0]["issue"] == "编号越界"

    def test_fabricated_url_fatal(self):
        refs = [{"label": "x", "url": "https://made-up-site.example.com/fake"}]
        out = validate_citations("正文 [1]", refs, self.SOURCES)
        assert not out["ok"] and out["fatal"][0]["issue"] == "来源不在证据池"

    def test_same_domain_different_path_fixable(self):
        refs = [{"label": "x", "url": "https://www.reuters.com/other-path"}]
        out = validate_citations("正文 [1]", refs, self.SOURCES)
        assert out["ok"] and out["fixable"][0]["issue"] == "同域不同路径"

    def test_unused_reference_fixable(self):
        refs = [
            {"label": "a", "url": "https://www.reuters.com/a"},
            {"label": "b", "url": "https://arxiv.org/abs/1"},
        ]
        out = validate_citations("正文 [1]", refs, self.SOURCES)
        assert out["ok"] and out["fixable"][0]["issue"] == "未被正文引用"

    def test_trailing_slash_and_fragment_normalized(self):
        refs = [{"label": "a", "url": "https://www.reuters.com/a/"}]
        out = validate_citations("[1]", refs, [{"url": "https://reuters.com/a#top"}])
        assert out["ok"] and out["fatal_count"] == 0


# ---------------------------------------------------------------------------
# validate_reference_format：参考资料条目格式 [x] 机构/作者 (年份). 标题. 原文
# ---------------------------------------------------------------------------


class TestValidateReferenceFormat:
    def test_standard_entry_ok(self):
        refs = [{"label": "[1] 中研普华 (2026). 2026-2030年生物医药行业全景研究. [原文](https://x.com/a)",
                 "url": "https://x.com/a"}]
        out = validate_reference_format(refs)
        assert out["ok"] and out["issue_count"] == 0

    def test_numeric_prefix_stripped_not_fatal(self):
        # 编号前缀由渲染层统一生成/重排，原始 label 自带 "1. " 不算错误
        refs = [{"label": "1. 中研普华 (2026). 行业全景. [原文](https://x.com/a)", "url": "https://x.com/a"}]
        out = validate_reference_format(refs)
        assert out["ok"] and out["issue_count"] == 0

    def test_missing_url_fatal(self):
        refs = [{"label": "[1] 中研普华 (2026). 行业全景. 原文", "url": ""}]
        out = validate_reference_format(refs)
        assert not out["ok"] and out["fatal"][0]["issue"] == "缺原文链接"

    def test_missing_title_fixable(self):
        refs = [{"label": "[1] 中研普华 (2026). ", "url": "https://x.com/a"}]
        out = validate_reference_format(refs)
        assert out["ok"] and any(f["issue"] == "标题缺失" for f in out["fixable"])

    def test_missing_year_fixable(self):
        refs = [{"label": "[1] 中研普华. 行业全景. [原文](https://x.com/a)", "url": "https://x.com/a"}]
        out = validate_reference_format(refs)
        assert out["ok"] and any(f["issue"] == "缺年份" for f in out["fixable"])


# ---------------------------------------------------------------------------
# verify_numeric_claims：数值主张核验
# ---------------------------------------------------------------------------


class TestVerifyNumericClaims:
    EVIDENCE = ["2025年市场规模达320亿元，同比增长18%。来源：Reuters报道"]

    def test_supported(self):
        out = verify_numeric_claims(["市场规模达320亿元"], [self.EVIDENCE[0]])
        assert out["claims"][0]["verdict"] == "supported"

    def test_comma_number_normalized(self):
        out = verify_numeric_claims(["规模约1,200亿"], ["1200亿规模"])
        assert out["claims"][0]["verdict"] == "supported"

    def test_insufficient(self):
        out = verify_numeric_claims(["渗透率为45%"], [self.EVIDENCE[0]])
        assert out["claims"][0]["verdict"] == "insufficient"
        assert out["insufficient_count"] == 1

    def test_partial(self):
        out = verify_numeric_claims(["市场规模320亿元，渗透率45%"], [self.EVIDENCE[0]])
        assert out["claims"][0]["verdict"] == "partial"

    def test_qualitative(self):
        out = verify_numeric_claims(["行业竞争格局趋于集中"], [self.EVIDENCE[0]])
        assert out["claims"][0]["verdict"] == "qualitative"

    def test_empty_claims(self):
        out = verify_numeric_claims(["", None or ""], [self.EVIDENCE[0]])
        assert out["claims"] == []