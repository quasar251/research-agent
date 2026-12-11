"""Source Triage / Grading skill —— 阶段二（检索抓取）的审查环节。

在检索结果汇总后、进入报告撰写前，对每一条来源做准入与分级审查（三档）：
- 1 级 权威可信（一手记录 + 严谨二手）→ accept（进入证据池，事实与核心数据依据）
- 2 级 参考辅助（主流媒体/券商研报/署名观点）→ accept（交叉验证后使用，观点须归因）
- 3 级 低质拒收（百科/文库/内容农场）→ reject（拒收，不进入证据池）

底层规则实现位于 stages/quality_guards.py（grade_source / grade_sources），
本 skill 以面向对象接口暴露，与其余 skills（curator / researcher 等）保持一致，
供阶段流水线在阶段二末尾统一调用。
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from ..stages.quality_guards import grade_sources

logger = logging.getLogger(__name__)

GRADE_LABEL = {
    "1": "1 级 权威可信",
    "2": "2 级 参考辅助",
    "3": "3 级 低质拒收",
    # 历史兼容：旧来源可能仍带 P1–P5，归并到三档展示
    "P1": "1 级 权威可信",
    "P2": "1 级 权威可信",
    "P3": "2 级 参考辅助",
    "P4": "2 级 参考辅助",
    "P5": "3 级 低质拒收",
}


class SourceTriageSkill:
    """阶段二审查：对检索来源做准入与分级。

    Attributes:
        researcher: 可选的父 Researcher 实例；无父实例时也可独立使用。
    """

    def __init__(self, researcher: Any = None):
        self.researcher = researcher

    def review(
        self,
        sources: list[dict[str, Any]],
        on_progress: Optional[callable] = None,
    ) -> dict[str, Any]:
        """审查一批来源：分级并给出准入决策。

        Args:
            sources: 检索返回的来源列表（含 url / title 等字段）。
            on_progress: 可选里程碑回调，接收 {"task","index","total"}，用于前端审查进度。

        Returns:
            {
              "kept": [...],              # 进入证据池的来源（已附加 grade 等字段）
              "rejected": [...],          # 被拒收的来源
              "reviewed": int,            # 审查来源总数
              "counts": {"1": n, "2": n, "3": n, ...},  # 各等级数量（含旧 P 键兼容）
              "ok": bool,                 # 是否至少有 1/2 级入池来源
            }
        """
        total = len([s for s in (sources or []) if isinstance(s, dict)])

        def step(task: str, index: int) -> None:
            if on_progress is None:
                return
            try:
                on_progress({"task": task, "index": index, "total": 2})
            except Exception:
                pass

        step("triaging_sources", 1)
        kept, rejected = grade_sources(sources or [])

        counts: dict[str, int] = {k: 0 for k in GRADE_LABEL}
        for s in [*kept, *rejected]:
            grade = str(s.get("grade") or "")
            if grade in counts:
                counts[grade] += 1
        step("triaging_priority", 2)

        trusted = (
            counts.get("1", 0) + counts.get("2", 0)
            + counts.get("P1", 0) + counts.get("P2", 0)
            + counts.get("P3", 0) + counts.get("P4", 0)
        )
        logger.debug(
            "source triage: %d reviewed, %d kept, %d rejected, trusted=%d",
            total, len(kept), len(rejected), trusted,
        )
        return {
            "kept": kept,
            "rejected": rejected,
            "reviewed": total,
            "counts": counts,
            "ok": trusted > 0,
        }