"""报告审查 agent（reviewer）的单元测试。

覆盖：
- 机械层 / 语义层的 fatal / fixable 分类
- JSON 解析容错
- 聚合与 ok / status 判定
- LLM 不可用时降级（不抛错）
- 语义层致命触发返工
- 超轮次达上限
全程 monkeypatch，不依赖网络。
"""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.stages import reviewer  # noqa: E402
from backend.stages.reviewer import (  # noqa: E402
    _build_feedback,
    _classify,
    _compact_for_frontend,
    embed_review,
    review_report,
)
from backend.stages.planner import _parse_json  # noqa: E402


# 用假模块替换重依赖 backend.utils.llm，避免测试触发 langchain/pandas 导入
class _FakeLLM:
    def __init__(self):
        self.calls = []
        self._responder = None

    def set(self, responder):
        self._responder = responder

    async def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        if self._responder is None:
            raise RuntimeError("no responder set")
        return self._responder(**kwargs)


@pytest.fixture
def fake_llm(monkeypatch):
    import types

    mod = types.ModuleType("backend.utils.llm")
    fake = _FakeLLM()
    mod.create_chat_completion = fake.create_chat_completion
    monkeypatch.setitem(sys.modules, "backend.utils.llm", mod)
    monkeypatch.setattr("backend.stages.runner.load_context", lambda rid: "context text")
    return fake


CFG = SimpleNamespace(
    smart_llm_model="",
    smart_llm_provider="",
    fast_llm_model="m",
    fast_llm_provider="p",
    fast_token_limit=1000,
    llm_kwargs={},
)


def _clean_structure():
    return {
        "ok": True,
        "missing": [],
        "suggested": [],
        "coverage": 1.0,
        "invariants": [],
        "quality": {
            "citation_ok": True,
            "citation_issues": 0,
            "claim_ok": True,
            "claim_issues": 0,
        },
    }


def _run(structure=None, takeaways=None, body="<p>正文引用 [1] 来源A</p>", review_rounds=0, depth="deep"):
    return {
        "run_id": "t",
        "depth": depth,
        "review_rounds": review_rounds,
        "sources": [{"url": "https://a.com", "title": "来源A", "grade": "P1"}],
        "report": {
            "structure": structure or _clean_structure(),
            "citations": [{"title": "来源A", "source": "https://a.com"}],
            "sections": [{"paragraphs": [body]}],
            "takeaways": takeaways or [{"text": "市场规模达 100 亿元"}],
            "summary": "<p>摘要内容</p>",
        },
    }


# ---------------------------------------------------------------------------
# _parse_json 容错
# ---------------------------------------------------------------------------


class TestParseJson:
    def test_fence_wrapped(self):
        assert _parse_json("```json\n{\"a\": 1}\n```") == {"a": 1}

    def test_leading_text_extracted(self):
        # 文本里夹带的 JSON 也能被提取（planner._parse_json 找首个 { 到末个 }）
        assert _parse_json("好的，结果如下：{\"b\": 2}") == {"b": 2}

    def test_plain_text_returns_empty(self):
        assert _parse_json("这段不是 json") == {}

    def test_empty(self):
        assert _parse_json("") == {}


# ---------------------------------------------------------------------------
# 机械层 / 语义层分类
# ---------------------------------------------------------------------------


