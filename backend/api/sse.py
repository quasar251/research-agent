"""SSE 端点：研究流程的流式推送（两级 HITL 状态机）。

阶段推进（run.stage）：
  plan     → LLM 生成调研规划          → approval("plan")    → 下一步 research
  research → 按审核子任务检索 + 生成大纲 → approval("outline") → 下一步 report
  outline  → 仅重新生成大纲（retry）     → approval("outline") → 下一步 report
  report   → 按审核大纲撰写完整报告      → 下一步 review
  review   → 独立审查报告（致命自动返工 report，最多 MAX_REVIEW_ROUNDS 轮）→ done

SSE 订阅：
  GET /research/{run_id}/events?intent=&depth=&model=   首次：执行 plan
  GET /research/{run_id}/events?resume=true            续跑：执行 run.stage 指向的阶段

worker 与 SSE 解耦：SSE 断开不中断研究，跑完写 store；重新订阅可恢复观察。

契约对齐 frontend/realApi.ts 的 RealEvent：
  {type:"stage", stage, data?} | {type:"approval", hint?, data?} | {type:"done"}
  | {type:"error", message?} | {type:"progress", data}
"""
import asyncio
import os
import time
from typing import Any, Optional

from fastapi import APIRouter
from starlette.responses import StreamingResponse

