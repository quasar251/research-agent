"""LangGraph 编排图：把阶段状态机编译成一张 StateGraph。

设计（docs/orchestration-optimization.md §3）：
  - 每个阶段是一个节点，节点体统一调用 `backend/stages/flow.py` 的动作函数，
    与旧的手写 while 循环共用同一份实现，避免两套逻辑漂移；
  - 图只负责「选区与路由」，不承载业务逻辑：状态机语义（三重硬刹车、
    三分支审查路由、HITL 停点、记忆闸门）在 flow.py 里，两个执行器完全等价；
  - 审批点在图内表现为节点返回 stop，图执行结束并把 run 落在
    `status=waiting_approval`；用户确认后由新的图执行从持久化 stage 继续。

当前图是线性骨架（步骤 1）：并行 Send 分发与 interrupt/checkpoint 属于
后续步骤（2/4），本步骤只保证「图执行 == 旧循环执行」的等价性。
"""
from __future__ import annotations

import os
from typing import Any, Optional, TypedDict

from .flow import StepResult, StageContext, run_stage_step

try:  # 仅用于节点签名标注（langgraph 按注解名判断 config 参数）
    from langchain_core.runnables import RunnableConfig
except Exception:  # pragma: no cover - 缺依赖时退回 Any，功能不受影响
    RunnableConfig = Any  # type: ignore[assignment,misc]

# 总开关：置 0 回退旧的手写循环（backend/api/sse.py::_run_worker）
USE_LANGGRAPH_GRAPH_DEFAULT = os.environ.get("USE_LANGGRAPH_GRAPH", "1") != "0"


def use_langgraph_graph() -> bool:
    """运行时读取开关（便于测试内 monkeypatch / 环境切换）。"""
    return os.environ.get("USE_LANGGRAPH_GRAPH", "1") != "0"


# 图内节点名与 stage 同名，路由即「下一步 stage」，无隐式映射
_STAGES = ("plan", "research", "research_gap", "outline", "report", "review")


class StageState(TypedDict, total=False):
    """图状态：只有一个字段。

    真正的运行态在 SQLite（store），与旧循环读 `run["stage"]` 的口径一致，
    不引入第二套状态真源（checkpoint 化留待步骤 4）。
    """

    stage: str


def build_state_graph():
    """构建阶段状态机图（惰性导入 langgraph，避免拖慢后端启动）。"""
    from langgraph.graph import END, START, StateGraph

    def _make_node(stage_name: str):
        async def _node(state: StageState, config: Optional[RunnableConfig] = None) -> dict:
            runtime = (config or {}).get("configurable", {}) or {}
            ctx: StageContext = runtime["stage_context"]
            result: StepResult = await run_stage_step(ctx, stage_name)
            if result.stop:
                return {"stage": "__stop__"}
            return {"stage": result.next_stage or "__stop__"}

        return _node

    graph = StateGraph(StageState)
    for name in _STAGES:
        graph.add_node(name, _make_node(name))

    def _route(state: StageState) -> str:
        stage = state.get("stage") or "__stop__"
        if stage in _STAGES:
            return stage
        return END

    # 起点按 state.stage 路由：审批恢复后 run.stage 可能指向 report / review 等，
    # 不能固定从 plan 开始（否则断点续跑会重跑已完成的阶段）。
    graph.add_conditional_edges(
        START, _route, {**{s: s for s in _STAGES}, END: END}
    )

    # 每条边都用条件路由：stop / 未知阶段 → END，其余进对应阶段节点
    for name in _STAGES:
        graph.add_conditional_edges(
            name,
            _route,
            {**{s: s for s in _STAGES}, END: END},
        )

    return graph.compile()


async def run_graph(ctx: StageContext) -> StepResult:
    """按 run.stage 执行图，直到停下（审批点 / done / 硬刹车）。

    与旧循环的行为对齐：
      - 起始阶段取 store 里的 `run["stage"]`（默认 plan）；
      - 每次节点决策后又以节点返回值推进，等价于旧循环的 `continue`；
      - 图执行异常同样上抛，由调用方统一落 failed 并脱敏。
    """
    app = build_state_graph()
    store, run_id = ctx.store, ctx.run_id
    run = store.get(run_id) or {}
    start_stage = str(run.get("stage") or "plan")

    final = await app.ainvoke(
        {"stage": start_stage},
        config={
            "configurable": {"stage_context": ctx},
            # 防死循环：review↔report↔research_gap 互踢的图级兜底，
            # 与 flow.check_hard_brakes 的步数上限互补（二者任一触发即收敛）
            "recursion_limit": 64,
        },
    )
    stage = str((final or {}).get("stage") or "__stop__")
    stopped = stage == "__stop__" or stage not in _STAGES
    return StepResult(next_stage=None if stopped else stage, stop=stopped)