class TestClassify:
    def test_citation_fatal_and_fixable(self):
        mech = {
            "citation": {
                "fatal": [{"n": 1, "issue": "来源不在证据池", "detail": "d", "suggestion": "s"}],
                "fixable": [{"n": 2, "issue": "未被正文引用", "detail": "", "suggestion": ""}],
            },
            "claim": {"claims": []},
            "structure": {"missing": [], "suggested": []},
        }
        fatal, fixable = _classify(mech, {"fatal": [], "fixable": []})
        assert any(f["dim"] == "citation" and f["ref"] == "[1]" for f in fatal)
        assert any(f["dim"] == "citation" and f["ref"] == "[2]" for f in fixable)

    def test_structure_missing_is_fatal_suggested_is_fixable(self):
        mech = {
            "citation": {"fatal": [], "fixable": []},
            "claim": {"claims": []},
            "structure": {"missing": ["执行摘要"], "suggested": ["技术趋势"]},
        }
        fatal, fixable = _classify(mech, {"fatal": [], "fixable": []})
        assert any(f["dim"] == "structure" and "执行摘要" in f["issue"] for f in fatal)
        assert any(f["dim"] == "structure" and "技术趋势" in f["issue"] for f in fixable)

    def test_claim_mechanical_never_fatal(self):
        mech = {
            "citation": {"fatal": [], "fixable": []},
            "claim": {
                "claims": [
                    {"text": "市场 100 亿", "verdict": "insufficient"},
                    {"text": "增长 20%", "verdict": "partial"},
                ]
            },
            "structure": {"missing": [], "suggested": []},
        }
        fatal, fixable = _classify(mech, {"fatal": [], "fixable": []})
        assert not any(f["dim"] == "claim" for f in fatal)
        assert len(fixable) == 2 and all(f["dim"] == "claim" for f in fixable)

    def test_semantic_refute_fatal_doubt_fixable(self):
        mech = {
            "citation": {"fatal": [], "fixable": []},
            "claim": {"claims": []},
            "structure": {"missing": [], "suggested": []},
        }
        sem = {
            "fatal": [
                {"claim": "x", "verdict": "refute", "load_bearing": True,
                 "confidence": "high", "evidence": "", "conflict": False, "note": ""}
            ],
            "fixable": [
                {"claim": "y", "verdict": "doubt", "load_bearing": False,
                 "confidence": "low", "evidence": "", "conflict": False, "note": ""}
            ],
        }
        fatal, fixable = _classify(mech, sem)
        assert len(fatal) == 1 and fatal[0]["dim"] == "semantic"
        assert len(fixable) == 1 and fixable[0]["dim"] == "semantic"


class TestHelpers:
    def test_build_feedback_contains_fatal(self):
        fb = _build_feedback(
            [{"dim": "citation", "issue": "编造引用", "suggestion": "删除"}], []
        )
        assert "编造引用" in fb and "致命" in fb

    def test_compact_shape(self):
        rev = {
            "round": 2, "status": "pass", "ok": True,
            "fatal_count": 0, "fixable_count": 1,
            "semantic": {"ran": True},
            "fatal": [], "fixable": [{"dim": "claim", "issue": "x", "detail": "d"}],
        }
        c = _compact_for_frontend(rev)
        assert c["ok"] and c["semantic_ran"] and c["fixable_count"] == 1
        assert c["fixable"][0]["dim"] == "claim"

    def test_embed_review_into_structure(self):
        report = {"structure": {"ok": True}}
        out = embed_review(report, {"round": 1, "status": "pass", "ok": True,
                                    "fatal_count": 0, "fixable_count": 0,
                                    "semantic": {"ran": False}, "fatal": [], "fixable": []})
        assert out["structure"]["review"]["ok"] is True
        # 不污染原 report
        assert "review" not in report["structure"]


# ---------------------------------------------------------------------------
# review_report 端到端（LLM 全部 monkeypatch）
# ---------------------------------------------------------------------------


