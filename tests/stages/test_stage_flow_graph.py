"""阶段状态机等价性测试：LangGraph 图执行 == 手写 while 循环。

步骤 1 的验收要求（docs/orchestration-optimization.md §6）：
图只做路由、阶段逻辑在 flow.py，两个执行器必须逐阶段走出同一条路径。

覆盖三类此前 review 指出的易丢失语义：
  1. 三分支审查路由（通过 / 回流补检索 / 自动返工）；
  2. 三重硬刹车（墙钟 → 有报告进审批态、无报告进 failed；步数 → loop_guard）；
  3. 记忆闸门（通过沉淀、未通过撤回）——由 step_review 承载，
     此处验证它被图与循环等同地调用到。
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from backend.stages import flow
from backend.stages.flow import StageContext, StepResult, run_loop, run_stage_step


class FakeStore:
    """最小 store：只实现阶段机用到的读写。"""

    def __init__(self, run: dict[str, Any] | None = None):
        self.run = dict(run or {})
        self.updates: list[dict[str, Any]] = []
        self.artifacts: list[tuple] = []
        self.deleted_memory: list[str] = []

    def get(self, run_id: str) -> dict[str, Any]:
        return self.run

    def update(self, run_id: str, **kwargs: Any) -> None:
        self.run.update(kwargs)
        self.updates.append(kwargs)

    def register_artifact(self, *args: Any, **kwargs: Any) -> None:
        self.artifacts.append((args, kwargs))

    def record_collect_done(self, *args: Any, **kwargs: Any) -> None:
        return None

    def record_sources(self, *args: Any, **kwargs: Any) -> None:
        return None

    def record_stage_detail(self, *args: Any, **kwargs: Any) -> None:
        return None

    def update_stage_seconds(self, *args: Any, **kwargs: Any) -> None:
        return None

    def delete_memory(self, fingerprint: str) -> bool:
        self.deleted_memory.append(fingerprint)
        return True

    def record_progress(self, *args: Any, **kwargs: Any) -> None:
        return None


def _make_ctx(store: FakeStore, events: list[str]) -> StageContext:
    async def put(event: str) -> None:
        events.append(event)

    async def on_progress(stage: str) -> None:
        events.append(f"progress:{stage}")

    async def emit_progress(detail: dict) -> None:
        events.append(f"detail:{detail.get('kind')}")

    return StageContext(
        store=store,
        run_id="run-1",
        put=put,
        on_progress=on_progress,
        emit_progress=emit_progress,
    )


def _patch_steps(monkeypatch: pytest.MonkeyPatch, plan: dict[str, StepResult]) -> list[str]:
    """把每个阶段动作替换成「记录调用 + 按 plan 返回路由」。"""
    calls: list[str] = []

    def _make(stage: str):
        async def _step(ctx: StageContext) -> StepResult:
            calls.append(stage)
            return plan[stage]

        return _step

    for stage in ("plan", "research", "research_gap", "outline", "report", "review"):
        monkeypatch.setitem(flow._STEP_DISPATCH, stage, _make(stage))
    return calls


# ── 1. 路由等价 ──────────────────────────────────────────────────────────


REVIEW_CASES = {
    "approve_then_done": {
        "plan": StepResult(stop=True),  # 停在审批点
    },
    "gap_branch": {
        # 审查 → 回流补检索 → 回 report 重写 → 再审查通过
        "plan": StepResult(next_stage="research"),
        "research": StepResult(next_stage="report"),
        "report": StepResult(next_stage="review"),
        "review": StepResult(next_stage="research_gap"),
        "research_gap": StepResult(next_stage="report"),
    },
    "rework_branch": {
        "plan": StepResult(next_stage="research"),
        "research": StepResult(next_stage="outline"),
        "outline": StepResult(next_stage="report"),
        "report": StepResult(next_stage="review"),
        "review": StepResult(next_stage="report"),
    },
}


@pytest.mark.parametrize("case", ["gap_branch", "rework_branch"])
def test_graph_and_loop_share_same_stage_path(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """同一份路由下，图执行与手写循环走过完全一致的阶段序列。

    review 只放行一次自动返工/补检索，第二次审查收敛（与 MAX_REVIEW_ROUNDS=1 一致），
    否则两边都会无限循环。
    """
    plan = REVIEW_CASES[case]

    def _install(calls: list[str]) -> None:
        """安装打桩动作：记录调用序列，review 第二次即收敛。"""
        review_seen = {"n": 0}

        def _make(stage: str):
            async def _step(ctx: StageContext) -> StepResult:
                calls.append(stage)
                if stage == "review":
                    review_seen["n"] += 1
                    if review_seen["n"] > 1:
                        return StepResult(stop=True)
                return plan[stage]

            return _step

        for stage in ("plan", "research", "research_gap", "outline", "report", "review"):
            monkeypatch.setitem(flow._STEP_DISPATCH, stage, _make(stage))

    # 循环路径
    loop_calls: list[str] = []
    _install(loop_calls)
    asyncio.run(run_loop(_make_ctx(FakeStore({"stage": "plan"}), [])))

    # 图路径
    graph_calls: list[str] = []
    _install(graph_calls)

    from backend.stages.graph import build_state_graph

    async def _drive() -> None:
        ctx = _make_ctx(FakeStore({"stage": "plan"}), [])
        await build_state_graph().ainvoke(
            {"stage": "plan"},
            config={"configurable": {"stage_context": ctx}, "recursion_limit": 32},
        )

    asyncio.run(_drive())

    assert loop_calls == graph_calls, (
        f"图与循环阶段序列不一致：loop={loop_calls} graph={graph_calls}"
    )


def test_graph_can_start_from_non_plan_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    """审批恢复后 run.stage 指向 report/review，图必须从该阶段起跑而非重跑 plan。"""
    calls = _patch_steps(
        monkeypatch,
        {
            "plan": StepResult(stop=True),
            "research": StepResult(stop=True),
            "research_gap": StepResult(stop=True),
            "outline": StepResult(stop=True),
            "report": StepResult(next_stage="review"),
            "review": StepResult(stop=True),
        },
    )
    store = FakeStore({"stage": "report"})
    ctx = _make_ctx(store, [])

    from backend.stages.graph import build_state_graph

    app = build_state_graph()
    asyncio.run(
        app.ainvoke(
            {"stage": "report"},
            config={"configurable": {"stage_context": ctx}, "recursion_limit": 16},
        )
    )
    assert calls == ["report", "review"]


# ── 2. 三重硬刹车 ────────────────────────────────────────────────────────


def test_wall_clock_with_report_goes_to_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    """有报告时超时 → 停在审批态交付部分结果，不判死。"""
    # 用负阈值表示「必然超时」：Windows 上 time.monotonic 精度只有毫秒级，
    # 置 0 时刚启动的运行可能仍判定为未超时，测试会偶发失败。
    monkeypatch.setattr(flow, "RUN_WALL_CLOCK_SECONDS", -1)
    store = FakeStore({"stage": "report", "report": {"sections": []}})
    events: list[str] = []
    ctx = _make_ctx(store, events)

    result = asyncio.run(run_stage_step(ctx, "report"))

    assert result.stop is True
    assert store.run["status"] == "waiting_approval"
    assert store.run["awaiting"] == "done"
    assert store.run["partial"] is True
    assert any(d["code"] == "wall_clock_timeout" for d in store.run["degradations"])


def test_wall_clock_without_report_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """无报告时超时 → failed，不产出假成功。"""
    monkeypatch.setattr(flow, "RUN_WALL_CLOCK_SECONDS", -1)
    store = FakeStore({"stage": "research"})
    ctx = _make_ctx(store, [])

    result = asyncio.run(run_stage_step(ctx, "research"))

    assert result.stop is True
    assert store.run["status"] == "failed"
    assert store.run["error"]


def test_step_budget_triggers_loop_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """跨阶段步数超限 → loop_guard 收敛。"""
    monkeypatch.setattr(flow, "RUN_MAX_STAGE_STEPS", 1)
    store = FakeStore({"stage": "review", "report": {"sections": []}})
    ctx = _make_ctx(store, [])
    ctx.steps = 5

    result = asyncio.run(run_stage_step(ctx, "review"))

    assert result.stop is True
    assert any(d["code"] == "loop_guard" for d in store.run["degradations"])


def test_token_budget_triggers_convergence(monkeypatch: pytest.MonkeyPatch) -> None:
    """token 预算超限同样收敛（有报告 → 审批态）。"""
    monkeypatch.setattr(flow, "RUN_TOKEN_LIMIT", 10)
    store = FakeStore(
        {"stage": "report", "report": {"sections": []}, "tokens_used": 100}
    )
    ctx = _make_ctx(store, [])

    result = asyncio.run(run_stage_step(ctx, "report"))

    assert result.stop is True
    assert any(
        d["code"] == "token_budget_exceeded" for d in store.run["degradations"]
    )


# ── 3. 未知阶段兜底 ──────────────────────────────────────────────────────


def test_unknown_stage_converges_to_done() -> None:
    """未知阶段：先过刹车检查，再按原实现收敛为 completed。"""
    store = FakeStore({"stage": "nope"})
    events: list[str] = []
    ctx = _make_ctx(store, events)

    result = asyncio.run(run_stage_step(ctx, "nope"))

    assert result.stop is True
    assert store.run["status"] == "completed"
    assert store.run["stage"] == "done"
    assert events  # done_event 已推送


# ── 4. worker 入口两条执行器都能跑通 ─────────────────────────────────────


def _install_terminating_steps(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """report → review → done 的最小闭环，记录调用序列。"""
    calls: list[str] = []

    async def _report(ctx: StageContext) -> StepResult:
        calls.append("report")
        ctx.store.update(ctx.run_id, stage="review")
        return StepResult(next_stage="review")

    async def _review(ctx: StageContext) -> StepResult:
        calls.append("review")
        ctx.store.update(ctx.run_id, stage="done", status="completed")
        return StepResult(stop=True)

    monkeypatch.setitem(flow._STEP_DISPATCH, "report", _report)
    monkeypatch.setitem(flow._STEP_DISPATCH, "review", _review)
    return calls


@pytest.mark.parametrize("use_graph", [True, False])
def test_worker_entry_runs_both_executors(
    monkeypatch: pytest.MonkeyPatch, use_graph: bool
) -> None:
    """`_run_worker` 在图执行器与回退循环下都跑通，并清理 _runners 注册表。"""
    from backend.api import sse

    calls = _install_terminating_steps(monkeypatch)
    monkeypatch.setenv("USE_LANGGRAPH_GRAPH", "1" if use_graph else "0")
    store = FakeStore({"stage": "report"})

    asyncio.run(sse._run_worker("run-x", store, None))

    assert calls == ["report", "review"]
    assert store.run["stage"] == "done"
    assert store.run["status"] == "completed"
    assert "run-x" not in sse._runners