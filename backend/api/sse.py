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
import time
from typing import Optional

from fastapi import APIRouter
from starlette.responses import StreamingResponse

from ..storage.runs import get_store
from ..stages.runner import (
    load_context,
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
    "outline": "synthesize",
    "report": "synthesize",
    "review": "synthesize",
    "done": "synthesize",
}

# 报告审查最大返工轮次：超过则交付当前版本（防死循环）
MAX_REVIEW_ROUNDS = 2

# 正在运行的 worker：run_id -> 事件队列
_runners: dict[str, asyncio.Queue] = {}


def _merge_stage_seconds(run: dict, new: Optional[dict] = None) -> dict:
    """合并阶段耗时：保留已有的 align（规划），叠加新阶段。"""
    merged = dict(run.get("stage_seconds") or {})
    merged.update(new or {})
    return merged


@router.get("/research/{run_id}/events")
async def research_events(run_id: str, resume: bool = False):
    store = get_store()
    if resume:
        return await _resume_stream(run_id, store)
    return await _phase1_stream(run_id, store)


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


async def _run_worker(run_id: str, store, q: asyncio.Queue) -> None:
    """后台 worker：按 run.stage 执行阶段，遇审核点暂停等待用户确认。"""
    started = time.monotonic()

    async def on_progress(stage: str) -> None:
        # 每次阶段回调都实时落盘，SSE 断开也能从状态恢复进度
        store.record_progress(run_id, stage, f"运行中进入：{stage}")
        await q.put(stage_event(stage))

    async def emit_progress(detail: dict) -> None:
        # 检索中实时里程碑（子任务开始/完成）：直接推 SSE；
        # 子任务完成态同时落盘到 run.collect_done，刷新/重开会话时恢复任务清单打勾
        await q.put(progress_event(detail))
        if detail.get("kind") == "subquery_done":
            store.record_collect_done(
                run_id, detail.get("query") or "", detail.get("summary") or ""
            )
            srcs = detail.get("sources") or []
            if srcs:
                store.record_sources(run_id, srcs)

    try:
        while True:
            run = store.get(run_id) or {}
            stage = run.get("stage") or "plan"
            query = run.get("intent", "")
            depth = run.get("depth", "simple")
            model = run.get("model", "flash")

            if stage == "plan":
                plan = await run_stage_plan(
                    query, model, run.get("plan_feedback") or "", depth=depth
                )
                plan_data = build_plan_stage_data(plan)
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
                await q.put(stage_event("align"))
                await q.put(approval_event("plan", plan_data, stage_seconds))
                return

            if stage == "research":
                subtasks = (run.get("plan") or {}).get("subtasks") or []
                result = await run_stage_research(
                    query, model, depth, subtasks, on_progress, run_id,
                    emit_progress=emit_progress,
                )

                # 检索完成 → 生成报告大纲 → 等待审核（两级 HITL 对所有 depth 统一生效）
                # deep 模式检索阶段也可用 multi_agents 产出 context/sources，大纲审核后再撰写
                outline = await run_stage_outline(
                    query,
                    result.get("context", ""),
                    model,
                    run.get("outline_feedback") or "",
                    depth,
                )
                outline_data = build_outline_stage_data(outline)
                stage_seconds = _merge_stage_seconds(run, result.get("stage_seconds"))
                store.update(
                    run_id,
                    stage="report",
                    awaiting="outline",
                    status="waiting_approval",
                    stage_data=outline_data,
                    outline=outline,
                    sources=result.get("sources"),
                    costs=result.get("costs", 0.0),
                    stage_seconds=stage_seconds,
                    elapsed_seconds=round(
                        (run.get("elapsed_seconds") or 0) + (time.monotonic() - started), 1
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
                    count=len(result.get("sources") or []),
                )
                store.register_artifact(
                    run_id, "outline", "outline", "outline", "outline",
                    sections=len(outline or []),
                )
                await q.put(approval_event("outline", outline_data, stage_seconds))
                return

            if stage == "outline":
                # retry：仅重新生成大纲（复用已有 context，不重复检索）
                context = load_context(run_id)
                outline = await run_stage_outline(
                    query, context, model, run.get("outline_feedback") or "", depth
                )
                outline_data = build_outline_stage_data(outline)
                store.update(
                    run_id,
                    stage="report",
                    awaiting="outline",
                    status="waiting_approval",
                    stage_data=outline_data,
                    outline=outline,
                    elapsed_seconds=round(
                        (run.get("elapsed_seconds") or 0) + (time.monotonic() - started), 1
                    ),
                    note="大纲按反馈重新生成，等待用户确认",
                )
                store.register_artifact(
                    run_id, "outline", "outline", "outline", "outline",
                    sections=len(outline or []),
                )
                await q.put(approval_event("outline", outline_data, run.get("stage_seconds")))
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
                metrics["stage_seconds"] = _merge_stage_seconds(
                    run, metrics.get("stage_seconds")
                )
                metrics["elapsed_seconds"] = round(
                    (run.get("elapsed_seconds") or 0) + (time.monotonic() - started), 1
                )
                # 报告写完不直接 done：进入 review 阶段独立审查（致命则自动返工）
                store.update(
                    run_id,
                    stage="review",
                    report=report_result["report"],
                    metrics=metrics,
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
                # 不 push done、不 return：循环回到顶部读 stage="review"
                continue

            if stage == "review":
                from ..stages.reviewer import embed_review, review_report

                # 复用 synthesize 卡片显示审查进行中（前端不新增阶段卡片）
                await on_progress("synthesize")
                await emit_progress({"kind": "review", "detail": "开始审查报告…"})
                run = store.get(run_id) or {}
                rounds = int(run.get("review_rounds") or 0) + 1
                exceeded = rounds > MAX_REVIEW_ROUNDS

                review = await review_report(run, max_rounds=MAX_REVIEW_ROUNDS)
                # 超轮次仍出最终结论，但标记为达上限并交付（不再返工）
                if exceeded and not review.get("ok"):
                    review["status"] = "max_rounds_exceeded"
                    review["feedback"] = ""

                report_with_review = embed_review(run.get("report") or {}, review)
                store.update(
                    run_id,
                    review=review,
                    review_rounds=rounds,
                    report=report_with_review,
                )
                store.register_artifact(
                    run_id, "review", "review", "review", "review",
                    fatal=int(review.get("fatal_count") or 0),
                    fixable=int(review.get("fixable_count") or 0),
                )

                if review.get("ok") or exceeded:
                    store.update(
                        run_id,
                        stage="done",
                        status="completed",
                        note=(
                            "报告审查通过"
                            if review.get("ok")
                            else "审查达最大返工次数，交付当前版本"
                        ),
                    )
                    await emit_progress({
                        "kind": "review",
                        "detail": (
                            "审查通过"
                            if review.get("ok")
                            else f"审查未通过（{review.get('fatal_count', 0)} 致命），达返工上限，交付当前版本"
                        ),
                    })
                    await q.put(done_event())
                    return

                # fatal → 自动返工：写反馈，回到 report 阶段重写（无 HITL）
                store.update(
                    run_id,
                    review_feedback=review.get("feedback") or "",
                    stage="report",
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
            await q.put(done_event())
            return

    except asyncio.CancelledError:
        store.update(run_id, status="failed", error="研究被取消", note="研究被取消")
        raise
    except Exception as e:
        store.update(run_id, status="failed", error=str(e), note=f"研究失败：{e}")
        try:
            await q.put(error_event(str(e)))
        except Exception:
            pass
    finally:
        # 阶段结束（到达审核点或完成），释放注册表以便下次 resume 启动新 worker
        _runners.pop(run_id, None)
        try:
            await q.put(None)  # 结束信号
        except Exception:
            pass