class TestReviewReport:
    def test_pass_when_clean(self, fake_llm):
        fake_llm.set(lambda **kw: '{"findings": []}')
        r = asyncio.run(review_report(_run(), cfg=CFG, max_rounds=2))
        assert r["ok"] is True
        assert r["status"] == "pass"
        assert r["semantic"]["ran"] is True
        assert r["feedback"] == ""

    def test_rework_on_semantic_refute(self, fake_llm):
        findings = {
            "findings": [
                {
                    "claim": "市场规模达 100 亿元",
                    "verdict": "refute",
                    "load_bearing": True,
                    "confidence": "high",
                    "evidence": "来源A显示 50 亿",
                    "conflict": True,
                    "note": "数字矛盾",
                }
            ]
        }
        fake_llm.set(lambda **kw: json.dumps(findings, ensure_ascii=False))
        r = asyncio.run(review_report(_run(), cfg=CFG, max_rounds=2))
        assert r["ok"] is False
        assert r["status"] == "rework"
        assert r["feedback"]  # 非空，用于返工
        assert any(f["dim"] == "semantic" for f in r["fatal"])

    def test_load_bearing_insufficient_is_fatal(self, fake_llm):
        findings = {"findings": [{"claim": "x", "verdict": "insufficient",
                                  "load_bearing": True, "confidence": "high",
                                  "evidence": "", "conflict": False, "note": ""}]}
        fake_llm.set(lambda **kw: json.dumps(findings))
        r = asyncio.run(review_report(_run(), cfg=CFG, max_rounds=2))
        assert r["status"] == "rework"
        assert any(f["verdict"] == "insufficient" for f in r["semantic"]["fatal"])

    def test_doubt_only_is_fixable_not_rework(self, fake_llm):
        # takeaway 不含数字，避免机械层数值主张计入 fixable，只看语义 doubt
        findings = {"findings": [{"claim": "x", "verdict": "doubt",
                                  "load_bearing": False, "confidence": "medium",
                                  "evidence": "", "conflict": False, "note": ""}]}
        fake_llm.set(lambda **kw: json.dumps(findings))
        r = asyncio.run(review_report(_run(takeaways=[{"text": "行业前景良好"}]), cfg=CFG, max_rounds=2))
        assert r["ok"] is True
        assert r["status"] == "pass"
        # 语义 doubt 应进 fixable 且不产生 fatal；机械层可能另有 fixable，不假设总数精确为 1
        assert any(f["dim"] == "semantic" and f.get("code") == "semantic_doubt" for f in r["fixable"])
        assert r["fatal_count"] == 0

    def test_llm_failure_degrades_no_throw(self, fake_llm):
        def boom(**kw):
            raise RuntimeError("network down")

        fake_llm.set(boom)
        # 机械层干净 → 降级后仍 pass，不抛异常
        r = asyncio.run(review_report(_run(), cfg=CFG, max_rounds=2))
        assert r["semantic"]["ran"] is False
        assert "raw_error" in r["semantic"]
        assert r["status"] == "pass"

    def test_llm_returns_empty_findings(self, fake_llm):
        fake_llm.set(lambda **kw: "")
        r = asyncio.run(review_report(_run(), cfg=CFG, max_rounds=2))
        assert r["semantic"]["ran"] is False
        assert r["status"] == "pass"

    def test_max_rounds_exceeded_delivers(self, fake_llm):
        fake_llm.set(lambda **kw: '{"findings": []}')
        bad_struct = _clean_structure()
        bad_struct["ok"] = False
        bad_struct["missing"] = ["执行摘要"]  # 机械层致命
        run = _run(structure=bad_struct, review_rounds=5)  # round_num=6 > max_rounds=2
        r = asyncio.run(review_report(run, cfg=CFG, max_rounds=2))
        assert r["status"] == "max_rounds_exceeded"
        assert r["feedback"] == ""
        assert r["ok"] is False

    def test_review_round_increments_from_run(self, fake_llm):
        fake_llm.set(lambda **kw: '{"findings": []}')
        run = _run(review_rounds=1)
        r = asyncio.run(review_report(run, cfg=CFG, max_rounds=2))
        assert r["round"] == 2


class TestCheckCharts:
    """图表有效性检查：无数据系列的图会让前端渲染空卡片，需被识别为无效。"""

    def test_valid_charts_all_types(self):
        report = {
            "charts": [
                {"type": "trend", "title": "T1", "points": [{"label": "a", "value": 1}]},
                {"type": "compare", "title": "T2", "items": [{"label": "x", "value": 2}]},
                {"type": "radar", "title": "T3", "axes": ["a", "b", "c"],
                 "series": [{"label": "s", "values": [1, 2, 3]}]},
            ]
        }
        res = reviewer._check_charts(report)
        assert res["total"] == 3 and res["invalid"] == [] and res["ok"] is True

    def test_invalid_charts_flagged(self):
        report = {
            "charts": [
                {"type": "radar", "title": "缺系列", "axes": ["a", "b", "c"]},
                {"type": "trend", "title": "空点", "points": []},
                {"type": "compare", "title": "无 items"},
            ]
        }
        res = reviewer._check_charts(report)
        assert res["total"] == 3
        assert set(res["invalid"]) == {"缺系列", "空点", "无 items"}
        assert res["ok"] is False

    def test_no_charts_is_ok(self):
        assert reviewer._check_charts({"charts": []}) == {"total": 0, "invalid": [], "ok": True}


# ---------------------------------------------------------------------------
# 语义层 insufficient 的证据命中校验：避免框架性主张误判致命触发无效返工
# ---------------------------------------------------------------------------