from ..storage.runs import get_store
from ..stages.runner import (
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
from ..stages.event_emitter import (
    approval_event,
    done_event,
    error_event,
    progress_event,
    sanitize_error,
    stage_event,
)
from ..stages.stage_splitter import build_outline_stage_data, build_plan_stage_data

router = APIRouter()

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

# 内部阶段 → 前端展示阶段（恢复订阅首帧要落在保存阶段，不能固定发 collect）
_STAGE_TO_DISPLAY = {
    "plan": "align",
    "research": "collect",
    "research_gap": "collect",
    "outline": "synthesize",
    "report": "synthesize",
    "review": "synthesize",
    "done": "synthesize",
}

# 报告审查最大返工轮次：超过则交付当前版本（防死循环）。
# 每轮返工 = 重写整篇 + 再审查，成本极高；1 轮即可修掉主要致命问题，避免拖长总时长。
MAX_REVIEW_ROUNDS = 1

# 回流式重检索最大轮次：审查发现「证据不足」后，定向补检索的轮次上限（独立于审查轮次）
MAX_GAP_ROUNDS = 1

# 触发回流的最小承重缺口数：少于该值直接改写（删主张 / 标推测），补检索不划算
GAP_TRIGGER_MIN = 1

# 任务级硬刹车（docs/fallback.md §3.5）：墙钟超时与 token 预算，防止任务无限拖长。
# 墙钟从 worker 启动计时，超过即落检查点转 pending_review（有报告）或 failed(无报告）。
RUN_WALL_CLOCK_SECONDS = int(os.environ.get("RESEARCH_WALL_CLOCK_SECONDS", "1800"))
# token 预算：上游若在 run.tokens_used 埋点则生效；未埋点自然不触发，等价于不限。
RUN_TOKEN_LIMIT = int(os.environ.get("RESEARCH_TOKEN_LIMIT", "300000"))
# 跨阶段循环总上限（审查↔返工↔补检索互踢的全局刹车，独立于各阶段局部上限）
RUN_MAX_STAGE_STEPS = int(os.environ.get("RESEARCH_MAX_STAGE_STEPS", "40"))

# 正在运行的 worker：run_id -> 事件队列
_runners: dict[str, asyncio.Queue] = {}

# 单阶段累计耗时的字段名：写入 progress.stage_seconds[stage]，
# 供在线实时计时（前端直接显示）与断点续跑恢复共用同一口径。
_STAGE_TIMING_FIELD = {"align": "align", "collect": "collect", "synthesize": "synthesize"}


def _merge_stage_seconds(run: dict, new: Optional[dict] = None) -> dict:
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


def _store_stage_seconds(store, run_id: str, stage: str, seconds: float) -> None:
    """把单阶段累计耗时写进 progress.stage_seconds[stage]（实时落盘，刷新后可恢复）。"""
    field = _STAGE_TIMING_FIELD.get(stage)
    if not field or seconds <= 0:
        return
    store.update_stage_seconds(run_id, field, round(float(seconds), 1))


def _store_progress(store, run_id: str, detail: dict) -> None:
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
        # 单阶段在途时的实时累计耗时：直接落盘，重新访问也能看到已消耗的真实时间
        _store_stage_seconds(store, run_id, "collect", detail.get("seconds") or 0.0)

def _accumulated_feedback(run: dict, stage: str) -> str:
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



@router.get("/research/{run_id}/events")
async def research_events(run_id: str, resume: bool = False):
    store = get_store()
    if resume:
        return await _resume_stream(run_id, store)
    return await _phase1_stream(run_id, store)


def kick_background(run_id: str) -> bool:
    """无订阅者时后台接续执行 run.stage 指向的阶段（断网 / 关页面 / 进程重启后）。

    只要 run 处于 running/pending，就拉起一个不推流的 worker：
    SSE 断开不再等于研究停摆，前端重新订阅会走 gen_watch 观察进度，
    最终拿到 approval / done 事件（满足「重新访问即恢复」）。
    """
    store = get_store()
    run = store.get(run_id)
    if not run or run_id in _runners:
        return False
    if run.get("status") not in ("running", "pending"):
        return False
    store.update(run_id, status="running", note="后台接续：从持久化状态断点续跑")
    asyncio.create_task(_run_worker(run_id, store, None))
    return True


async def _phase1_stream(run_id: str, store):
    """首次订阅：执行阶段 1（LLM 生成调研规划）→ approval("plan")。

    会话必须先由 POST /research 创建（intent/depth/model 在创建时已写入会话）；
    run 不存在时直接返回错误事件，不再支持「订阅即创建」。
    """
    if not store.get(run_id):
        async def gen_missing():
            yield error_event("run not found")

        return StreamingResponse(gen_missing(), media_type="text/event-stream", headers=_SSE_HEADERS)
    store.update(run_id, stage="plan", status="running", note="会话启动，开始生成调研规划")

    q: asyncio.Queue = asyncio.Queue()
    _runners[run_id] = q
    asyncio.create_task(_run_worker(run_id, store, q))

    return StreamingResponse(_live_gen(q), media_type="text/event-stream", headers=_SSE_HEADERS)


async def _resume_stream(run_id: str, store):
    """续跑订阅：按 run.stage 推进；已有结果直接返回结果事件。"""
    run = store.get(run_id)
    if not run:
        async def gen_missing():
            yield error_event("run not found")

        return StreamingResponse(gen_missing(), media_type="text/event-stream", headers=_SSE_HEADERS)

    status = run.get("status")

    # 已有结果：直接返回，不重复研究
    if status == "completed":
        async def gen_done():
            yield done_event()

        return StreamingResponse(gen_done(), media_type="text/event-stream", headers=_SSE_HEADERS)

    if status == "failed":
        async def gen_failed():
            yield error_event(run.get("error") or "研究失败")

        return StreamingResponse(gen_failed(), media_type="text/event-stream", headers=_SSE_HEADERS)

    # worker 已在跑：轮询 store 状态（不重复启动 worker）
    if run_id in _runners:
        async def gen_watch():
            watching = store.get(run_id) or run
            yield stage_event(_STAGE_TO_DISPLAY.get(watching.get("stage") or "", "collect"))
            while True:
                r = store.get(run_id) or {}
                st = r.get("status")
                if st == "completed":
                    yield done_event()
                    return
                if st == "failed":
                    yield error_event(r.get("error") or "研究失败")
                    return
                if st == "waiting_approval":
                    yield approval_event(r.get("awaiting") or "plan", r.get("stage_data"), r.get("stage_seconds"))
                    return
                await asyncio.sleep(2)

        return StreamingResponse(gen_watch(), media_type="text/event-stream", headers=_SSE_HEADERS)

    # 审批门控：worker 已退出但状态停在审批点 → 只重放审批事件，不跳过用户确认
    if status == "waiting_approval":
        async def gen_approval():
            r = store.get(run_id) or run
            yield approval_event(
                r.get("awaiting") or "plan", r.get("stage_data"), r.get("stage_seconds")
            )

        return StreamingResponse(gen_approval(), media_type="text/event-stream", headers=_SSE_HEADERS)

    # 启动新 worker 执行 run.stage 指向的阶段（后端重启后也能从持久化状态续跑）
    store.update(run_id, status="running", note="从持久化状态断点续跑")
    q: asyncio.Queue = asyncio.Queue()
    _runners[run_id] = q
    asyncio.create_task(_run_worker(run_id, store, q))

    return StreamingResponse(_live_gen(q), media_type="text/event-stream", headers=_SSE_HEADERS)


async def _live_gen(q: asyncio.Queue):
    """消费 worker 事件队列（SSE 断开不取消 worker）。"""
    while True:
        item = await q.get()
        if item is None:
            break
        yield item


async def _run_worker(run_id: str, store, q: Optional[asyncio.Queue] = None) -> None:
    """后台 worker：按 run.stage 执行阶段，遇审核点暂停等待用户确认。

    q 为 None 表示「无 SSE 订阅者」的续跑（如后端重启后自动接续），
    此时里程碑只落盘不推流，避免无人消费的队列无限堆积。
    """
    started = time.monotonic()

    async def put(event: str) -> None:
        if q is not None:
            await q.put(event)

    async def on_progress(stage: str) -> None:
        # 每次阶段回调都实时落盘，SSE 断开也能从状态恢复进度
        store.record_progress(run_id, stage, f"运行中进入：{stage}")
        await put(stage_event(stage))

    async def emit_progress(detail: dict) -> None:
        # 检索中实时里程碑（子任务开始/完成）：直接推 SSE；
        # 子任务完成态同时落盘到 run.collect_done，刷新/重开会话时恢复任务清单打勾
        await put(progress_event(detail))
        _store_progress(store, run_id, detail)

    try:
        steps = 0
        while True:
            run = store.get(run_id) or {}
            stage = run.get("stage") or "plan"

            # ── 任务级硬刹车（docs/fallback.md §3.5）──────────────────────
            # 1) 墙钟：从 worker 启动计时，超时即收敛（有报告→可操作审批态，无报告→失败）
            # 2) token 预算：run.tokens_used 由上游埋点；未埋点则等价于不限
            # 3) 跨阶段总步数：审查↔返工↔补检索互踢时兜底，防止无限循环
            steps += 1
            wall_exceeded = (
                stage != "done" and (time.monotonic() - started) > RUN_WALL_CLOCK_SECONDS
            )
            token_exceeded = (
                stage != "done"
                and int(run.get("tokens_used") or 0) > int(run.get("token_limit") or RUN_TOKEN_LIMIT)
            )
            steps_exceeded = steps > RUN_MAX_STAGE_STEPS and stage != "done"

            if wall_exceeded or token_exceeded or steps_exceeded:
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
                    await put(done_event(degraded=True, partial=True, hint="达到上限，交付部分结果"))
                else:
                    store.update(
                        run_id,
                        status="failed",
                        degradations=degradations,
                        partial=True,
                        error="任务超时或预算耗尽，未产出报告",
                        note="无可用产物，任务终止",
                    )
                    await put(error_event("任务超时或预算耗尽，请稍后重试"))
                return
            # ─────────────────────────────────────────────────────────────

            # 本轮迭代起点：elapsed 只累加「本轮迭代」的墙钟耗时，
            # 避免返工循环（review→report→review 同 worker 内 continue）里
            # started 不重置导致前几轮耗时被重复计入。
            stage_started = time.monotonic()
            query = run.get("intent", "")
            depth = run.get("depth", "simple")
            model = run.get("model", "flash")

            if stage == "plan":
                # 跨会话调研记忆：同主题已验收运行先召回，增量续研（跳过已完结维度）
                from ..stages.memory import (
                    incremental_view,
                    memory_prompt_block,
                    recall_memory,
                )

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
                    _accumulated_feedback(run, "plan"),
                    depth=depth,
                    memory_block=memory_prompt_block(mem_view),
                    # 首轮规划没有上一版可参照；仅打回重做时回传上一版做增量修订
                    prev_plan=run.get("plan") if _accumulated_feedback(run, "plan") else None,
                )
                plan_data = build_plan_stage_data(plan, memory=memory_summary)
                plan_seconds = round(time.monotonic() - started, 1)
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
                await put(stage_event("align"))
                await put(approval_event("plan", plan_data, stage_seconds))
                return

            if stage == "research_gap":
                # 回流式重检索：针对上一轮审查标记的「证据不足」承重主张做定向补检索，
                # 结果追加进证据池后回到 report 重写（不重跑大纲，不改大纲结构）
                await on_progress("collect")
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
                    continue

                old_context = load_context(run_id)
                from ..stages.reviewer import _context_subtask_map
                from ..stages.runner import save_context as _save_context

                refetch = await run_stage_gap_refetch(
                    query,
                    subtasks,
                    gap_queries,
                    model,
                    depth,
                    on_progress,
                    run_id,
                    emit_progress=emit_progress,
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
                merged_seconds = _merge_stage_seconds(run, refetch.get("stage_seconds"))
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
                await emit_progress({
                    "kind": "gap_refetch_done",
                    "detail": (
                        f"已针对 {len(subtasks)} 个子任务补充检索，"
                        f"新增 {len(refetch.get('sources') or [])} 条来源"
                    ),
                })
                # 不 return：循环回到顶部读 stage="report"
                continue

            if stage == "research":
                subtasks = (run.get("plan") or {}).get("subtasks") or []

                # 增量续研：沿用同主题记忆中时效内的来源，并入证据池、不再重复抓取
                from ..stages.memory import incremental_view, recall_memory

                mem_view = incremental_view(recall_memory(query, store))
                reused_sources: list[dict[str, Any]] = []
                if mem_view.get("hit") and mem_view.get("reuse_sources"):
                    reuse = await run_stage_memory_reuse(
                        query, mem_view.get("reuse_sources")
                    )
                    reused_sources = reuse.get("sources") or []

                result = await run_stage_research(
                    query, model, depth, subtasks, on_progress, run_id,
                    emit_progress=emit_progress,
                )

                merged_sources = merge_sources(reused_sources, result.get("sources") or [])

                # 检索完成 → 生成报告大纲 → 等待审核（两级 HITL 对所有 depth 统一生效）
                # deep 模式检索阶段也可用 multi_agents 产出 context/sources，大纲审核后再撰写
                outline = await run_stage_outline(
                    query,
                    result.get("context", ""),
                    model,
                    _accumulated_feedback(run, "outline"),
                    depth,
                )
                outline_data = build_outline_stage_data(outline, memory=run.get("memory"))
                stage_seconds = _merge_stage_seconds(run, result.get("stage_seconds"))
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
                await put(approval_event("outline", outline_data, stage_seconds))
                return

            if stage == "outline":
                # retry：仅重新生成大纲（复用已有 context，不重复检索）
                context = load_context(run_id)
                outline = await run_stage_outline(
                    query, context, model, _accumulated_feedback(run, "outline"), depth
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
                await put(approval_event("outline", outline_data, run.get("stage_seconds")))
                return

            if stage == "report":
                # 报告阶段一进入就推 synthesize：前端据此立即显示实时进度条，
                # 而不是等 run_stage_report 写完报告后才突然出现（显示 00:00）
                await on_progress("synthesize")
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
                # 再调 _merge_stage_seconds 会把 collect 二次累加（基座与增量同源）。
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
                await emit_progress({
                    "kind": "review",
                    "detail": "报告撰写完成，正文已可预览。",
                })
                # 不 push done、不 return：循环回到顶部读 stage="review"
                continue

            if stage == "review":
                from ..skills.report_reviewer import ReportReviewerSkill

                reviewer_skill = ReportReviewerSkill()

                # 复用 synthesize 卡片显示审查进行中（前端不新增阶段卡片）
                # 审查/返工也发生在阶段三卡片内，耗时应累加进 synthesize，
                # 否则阶段三最终只显示「撰写报告」的 20 余秒，而日志已走到 2 分钟。
                await on_progress("synthesize")
                run = store.get(run_id) or {}
                rounds = int(run.get("review_rounds") or 0) + 1
                exceeded = rounds > MAX_REVIEW_ROUNDS
                await emit_progress({
                    "kind": "review",
                    "detail": (
                        f"开始审查报告…（第 {rounds} 轮）"
                        if rounds > 1
                        else "开始审查报告…"
                    ),
                })
                await emit_progress({
                    "kind": "review",
                    "detail": "报告已生成，可先阅读；正在做机械层校验（引用可溯源 / 承重结论覆盖 / 结构完整）…",
                })
                review_started = time.monotonic()

                # 审查期间的后台心跳：前端按里程碑把长耗时「可视化」，
                # 每进一个语义阶段都落盘并推流，重新访问也能看到之前的审查过程
                review_hb = {"task": None, "index": 0, "total": 0}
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
                        asyncio.create_task(emit_progress({"kind": "review", "detail": text}))

                async def _review_pump() -> None:
                    # 心跳：里程碑长时间不变时周期性补发，避免前端以为卡死
                    last = ""
                    while True:
                        await asyncio.sleep(4.0)
                        task = review_hb["task"] or {}
                        label = _label_for(str(task.get("task") or ""))
                        total = review_hb["total"]
                        prefix = (
                            f"[{review_hb['index']}/{total}] " if total else ""
                        )
                        text = prefix + label
                        if text == last:
                            continue
                        last = text
                        await emit_progress({
                            "kind": "review",
                            "detail": label,
                        })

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

                report_with_review = reviewer_skill.embed(run.get("report") or {}, review)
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
                    from ..stages.memory import persist_run_memory, topic_fingerprint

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
                            await emit_progress({
                                "kind": "memory",
                                "detail": "本次验收结果已沉淀为同主题调研记忆",
                            })
                    else:
                        intent = str((store.get(run_id) or {}).get("intent") or "")
                        if store.delete_memory(topic_fingerprint(intent)):
                            await emit_progress({
                                "kind": "memory",
                                "detail": "本次未通过验收，已撤回同主题历史记忆（不再作为增量续研依据）",
                            })
                    await emit_progress({
                        "kind": "review",
                        "detail": (
                            "审查通过"
                            if review.get("ok")
                            else f"审查未通过（{review.get('fatal_count', 0)} 致命），达返工上限，交付当前版本"
                        ),
                    })
                    await put(done_event(
                        degraded=bool(degradations),
                        partial=str(review.get("status") or "") == "max_rounds_exceeded",
                    ))
                    return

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
                    await emit_progress({
                        "kind": "gap_refetch",
                        "detail": (
                            f"发现 {len(gaps)} 个子任务证据不足，回流补检索后再写"
                        ),
                    })
                    continue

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
                await emit_progress({
                    "kind": "review",
                    "detail": (
                        f"发现 {review.get('fatal_count', 0)} 条致命问题，自动返工重写（第 {rounds} 轮）"
                    ),
                })
                # 不 return：循环重入 report 分支
                continue

            # 未知阶段：直接结束
            store.update(run_id, stage="done", status="completed", note="未知阶段，直接结束")
            await put(done_event())
            return

    except asyncio.CancelledError:
        store.update(run_id, status="failed", error="研究被取消", note="研究被取消")
        raise
    except Exception as e:
        # 错误脱敏：落盘也在 error_event 内统一处理，避免把原始异常栈 / 连接串透传前端
        store.update(run_id, status="failed", error=sanitize_error(str(e)), note="研究失败（详见脱敏错误）")
        try:
            await put(error_event(str(e)))
        except Exception:
            pass
    finally:
        # 阶段结束（到达审核点或完成），释放注册表以便下次 resume 启动新 worker
        _runners.pop(run_id, None)
        try:
            await put(None)  # 结束信号
        except Exception:
            pass