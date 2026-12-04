"""StageData 生成：把规划 / 大纲 / 检索结果映射到前端 StageData 结构。

前端 realApi.ts 的 StageData：
  {companies, dims, subtasks:[{question,company,dim,status}],
   sources:[{title,url}], claims:[{text,strength}], claims_count, coverage}

前端 dialog.ts 的 renderStageOutput：
  - subtasks/companies 有内容 → 渲染 planHtml（阶段 0 计划卡片）
  - sources 有内容 → 渲染 sourcesHtml（阶段 1 来源卡片）
  - claims 有内容 → 渲染 claimsHtml（阶段 2 结论卡片）

注意：coverage 只在真正产出核查结论时才有意义，当前流水线尚未做事实核查，
因此这里不再下发占位 coverage（避免前端出现「覆盖度 10% / 已核查结论 0 条」的假数据）。
"""
from typing import Any, Optional

# 默认调研维度（LLM 规划失败时的兜底）
DEFAULT_DIMS = [
    "市场现状与规模",
    "主要参与者与竞争格局",
    "技术趋势与驱动力",
    "风险与机会",
]


def build_plan_stage_data(
    plan: Optional[dict[str, Any]] = None,
    memory: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """阶段 0 (align/规划) 的 StageData：HITL 审核用的调研规划。

    memory：跨会话调研记忆命中摘要（reuse/stale/sections/claims），命中时随规划卡下发，
    供前端展示「已复用历史调研」以便用户感知增量续研。
    """
    plan = plan or {}
    dims = [str(d).strip() for d in (plan.get("dims") or []) if str(d).strip()]
    subtasks = [str(s).strip() for s in (plan.get("subtasks") or []) if str(s).strip()]
    return {
        "kind": "plan",
        "companies": [],
        "dims": dims or list(DEFAULT_DIMS),
        "subtasks": [
            {"question": s, "company": "", "dim": "", "status": "pending"} for s in subtasks
        ],
        "sources": [],
        "claims": [],
        "claims_count": 0,
        "memory": memory,
    }


def build_outline_stage_data(
    outline: Optional[list[str]] = None,
    memory: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """阶段 2 (synthesize) 的 StageData：HITL 审核用的报告大纲（章节列表）。

    memory：跨会话调研记忆命中摘要，命中时随大纲卡下发，供前端展示
    「参考历史优质报告结构，结合新资料重新整理」以便用户感知增量续研。
    """
    sections = [str(s).strip() for s in (outline or []) if str(s).strip()]
    return {
        "kind": "outline",
        "companies": [],
        "dims": sections,
        "subtasks": [
            {"question": s, "company": "", "dim": "", "status": "pending"} for s in sections
        ],
        "sources": [],
        "claims": [],
        "claims_count": 0,
        "memory": memory,
    }


def build_align_stage_data(
    query: str,
    outline: str,
    sources: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """兼容旧调用：阶段 0 的 StageData（无结构化规划时使用默认维度）。"""
    src_list = sources or []
    subtasks = [
        {"question": dim, "company": "", "dim": dim, "status": "pending"}
        for dim in DEFAULT_DIMS
    ]
    return {
        "companies": [],
        "dims": list(DEFAULT_DIMS),
        "subtasks": subtasks,
        "sources": [
            {"title": s.get("title", s.get("raw_url", "")), "url": s.get("url", "")}
            for s in src_list
        ],
        "claims": [],
        "claims_count": len(src_list),
    }


def build_collect_stage_data(
    sources: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """阶段 1 (collect/检索) 的 StageData：完整来源列表。"""
    src_list = sources or []
    return {
        "sources": [
            {"title": s.get("title", s.get("raw_url", "")), "url": s.get("url", "")}
            for s in src_list
        ],
        "claims_count": len(src_list),
    }