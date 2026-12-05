"""Report Reviewer skill —— 阶段三（生成报告）的审查环节。

在报告生成后、交付前做独立审查（机械层 + 语义层）：
- 机械层：引用校验 / 参考资料格式 / 数值主张 / 结构完整性 / 图表有效性；
- 语义层：独立 LLM pass，唱反调核验承重主张是否真被检索证据支撑；
- 判定：fatal（必须返工）/ fixable（仅标注），并输出返工反馈与证据缺口。

底层实现位于 stages/reviewer.py，本 skill 以面向对象接口暴露，
与其他 skills 的组织方式一致，供阶段流水线在阶段三末尾统一调用。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from ..stages import reviewer as _reviewer

logger = logging.getLogger(__name__)


class ReportReviewerSkill:
    """阶段三审查：交付前对报告做机械层 + 语义层审查。

    Attributes:
        researcher: 可选的父 Researcher 实例；无父实例时，review() 需显式传入 cfg。
    """

    def __init__(self, researcher: Any = None):
        self.researcher = researcher

    async def review(
        self,
        run: dict[str, Any],
        *,
        cfg: Any = None,
        max_rounds: int = 2,
        on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> dict[str, Any]:
        """审查一份已完成的报告（任何异常都降级，不抛错）。

        Args:
            run: 会话记录，需含 report / sources。
            cfg: Config；缺省时从 researcher 取，再缺省则自动 get_cfg()。
            max_rounds: 最大返工轮次。
            on_progress: 审查里程碑回调（同步）。

        Returns:
            review_report 的统一结果 dict。
        """
        if cfg is None and self.researcher is not None:
            cfg = getattr(self.researcher, "cfg", None)
        return await _reviewer.review_report(
            run, cfg=cfg, max_rounds=max_rounds, on_progress=on_progress
        )

    @staticmethod
    def embed(report: dict[str, Any], review: dict[str, Any]) -> dict[str, Any]:
        """把审查摘要嵌进 report.structure.review，返回 report 浅拷贝。"""
        return _reviewer.embed_review(report, review)

    @staticmethod
    def compact(review: dict[str, Any]) -> dict[str, Any]:
        """审查摘要子集（前端体检条消费）。"""
        return _reviewer.compact_for_frontend(review)

    @staticmethod
    def evidence_gaps(review: dict[str, Any], context: str) -> list[dict[str, Any]]:
        """提取证据缺口子任务清单（回流式重检索的定向目标）。"""
        return _reviewer.extract_evidence_gaps(review, context)