class TestSemanticInsufficientEvidenceGuard:
    """insufficient 承重主张：证据池有相关素材 → 降级 fixable 不返工；
    证据池完全无命中（纯无中生有）→ 才判致命走补检索。"""

    def test_framework_claim_with_evidence_not_fatal(self, fake_llm, monkeypatch):
        # context 含框架主张的构成要素（肿瘤 / CGT / 出海授权），但无整句原话
        monkeypatch.setattr(
            "backend.stages.runner.load_context",
            lambda rid: (
                "肿瘤治疗领域2025年规模预计突破4800亿元，CGT渗透率不足5%，"
                "2024年生物药License-out交易超300亿美元，国产替代提速。"
            ),
        )
        findings = {"findings": [{
            "claim": (
                "中国生物医药行业未来五年将呈现总量稳增、结构剧变、格局分化三大特征，"
                "肿瘤与CGT是增量主引擎，出海授权是估值胜负手"
            ),
            "verdict": "insufficient", "load_bearing": True, "confidence": "high",
            "evidence": "", "conflict": False, "note": "证据池有零散素材但无整句原话",
        }]}
        fake_llm.set(lambda **kw: json.dumps(findings, ensure_ascii=False))
        r = asyncio.run(review_report(
            _run(takeaways=[{"text": "行业前景良好"}]), cfg=CFG, max_rounds=2
        ))
        # 有要素命中 → 不判致命 → 不返工
        assert r["status"] == "pass"
        assert r["fatal_count"] == 0
        # 仍作为语义提醒出现在 fixable
        assert any(f["dim"] == "semantic" for f in r["fixable"])

    def test_claim_without_any_evidence_is_fatal(self, fake_llm, monkeypatch):
        # context 与主张完全无关 → 无命中 → 致命，走补检索/返工
        monkeypatch.setattr(
            "backend.stages.runner.load_context",
            lambda rid: "一段与主张毫无关联的素材内容",
        )
        findings = {"findings": [{
            "claim": "量子计算拓扑比特纠错突破，将颠覆生物医药研发",
            "verdict": "insufficient", "load_bearing": True, "confidence": "high",
            "evidence": "", "conflict": False, "note": "",
        }]}
        fake_llm.set(lambda **kw: json.dumps(findings, ensure_ascii=False))
        r = asyncio.run(review_report(
            _run(takeaways=[{"text": "行业前景良好"}]), cfg=CFG, max_rounds=2
        ))
        assert r["status"] == "rework"
        assert any(f["dim"] == "semantic" for f in r["fatal"])

    def test_refute_still_fatal_regardless_of_evidence(self, fake_llm, monkeypatch):
        # 被证据证伪（refute）永远致命，不受证据命中校验影响
        monkeypatch.setattr(
            "backend.stages.runner.load_context",
            lambda rid: "肿瘤治疗领域规模约4800亿元",
        )
        findings = {"findings": [{
            "claim": "肿瘤规模达10000亿元",
            "verdict": "refute", "load_bearing": True, "confidence": "high",
            "evidence": "来源显示4800亿", "conflict": True, "note": "数字矛盾",
        }]}
        fake_llm.set(lambda **kw: json.dumps(findings, ensure_ascii=False))
        r = asyncio.run(review_report(
            _run(takeaways=[{"text": "行业前景良好"}]), cfg=CFG, max_rounds=2
        ))
        assert r["status"] == "rework"
        assert r["fatal_count"] >= 1
        assert any(f.get("code") == "semantic_refute" for f in r["fatal"])

    def test_empty_context_insufficient_is_fatal(self, fake_llm, monkeypatch):
        # context 为空 → 证据池无任何素材 → insufficient 承重主张判致命
        monkeypatch.setattr("backend.stages.runner.load_context", lambda rid: "")
        findings = {"findings": [{
            "claim": "市场规模将达万亿", "verdict": "insufficient",
            "load_bearing": True, "confidence": "high",
            "evidence": "", "conflict": False, "note": "",
        }]}
        fake_llm.set(lambda **kw: json.dumps(findings, ensure_ascii=False))
        r = asyncio.run(review_report(
            _run(takeaways=[{"text": "行业前景良好"}]), cfg=CFG, max_rounds=2
        ))
        assert r["status"] == "rework"
        assert any(f["dim"] == "semantic" for f in r["fatal"])