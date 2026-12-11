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
from typing import Optional

from fastapi import APIRouter
from starlette.responses import StreamingResponse

from ..storage.runs import get_store
from ..stages.event_emitter import (
    approval_event,
    done_event,
    error_event,
    progress_event,
    sanitize_error,
    stage_event,
)
from ..stages.flow import (
    STAGE_TO_DISPLAY as _STAGE_TO_DISPLAY,
    StageContext,
    run_loop,
    store_progress as _store_progress,
)
from ..stages.graph import run_graph

router = APIRouter()

_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

# 阶段常量 / 三重硬刹车阈值 / 计时与落盘工具均在 backend/stages/flow.py，
# 旧循环与 LangGraph 执行器共用同一份（本模块只做事件通道适配）。

# 正在运行的 worker：run_id -> 事件队列
_runners: dict[str, asyncio.Queue] = {}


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


async def _run_worker_legacy(run_id: str, store, q: Optional[asyncio.Queue] = None) -> None:
    """后台 worker（回退实现）：用共享的阶段动作层跑手写 while 循环。

    与图执行器（`_run_worker` 默认路径）共用 backend/stages/flow.py 的同一份
    阶段逻辑，这里只是一层事件通道适配，不重复实现阶段分支——否则两套编排
    必然漂移（docs/orchestration-optimization.md 步骤 1 的等价性要求）。

    q 为 None 表示「无 SSE 订阅者」的续跑，此时里程碑只落盘不推流。
    """

    async def put(event: str) -> None:
        if q is not None:
            await q.put(event)

    async def on_progress(stage: str) -> None:
        # 每次阶段回调都实时落盘，SSE 断开也能从状态恢复进度
        store.record_progress(run_id, stage, f"运行中进入：{stage}")
        await put(stage_event(stage))

    async def emit_progress(detail: dict) -> None:
        await put(progress_event(detail))
        _store_progress(store, run_id, detail)

    ctx = StageContext(
        store=store,
        run_id=run_id,
        put=put,
        on_progress=on_progress,
        emit_progress=emit_progress,
    )
    try:
        await run_loop(ctx)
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


async def _run_worker(run_id: str, store, q: Optional[asyncio.Queue] = None) -> None:
    """后台 worker（默认实现）：驱动阶段状态机，遇审核点暂停等待用户确认。

    执行器二选一（`USE_LANGGRAPH_GRAPH`，见 backend/stages/graph.py）：
      - 1（默认）：LangGraph 图执行，阶段逻辑与回退循环共用 backend/stages/flow.py；
      - 0：回退到手写 while 循环（`_run_worker_legacy`），行为完全一致。

    q 为 None 表示「无 SSE 订阅者」的续跑（如后端重启后自动接续），
    此时里程碑只落盘不推流，避免无人消费的队列无限堆积。
    """
    from ..stages.graph import use_langgraph_graph

    if not use_langgraph_graph():
        return await _run_worker_legacy(run_id, store, q)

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

    ctx = StageContext(
        store=store,
        run_id=run_id,
        put=put,
        on_progress=on_progress,
        emit_progress=emit_progress,
    )
    try:
        await run_graph(ctx)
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
        _runners.pop(run_id, None)
        try:
            await put(None)  # 结束信号
        except Exception:
            pass