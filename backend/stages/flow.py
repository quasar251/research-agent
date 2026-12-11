"""阶段动作层：HITL 状态机每一步的单一真源。

本模块把原先内联在 `backend/api/sse.py::_run_worker` while 循环里的
6 个阶段分支（plan / research / research_gap / outline / report / review）
抽成独立的 `run_stage_step` 与服务上下文 `StageContext`。

抽取目的（docs/orchestration-optimization.md 步骤 1）：
  - 旧的手写 while 循环（`sse.py::_run_worker`）与新的 LangGraph 图
    （`backend/stages/graph.py`）共用同一份阶段实现，避免两套逻辑漂移；
  - 阶段分支逐行照搬原实现（含注释与降级语义），保证行为等价：
    * 三重硬刹车（墙钟 / token 预算 / 跨阶段步数）；
    * 审查后三分支路由（通过交付 / 回流补检索 / 自动返工）；
    * 记忆闸门（通过沉淀、未通过撤回同主题记忆）；
    * HITL 两级审批停在 `status=waiting_approval` 并退出 worker。

约定：动作只负责「执行当前阶段 + 落盘状态」，不决定下一次谁被调用；
下一步由调用方（循环或图的 route）依据返回的 `StepResult` 决定。
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .event_emitter import (
    approval_event,
    done_event,
    error_event,
    progress_event,
    stage_event,
)
from .runner import (
    load_context,
    merge_context,
    merge_sources,
    run_stage_gap_refetch,
    run_stage_memory_reuse,
    run_stage_outline,
    run_stage_plan,
    run_stage_report,
    run_stage_research,
)
from .stage_splitter import build_outline_stage_data, build_plan_stage_data

# 报告审查最大返工轮次：超过则交付当前版本（防死循环）。
# 每轮返工 = 重写整篇 + 再审查，成本极高；1 轮即可修掉主要致命问题，避免拖长总时长。
MAX_REVIEW_ROUNDS = 1

# 回流式重检索最大轮次：审查发现「证据不足」后，定向补检索的轮次上限（独立于审查轮次）
MAX_GAP_ROUNDS = 1

# 触发回流的最小承重缺口数：少于该值直接改写（删主张 / 标推测），补检索不划算
GAP_TRIGGER_MIN = 1

# 任务级硬刹车（docs/fallback.md §3.5）：墙钟超时与 token 预算，防止任务无限拖长。
RUN_WALL_CLOCK_SECONDS = int(os.environ.get("RESEARCH_WALL_CLOCK_SECONDS", "1800"))
RUN_TOKEN_LIMIT = int(os.environ.get("RESEARCH_TOKEN_LIMIT", "300000"))
RUN_MAX_STAGE_STEPS = int(os.environ.get("RESEARCH_MAX_STAGE_STEPS", "40"))

# 单阶段累计耗时的字段名：写入 progress.stage_seconds[stage]，
# 供在线实时计时（前端直接显示）与断点续跑恢复共用同一口径。
_STAGE_TIMING_FIELD = {"align": "align", "collect": "collect", "synthesize": "synthesize"}

# 内部阶段 → 前端展示阶段（恢复订阅首帧要落在保存阶段，不能固定发 collect）
STAGE_TO_DISPLAY = {
    "plan": "align",
    "research": "collect",
    "research_gap": "collect",
    "outline": "synthesize",
    "report": "synthesize",
    "review": "synthesize",
    "done": "synthesize",
}


@dataclass
class StepResult:
    """单步执行结果：交给调用方决定后续走向。

    stop=True 表示「本次 worker 立刻结束」（审批点 / done / 任务级刹车），
    否则 next_stage 为下一阶段名。
    """

    next_stage: Optional[str] = None
    stop: bool = False


@dataclass
class StageContext:
    """一次 worker 运行的外部依赖与事件通道。

    put / on_progress / emit_progress 由调用方注入：
      - 旧循环注入「推 SSE 队列 + 落盘」的组合；
      - 图执行器注入同样的组合，保证事件契约一致。
    started 为 worker 启动的 monotonic 时间戳，三重硬刹车的墙钟基准。
    """

    store: Any
    run_id: str
    put: Callable[[str], Awaitable[None]]
    on_progress: Callable[[str], Awaitable[None]]
    emit_progress: Callable[[dict], Awaitable[None]]
    started: float = field(default_factory=time.monotonic)
    steps: int = 0


# ── 计时 / 反馈工具（自 sse.py 原样迁移）─────────────────────────────────


def merge_stage_seconds(run: dict, new: Optional[dict] = None) -> dict:
    """合并阶段耗时：align（规划）与 synthesize（撰写）取最新值，
    collect（检索）为跨多轮的累计耗时（主检索 + 定向补检索），必须累加，
    否则补检索那轮的耗时会被新值覆盖掉，阶段二计时再次错乱。"""
    merged = dict(run.get("stage_seconds") or {})
    for key, value in (new or {}).items():
        seconds = round(float(value or 0.0), 1)
        if key == "collect":
            merged[key] = round(float(merged.get(key) or 0.0) + seconds, 1)
        else:
            merged[key] = seconds
    return merged


def store_stage_seconds(store: Any, run_id: str, stage: str, seconds: float) -> None:
    """把单阶段累计耗时写进 progress.stage_seconds[stage]（实时落盘，刷新后可恢复）。"""
    field_name = _STAGE_TIMING_FIELD.get(stage)
    if not field_name or seconds <= 0:
        return
    store.update_stage_seconds(run_id, field_name, round(float(seconds), 1))


def store_progress(store: Any, run_id: str, detail: dict) -> None:
    """把检索 / 审查里程碑落到 progress（history + 当前阶段 detail）。

    两种 sink 共用：SSE 在线时由 emit_progress 推流，不在线时只落盘，
    保证「重新访问调研页面」能恢复阶段二的逐项打勾与阶段三的审查过程。
    """
    kind = str(detail.get("kind") or "")
    if kind == "subquery_done":
        store.record_collect_done(
            run_id, detail.get("query") or "", detail.get("summary") or ""
        )
        srcs = detail.get("sources") or []
        if srcs:
            store.record_sources(run_id, srcs)
    elif kind == "review":
        text = str(detail.get("detail") or "").strip()
        if text:
            store.record_stage_detail(run_id, "review", text)
    elif kind == "collect_timing":
        store_stage_seconds(store, run_id, "collect", detail.get("seconds") or 0.0)


def accumulated_feedback(run: dict, stage: str) -> str:
    """汇总某阶段历次打回（retry）的用户反馈，按轮次编号累积返回。

    单条 plan_feedback / outline_feedback 是「覆盖写」，多轮反馈会丢失前几轮意见；
    这里以 hitl_events（append 式、完整保留）为权威源，把该阶段所有 retry 反馈
    按时间顺序拼接，保证多轮修改意见都被 LLM 看到，避免「上下文没保持」。
    """
    events = run.get("hitl_events") or []
    rounds: list[str] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        if str(ev.get("stage") or "") != stage:
            continue
        if str(ev.get("action") or "") != "retry":
            continue
        fb = str(ev.get("feedback") or "").strip()
        if fb:
            rounds.append(fb)
    # 兜底：hitl_events 缺失时退回单条字段（兼容历史数据）
    if not rounds:
        key = "plan_feedback" if stage == "plan" else "outline_feedback"
        single = str(run.get(key) or "").strip()
        if single:
            rounds.append(single)
    if len(rounds) == 1:
        return rounds[0]
    if not rounds:
        return ""
    # 多轮：按轮次编号，标注「优先级最高的最新意见在最后」
    numbered = "\n".join(f"第{i}轮意见：{fb}" for i, fb in enumerate(rounds, start=1))
    return (
        f"用户已提出多轮修改意见（需全部满足，越靠后越优先）：\n{numbered}\n"
    )


# ── 三重硬刹车 ───────────────────────────────────────────────────────────


async def check_hard_brakes(ctx: StageContext, stage: str) -> Optional[StepResult]:
    """任务级硬刹车（docs/fallback.md §3.5）。

    1) 墙钟：从 worker 启动计时，超时即收敛（有报告→可操作审批态，无报告→失败）
    2) token 预算：run.tokens_used 由上游埋点；未埋点则等价于不限
    3) 跨阶段总步数：审查↔返工↔补检索互踢时兜底，防止无限循环

    返回 None 表示未触发，可继续执行当前阶段；否则返回终止用的 StepResult。
    """
    store, run_id = ctx.store, ctx.run_id
    run = store.get(run_id) or {}
    ctx.steps += 1
    wall_exceeded = (
        stage != "done" and (time.monotonic() - ctx.started) > RUN_WALL_CLOCK_SECONDS
    )
    token_exceeded = (
        stage != "done"
        and int(run.get("tokens_used") or 0) > int(run.get("token_limit") or RUN_TOKEN_LIMIT)
    )
    steps_exceeded = ctx.steps > RUN_MAX_STAGE_STEPS and stage != "done"

    if not (wall_exceeded or token_exceeded or steps_exceeded):
        return None

    code = (
        "wall_clock_timeout" if wall_exceeded
        else "token_budget_exceeded" if token_exceeded
        else "loop_guard"
    )
    degradations = list(run.get("degradations") or [])
    degradations.append({
        "code": code,
        "stage": stage,
        "detail": (
            "任务超时，已收敛交付"
            if wall_exceeded
            else "token 预算超限，已收敛交付"
            if token_exceeded
            else "阶段步数超限，强制收敛"
        ),
    })
    has_report = bool(run.get("report"))
    if has_report:
        # 有报告 → 停到审批态（可操作：接受/续跑/放弃），不判死
        store.update(
            run_id,
            status="waiting_approval",
            awaiting="done",
            degradations=degradations,
            partial=True,
            note="达到上限，已交付部分结果，待人工处置",
        )
        await ctx.put(done_event(degraded=True, partial=True, hint="达到上限，交付部分结果"))
    else:
        store.update(
            run_id,
            status="failed",
            degradations=degradations,
            partial=True,
            error="任务超时或预算耗尽，未产出报告",
            note="无可用产物，任务终止",
        )
        await ctx.put(error_event("任务超时或预算耗尽，请稍后重试"))
    return StepResult(stop=True)


# ── 各阶段动作 ───────────────────────────────────────────────────────────


async def step_plan(ctx: StageContext) -> StepResult:
    """规划：LLM 生成调研规划 → 停在审批点，等用户确认。"""
    store, run_id = ctx.store, ctx.run_id
    run = store.get(run_id) or {}
    query = run.get("intent", "")
    depth = run.get("depth", "simple")
    model = run.get("model", "flash")
    stage_started = time.monotonic()

    # 跨会话调研记忆：同主题已验收运行先召回，增量续研（跳过已完结维度）
    from .memory import incremental_view, memory_prompt_block, recall_memory

    memory = recall_memory(query, store)
    mem_view = incremental_view(memory)
    memory_summary = None
    if mem_view.get("hit"):
        sections = mem_view.get("sections") or []
        reuse_sources = mem_view.get("reuse_sources") or []
        stale_sources = mem_view.get("stale_sources") or []
        memory_summary = {
            "topic": str((memory or {}).get("topic") or ""),
            "updated_at": str((memory or {}).get("updated_at") or ""),
            "reuse": len(reuse_sources),
            "stale": len(stale_sources),
            "sections": len(sections),
            "claims": len(mem_view.get("claims") or []),
            # 明细：让用户看清具体复用了哪些章节标题 / 哪些可沿用来源 / 哪些待复核
            "section_titles": [
                str(s.get("title") or "").strip()
                for s in sections
                if isinstance(s, dict) and str(s.get("title") or "").strip()
            ],
            "reuse_sources": [
                {
                    "title": str(s.get("title") or "").strip(),
                    "url": str(s.get("url") or "").strip(),
                    "grade": str(s.get("grade") or "").strip(),
                    "published_at": str(s.get("published_at") or "").strip(),
                }
                for s in reuse_sources
                if isinstance(s, dict)
            ],
            "stale_sources": [
                {
                    "title": str(s.get("title") or "").strip(),
                    "url": str(s.get("url") or "").strip(),
                    "grade": str(s.get("grade") or "").strip(),
                    "published_at": str(s.get("published_at") or "").strip(),
                }
                for s in stale_sources
                if isinstance(s, dict)
            ],
        }
    plan = await run_stage_plan(
        query,
        model,
        accumulated_feedback(run, "plan"),
        depth=depth,
        memory_block=memory_prompt_block(mem_view),
        # 首轮规划没有上一版可参照；仅打回重做时回传上一版做增量修订
        prev_plan=run.get("plan") if accumulated_feedback(run, "plan") else None,
    )
    plan_data = build_plan_stage_data(plan, memory=memory_summary)
    plan_seconds = round(time.monotonic() - ctx.started, 1)
    stage_seconds = dict(run.get("stage_seconds") or {})
    stage_seconds["align"] = plan_seconds
    store.update(
        run_id,
        stage="research",
        awaiting="plan",
        status="waiting_approval",
        stage_data=plan_data,
        plan=plan,
        memory=memory_summary,
        stage_seconds=stage_seconds,
        elapsed_seconds=round(
            (run.get("elapsed_seconds") or 0) + plan_seconds, 1
        ),
        note="调研规划生成完成，等待用户确认",
    )
    store.register_artifact(
        run_id,
        "plan",
        "plan",
        "plan",
        "plan",
        dims=len(plan_data.get("dims") or []),
        subtasks=len(plan_data.get("subtasks") or []),
    )
    await ctx.put(stage_event("align"))
    await ctx.put(approval_event("plan", plan_data, stage_seconds))
    return StepResult(stop=True)


async def step_research(ctx: StageContext) -> StepResult:
    """检索 + 大纲：按审核子任务并行检索，产出大纲后停在大纲审批点。"""
    store, run_id = ctx.store, ctx.run_id
    run = store.get(run_id) or {}
    query = run.get("intent", "")
    depth = run.get("depth", "simple")
    model = run.get("model", "flash")
    stage_started = time.monotonic()

    subtasks = (run.get("plan") or {}).get("subtasks") or []

    # 增量续研：沿用同主题记忆中时效内的来源，并入证据池、不再重复抓取
    from .memory import incremental_view, recall_memory

    mem_view = incremental_view(recall_memory(query, store))
    reused_sources: list[dict[str, Any]] = []
    if mem_view.get("hit") and mem_view.get("reuse_sources"):
        reuse = await run_stage_memory_reuse(
            query, mem_view.get("reuse_sources")
        )
        reused_sources = reuse.get("sources") or []

    result = await run_stage_research(
        query, model, depth, subtasks, ctx.on_progress, run_id,
        emit_progress=ctx.emit_progress,
    )

    merged_sources = merge_sources(reused_sources, result.get("sources") or [])

    # 检索完成 → 生成报告大纲 → 等待审核（两级 HITL 对所有 depth 统一生效）
    outline = await run_stage_outline(
        query,
        result.get("context", ""),
        model,
        accumulated_feedback(run, "outline"),
        depth,
    )
    outline_data = build_outline_stage_data(outline, memory=run.get("memory"))
    stage_seconds = merge_stage_seconds(run, result.get("stage_seconds"))
    degradations = list(run.get("degradations") or [])
    degradations.extend(result.get("degradations") or [])
    store.update(
        run_id,
        stage="report",
        awaiting="outline",
        status="waiting_approval",
        stage_data=outline_data,
        outline=outline,
        sources=merged_sources,
        costs=result.get("costs", 0.0),
        stage_seconds=stage_seconds,
        degradations=degradations,
        elapsed_seconds=round(
            (run.get("elapsed_seconds") or 0) + (time.monotonic() - stage_started), 1
        ),
        note="检索与大纲生成完成，等待用户确认",
    )
    store.register_artifact(
        run_id, "context", "context", "research",
        # 研究上下文存 SQLite 的 contexts 表
        f"contexts:{run_id}",
        chars=len(result.get("context") or ""),
    )
    store.register_artifact(
        run_id, "sources", "sources", "research", "sources",
        count=len(merged_sources or []),
    )
    store.register_artifact(
        run_id, "outline", "outline", "outline", "outline",
        sections=len(outline or []),
    )
    await ctx.put(approval_event("outline", outline_data, stage_seconds))
    return StepResult(stop=True)


async def step_outline(ctx: StageContext) -> StepResult:
    """仅重新生成大纲（retry）：复用已有 context，不重复检索。"""
    store, run_id = ctx.store, ctx.run_id
    run = store.get(run_id) or {}
    query = run.get("intent", "")
    depth = run.get("depth", "simple")
    model = run.get("model", "flash")
    stage_started = time.monotonic()

    context = load_context(run_id)
    outline = await run_stage_outline(
        query, context, model, accumulated_feedback(run, "outline"), depth
    )
    outline_data = build_outline_stage_data(outline, memory=run.get("memory"))
    store.update(
        run_id,
        stage="report",
        awaiting="outline",
        status="waiting_approval",
        stage_data=outline_data,
        outline=outline,
        elapsed_seconds=round(
            (run.get("elapsed_seconds") or 0) + (time.monotonic() - stage_started), 1
        ),
        note="大纲按反馈重新生成，等待用户确认",
    )
    store.register_artifact(
        run_id, "outline", "outline", "outline", "outline",
        sections=len(outline or []),
    )
    await ctx.put(approval_event("outline", outline_data, run.get("stage_seconds")))
    return StepResult(stop=True)


async def step_research_gap(ctx: StageContext) -> StepResult:
    """回流式重检索：针对审查标记的「证据不足」承重主张定向补检索。

    结果追加进证据池后回到 report 重写（不重跑大纲，不改大纲结构）。
    """
    store, run_id = ctx.store, ctx.run_id
    run = store.get(run_id) or {}
    query = run.get("intent", "")
    depth = run.get("depth", "simple")
    model = run.get("model", "flash")
    stage_started = time.monotonic()

    await ctx.on_progress("collect")
    targets = run.get("gap_targets") or []
    subtasks = [str(t.get("task") or "").strip() for t in targets if isinstance(t, dict)]
    gap_queries = [
        [str(c) for c in (t.get("queries") or []) if str(c).strip()]
        if isinstance(t, dict) else []
        for t in targets
    ]
    if not subtasks:
        # 缺口目标丢失（异常恢复）：直接回 report，走纯改写路线
        store.update(
            run_id,
            stage="report",
            note="补检索缺口目标为空，直接返回改写",
        )
        return StepResult(next_stage="report")

    old_context = load_context(run_id)
    from .reviewer import _context_subtask_map
    from .runner import save_context as _save_context

    refetch = await run_stage_gap_refetch(
        query,
        subtasks,
        gap_queries,
        model,
        depth,
        ctx.on_progress,
        run_id,
        emit_progress=ctx.emit_progress,
        shared_urls=set(),
        shared_cache={},
        label_offset=len(_context_subtask_map(old_context)),
    )

    new_context = merge_context(old_context, refetch.get("context", ""))
    if refetch.get("context"):
        # 追加素材写回证据池（不覆盖原有分段）
        _save_context(run_id, new_context)

    merged_sources = merge_sources(
        run.get("sources") or [], refetch.get("sources") or []
    )
    merged_seconds = merge_stage_seconds(run, refetch.get("stage_seconds"))
    extra_cost = float(refetch.get("costs") or 0.0)
    store.update(
        run_id,
        stage="report",
        sources=merged_sources,
        costs=float(run.get("costs") or 0.0) + extra_cost,
        stage_seconds=merged_seconds,
        gap_rounds=int(run.get("gap_rounds") or 0) + 1,
        gap_targets=None,
        note=(
            f"定向补检索完成，新增 {len(refetch.get('sources') or [])} 条来源，"
            "回到报告重写"
        ),
    )
    store.register_artifact(
        run_id, "context", "context", "research_gap",
        f"contexts:{run_id}",
        chars=len(new_context),
    )
    store.register_artifact(
        run_id, "sources", "sources", "research_gap", "sources",
        count=len(merged_sources),
    )
    await ctx.emit_progress({
        "kind": "gap_refetch_done",
        "detail": (
            f"已针对 {len(subtasks)} 个子任务补充检索，"
            f"新增 {len(refetch.get('sources') or [])} 条来源"
        ),
    })
    return StepResult(next_stage="report")


async def step_report(ctx: StageContext) -> StepResult:
    """撰写：按审核大纲写完整报告，随后进入独立审查。"""
    store, run_id = ctx.store, ctx.run_id
    run = store.get(run_id) or {}
    query = run.get("intent", "")
    depth = run.get("depth", "simple")
    model = run.get("model", "flash")
    stage_started = time.monotonic()

    # 报告阶段一进入就推 synthesize：前端据此立即显示实时进度条，
    # 而不是等 run_stage_report 写完报告后才突然出现（显示 00:00）
    await ctx.on_progress("synthesize")
    context = load_context(run_id)
    report_result = await run_stage_report(
        query,
        model,
        depth,
        context=context,
        outline=run.get("outline"),
        sources=run.get("sources"),
        costs=run.get("costs", 0.0),
        stage_seconds=run.get("stage_seconds"),
        review_feedback=run.get("review_feedback") or "",
    )
    metrics = dict(report_result["metrics"])
    # run_stage_report 已以 run.stage_seconds 为基座累计出完整 stage_seconds
    # （collect/align 原样保留、synthesize 跨轮累加），此处直接采用；
    # 再调 merge_stage_seconds 会把 collect 二次累加（基座与增量同源）。
    metrics["elapsed_seconds"] = round(
        (run.get("elapsed_seconds") or 0) + (time.monotonic() - stage_started), 1
    )
    # 报告写完不直接 done：进入 review 阶段独立审查（致命则自动返工）
    report_degs = list(run.get("degradations") or [])
    report_degs.extend(report_result.get("degradations") or [])
    store.update(
        run_id,
        stage="review",
        report=report_result["report"],
        metrics=metrics,
        degradations=report_degs,
        note="报告撰写完成，进入审查",
    )
    report_payload = report_result["report"] or {}
    store.register_artifact(
        run_id, "report", "report", "report", "report",
        sections=len(report_payload.get("sections") or [])
        if isinstance(report_payload, dict) else 0,
    )
    store.register_artifact(
        run_id, "metrics", "metrics", "report", "metrics",
        cost=metrics.get("cost", 0.0),
    )
    # 报告正文先行交付：用户不必干等审查结果就能读到报告，
    # 审查进度随后以 review 事件实时推送（阶段三卡片内可见）。
    await ctx.emit_progress({
        "kind": "review",
        "detail": "报告撰写完成，正文已可预览。",
    })
    return StepResult(next_stage="review")


async def step_review(ctx: StageContext) -> StepResult:
    """审查 + 三分支路由：通过交付 / 回流补检索 / 自动返工。"""
    store, run_id = ctx.store, ctx.run_id
    run = store.get(run_id) or {}

    from ..skills.report_reviewer import ReportReviewerSkill

    reviewer_skill = ReportReviewerSkill()

    # 复用 synthesize 卡片显示审查进行中（前端不新增阶段卡片）
    await ctx.on_progress("synthesize")
    run = store.get(run_id) or {}
    rounds = int(run.get("review_rounds") or 0) + 1
    exceeded = rounds > MAX_REVIEW_ROUNDS
    await ctx.emit_progress({
        "kind": "review",
        "detail": (
            f"开始审查报告…（第 {rounds} 轮）"
            if rounds > 1
            else "开始审查报告…"
        ),
    })
    await ctx.emit_progress({
        "kind": "review",
        "detail": "报告已生成，可先阅读；正在做机械层校验（引用可溯源 / 承重结论覆盖 / 结构完整）…",
    })
    review_started = time.monotonic()

    # 审查期间的后台心跳：前端按里程碑把长耗时「可视化」，
    # 每进一个语义阶段都落盘并推流，重新访问也能看到之前的审查过程
    review_hb: dict[str, Any] = {"task": None, "index": 0, "total": 0}
    _hb_labels = {
        "mechanical": "开始机械层体检（引用 / 数值 / 结构 / 图表）…",
        "checking_citations": "正在校验引用编号与来源格式…",
        "checking_reference_format": "正在校验参考资料条目格式（[x] 机构/作者 (年份). 标题. 原文）…",
        "checking_claims": "正在核对数值主张与检索证据…",
        "checking_structure": "正在检查报告结构完整性…",
        "checking_charts": "正在校验图表渲染与数据有效性…",
        "semantic": "开始语义层核验（核对结论是否被证据支撑）…",
        "searching": "证据不足，正在定向补充检索…",
        "reading": "正在读取新抓取页面…",
        "analyzing": "正在分析新证据是否支撑结论…",
    }

    def _label_for(code: str) -> str:
        return _hb_labels.get(code) or "正在做语义层校验（核对结论是否被证据支撑）…"

    def _on_review_sink(detail: dict) -> None:
        # 里程碑到达即推流（不依赖 2s 采样），保证机械层快速跑完的多条检查也逐项可见
        review_hb["task"] = detail
        review_hb["index"] = int(detail.get("index") or 0)
        review_hb["total"] = int(detail.get("total") or 0)
        text = _label_for(str(detail.get("task") or ""))
        if text != review_hb.get("last"):
            review_hb["last"] = text
            asyncio.create_task(ctx.emit_progress({"kind": "review", "detail": text}))

    async def _review_pump() -> None:
        # 心跳：里程碑长时间不变时周期性补发，避免前端以为卡死
        last = ""
        while True:
            await asyncio.sleep(4.0)
            task = review_hb["task"] or {}
            label = _label_for(str(task.get("task") or ""))
            total = review_hb["total"]
            prefix = f"[{review_hb['index']}/{total}] " if total else ""
            text = prefix + label
            if text == last:
                continue
            last = text
            await ctx.emit_progress({"kind": "review", "detail": label})

    pump_task = asyncio.create_task(_review_pump())
    try:
        review = await reviewer_skill.review(
            run, max_rounds=MAX_REVIEW_ROUNDS, on_progress=_on_review_sink
        )
    finally:
        pump_task.cancel()
    # 超轮次仍出最终结论，但标记为达上限并交付（不再返工）
    if exceeded and not review.get("ok"):
        review["status"] = "max_rounds_exceeded"
        review["feedback"] = ""

    report_with_review = reviewer_skill.embed(store.get(run_id).get("report") or {}, review)
    # 审查降级（机械层单跑兜底）→ 记入 run.degradations，使 done 徽标与记忆闸门生效
    review_degs = list((store.get(run_id) or {}).get("degradations") or [])
    if str(review.get("status") or "") == "degraded":
        review_degs.append({
            "code": "review_degraded",
            "stage": "review",
            "detail": "审查异常，已降级为机械层单跑结果（未完成完整语义核验）",
        })
    store.update(
        run_id,
        review=review,
        review_rounds=rounds,
        report=report_with_review,
        degradations=review_degs,
    )
    store.register_artifact(
        run_id, "review", "review", "review", "review",
        fatal=int(review.get("fatal_count") or 0),
        fixable=int(review.get("fixable_count") or 0),
    )

    # 审查耗时并入 synthesize：阶段三卡片展示的运行时长 = 撰写 + 审查（+返工），
    # 与前端日志时间戳保持一致，不再出现「日志 1:57、阶段 00:24」的错位。
    review_seconds = round(time.monotonic() - review_started, 1)
    metrics = dict(store.get(run_id).get("metrics") or {})
    secs = dict(metrics.get("stage_seconds") or {})
    secs["synthesize"] = round(
        float(secs.get("synthesize") or 0.0) + review_seconds, 1
    )
    metrics["stage_seconds"] = secs
    metrics["elapsed_seconds"] = round(
        float(store.get(run_id).get("elapsed_seconds") or 0.0) + review_seconds,
        1,
    )

    if review.get("ok") or exceeded:
        final_run = store.get(run_id) or {}
        degradations = list(final_run.get("degradations") or [])
        store.update(
            run_id,
            stage="done",
            status="completed",
            metrics=metrics,
            stage_seconds=secs,
            elapsed_seconds=metrics["elapsed_seconds"],
            note=(
                "报告审查通过"
                if review.get("ok")
                else "审查达最大返工次数，交付当前版本"
            ),
        )
        # 跨会话调研记忆：仅审查通过（ok）的运行沉淀为行业知识基座；
        # 未通过的运行不外溢到记忆，并撤回同主题旧记忆，避免下一轮被误导
        from .memory import persist_run_memory, topic_fingerprint

        # 记忆闸门（docs/fallback.md §6.6）：降级/超限产出默认不写长期记忆，
        # 须由用户显式接受后才持久化；此处 degraded 状态同样排除，避免污染记忆基座。
        review_status = str(review.get("status") or "")
        accepted = (
            bool(review.get("ok"))
            and review_status not in {"max_rounds_exceeded", "degraded"}
            and not (final_run.get("degradations"))
        )
        if accepted:
            if persist_run_memory(store.get(run_id) or {}, store):
                await ctx.emit_progress({
                    "kind": "memory",
                    "detail": "本次验收结果已沉淀为同主题调研记忆",
                })
        else:
            intent = str((store.get(run_id) or {}).get("intent") or "")
            if store.delete_memory(topic_fingerprint(intent)):
                await ctx.emit_progress({
                    "kind": "memory",
                    "detail": "本次未通过验收，已撤回同主题历史记忆（不再作为增量续研依据）",
                })
        await ctx.emit_progress({
            "kind": "review",
            "detail": (
                "审查通过"
                if review.get("ok")
                else f"审查未通过（{review.get('fatal_count', 0)} 致命），达返工上限，交付当前版本"
            ),
        })
        await ctx.put(done_event(
            degraded=bool(degradations),
            partial=str(review.get("status") or "") == "max_rounds_exceeded",
        ))
        return StepResult(stop=True)

    # 回流式重检索判定：致命问题里是否「只有证据不足、没有证伪/其他」，
    # 且有可定向补检索的子任务、且未超过补检索轮次上限。
    gaps: list[dict] = []
    refetchable = False
    if not exceeded:
        context = load_context(run_id)

        gaps = reviewer_skill.evidence_gaps(review, context)
        fatal_items = review.get("fatal") or []
        codes = {str(f.get("code") or "") for f in fatal_items}
        # 全部致命都落在证据缺口（semantic_insufficient）才走补检索；
        # 出现 refute / citation / structure 等其他致命时，补检索无法解决，仍走改写
        refetchable = (
            bool(gaps)
            and len(gaps) >= GAP_TRIGGER_MIN
            and codes.issubset({"semantic_insufficient"})
            and int(run.get("gap_rounds") or 0) < MAX_GAP_ROUNDS
        )

    if refetchable:
        store.update(
            run_id,
            stage="research_gap",
            gap_targets=gaps,
            review_feedback=review.get("feedback") or "",
            metrics=metrics,
            stage_seconds=secs,
            elapsed_seconds=metrics["elapsed_seconds"],
            note=(
                f"审查发现 {len(gaps)} 个子任务证据不足，"
                f"回流定向补检索（第 {int(run.get('gap_rounds') or 0) + 1} 轮）"
            ),
        )
        await ctx.emit_progress({
            "kind": "gap_refetch",
            "detail": (
                f"发现 {len(gaps)} 个子任务证据不足，回流补检索后再写"
            ),
        })
        return StepResult(next_stage="research_gap")

    # fatal → 自动返工：写反馈，回到 report 阶段重写（无 HITL）
    store.update(
        run_id,
        review_feedback=review.get("feedback") or "",
        stage="report",
        metrics=metrics,
        stage_seconds=secs,
        elapsed_seconds=metrics["elapsed_seconds"],
        note=(
            f"审查发现 {review.get('fatal_count', 0)} 条致命问题，"
            f"自动返工（第 {rounds} 轮）"
        ),
    )
    await ctx.emit_progress({
        "kind": "review",
        "detail": (
            f"发现 {review.get('fatal_count', 0)} 条致命问题，自动返工重写（第 {rounds} 轮）"
        ),
    })
    return StepResult(next_stage="report")


_STEP_DISPATCH: dict[str, Callable[[StageContext], Awaitable[StepResult]]] = {
    "plan": step_plan,
    "research": step_research,
    "research_gap": step_research_gap,
    "outline": step_outline,
    "report": step_report,
    "review": step_review,
}


async def run_stage_step(ctx: StageContext, stage: str) -> StepResult:
    """执行指定阶段一步。

    顺序与旧 while 循环严格一致：先做三重硬刹车，再分派阶段动作；
    未知阶段在刹车之后才收敛为 done（旧实现在循环末尾兜底）。
    """
    brake = await check_hard_brakes(ctx, stage)
    if brake is not None:
        return brake

    if stage not in _STEP_DISPATCH:
        ctx.store.update(
            ctx.run_id, stage="done", status="completed", note="未知阶段，直接结束"
        )
        await ctx.put(done_event())
        return StepResult(stop=True)
    return await _STEP_DISPATCH[stage](ctx)


async def run_loop(ctx: StageContext) -> StepResult:
    """手写循环执行器：与旧 `_run_worker` 的 while 结构逐行对应。

    每轮以 store 里的 `run["stage"]` 为准（审批恢复后可能已被改写），
    动作返回 stop 则结束，否则推进到 next_stage 继续。
    作为 `USE_LANGGRAPH_GRAPH=0` 的回退执行器，与图执行器共用同一份阶段动作。

    推进时同步把 next_stage 写回 store：动作通常已自行落盘（值相同，重复写幂等），
    但「只返回路由不落盘」的动作若漏写，循环会原地空转；这里强制以返回值推进，
    与图的推进语义（节点返回值决定下一跳）保持一致。
    """
    while True:
        run = ctx.store.get(ctx.run_id) or {}
        stage = str(run.get("stage") or "plan")
        result = await run_stage_step(ctx, stage)
        if result.stop:
            return result
        next_stage = result.next_stage or "plan"
        if next_stage != stage:
            ctx.store.update(ctx.run_id, stage=next_stage)