"""REST 端点：research 任务的 CRUD + action + follow。

契约对齐 frontend/realApi.ts：
  GET    /research?limit=N      → {items, next_cursor?}
  GET    /research/{run_id}     → {run_id, status, report?, metrics?, stage_data?, error?}
  DELETE /research/{run_id}     → {run_id, deleted: true}
  POST   /research/{run_id}/action  body {action, feedback?} → {run_id, status}
  POST   /research/{run_id}/follow  body {question}          → {run_id, answer}

action 是 HITL 触发信号（阶段 2 由 resume SSE 订阅执行）：
  confirm → 状态改为 running，前端 resume 订阅 SSE 跑阶段 2（真实进度）
  retry   → 状态改回 waiting_approval，前端重新走审批
"""
import json
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from ..stages.followup import answer_followup, stream_followup
from ..storage.runs import get_store

router = APIRouter()


class ActionRequest(BaseModel):
    action: str  # "confirm" | "retry"
    feedback: str = ""


class FollowRequest(BaseModel):
    question: str
    # 编辑已有追问时由前端带上其索引（0-based），生成完后原位替换
    replace_index: Optional[int] = None
    # 「继续追问」选中的历史问答（作为上下文注入 prompt）
    context: str = ""
    # 会话分组：新对话时前端传新的 thread id，历史记录按此分组保留
    thread: str = ""


@router.get("/research")
async def list_runs(limit: int = 30):
    store = get_store()
    items = store.list(limit)
    summaries = []
    for r in items:
        metrics = r.get("metrics") or {}
        summaries.append(
            {
                "run_id": r["run_id"],
                "status": r["status"],
                "intent": r["intent"],
                "created_at": r["created_at"],
                "updated_at": r.get("updated_at"),
                "error": r.get("error"),
                "stage": r.get("stage"),
                "depth": r.get("depth"),
                "model": r.get("model"),
                "progress": (r.get("progress") or {}).get("percent", 0.0),
                "artifacts": list((r.get("artifacts") or {}).keys()),
                # 真实成本与用量（用户控制台台账用）
                "cost": float(metrics.get("cost") or r.get("costs") or 0.0),
                "cost_usd": float(metrics.get("cost_usd") or 0.0),
                "token_consumed_total": int(metrics.get("token_consumed_total") or 0),
                "input_tokens": int(metrics.get("input_tokens") or 0),
                "output_tokens": int(metrics.get("output_tokens") or 0),
                "total_calls": int(metrics.get("total_calls") or 0),
                "elapsed_seconds": float(r.get("elapsed_seconds") or 0.0),
                "followups": len(r.get("followups") or []),
            }
        )
    return {"items": summaries}


@router.get("/research/{run_id}/state")
async def get_run_state(run_id: str):
    """会话全局状态：阶段 / 进度 / 历史 / 中间产物注册表。"""
    store = get_store()
    state = store.state_view(run_id)
    if not state:
        raise HTTPException(404, "run not found")
    return state


@router.get("/research/{run_id}")
async def get_run(run_id: str):
    store = get_store()
    run = store.get(run_id)
    if not run:
        raise HTTPException(404, "run not found")
    return run


@router.delete("/research/{run_id}")
async def delete_run(run_id: str):
    store = get_store()
    ok = store.delete(run_id)
    if not ok:
        raise HTTPException(404, "run not found")
    return {"run_id": run_id, "deleted": True}


@router.post("/research/{run_id}/action")
async def handle_action(run_id: str, body: ActionRequest):
    store = get_store()
    run = store.get(run_id)
    if not run:
        raise HTTPException(404, "run not found")

    if body.action == "confirm":
        # 推进：解除审核锁，等前端 resume 订阅触发 run.stage 指向的阶段
        stage = run.get("awaiting") or "plan"
        store.append_hitl_event(run_id, stage=stage, action="confirm", feedback=body.feedback or "")
        store.update(
            run_id, awaiting=None, status="running",
            note=f"用户确认了{stage}审批",
        )
        return {"run_id": run_id, "status": "running", "stage": run.get("stage")}

    elif body.action == "retry":
        # 重新生成当前待审核内容：规划重做，大纲重做（复用已有检索素材）
        # 保存用户反馈，worker 据此调整生成结果
        awaiting = run.get("awaiting")
        stage = "plan" if awaiting == "plan" else "outline"
        feedback_key = "plan_feedback" if stage == "plan" else "outline_feedback"
        feedback = (body.feedback or "").strip()
        # 反馈原文写进阶段历史，前端 HITL 面板才能回显用户填了什么
        note = f"用户打回{awaiting or '当前'}审批并要求重做"
        if feedback:
            note += f"：{feedback[:200]}"
        # 结构化审批事件（阶段 / 动作 / 输入内容），同一阶段可有多条
        store.append_hitl_event(run_id, stage=stage, action="retry", feedback=feedback)
        store.update(
            run_id,
            stage=stage,
            awaiting=None,
            status="running",
            note=note,
            **{feedback_key: feedback},
        )
        return {"run_id": run_id, "status": "running", "stage": stage}

    raise HTTPException(400, f"unknown action: {body.action}")


@router.post("/research/{run_id}/follow")
async def handle_follow(run_id: str, body: FollowRequest):
    store = get_store()
    run = store.get(run_id)
    if not run:
        raise HTTPException(404, "run not found")

    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "question is required")

    # 保留非流式端点（兼容旧客户端 / 调试）
    answer = await answer_followup(question, run, body.context)
    if not answer:
        return {
            "run_id": run_id,
            "answer": "追问失败：无法基于本次调研材料生成回答（LLM 未配置或调用失败），请稍后重试。",
            "ok": False,
        }
    # 追问落库（新增 or 编辑替换）
    if body.replace_index is None:
        store.append_followup(run_id, question=question, answer=answer.strip(), thread=body.thread)
    else:
        store.replace_followup(
            run_id, body.replace_index, question=question, answer=answer.strip(), thread=body.thread
        )
    return {"run_id": run_id, "answer": answer.strip(), "ok": True}


@router.delete("/research/{run_id}/follow/{index}")
async def delete_follow(run_id: str, index: int):
    """删除指定索引的追问记录（与前端消息编辑联动）。"""
    store = get_store()
    if not store.get(run_id):
        raise HTTPException(404, "run not found")
    store.remove_followup(run_id, index)
    return {"run_id": run_id, "deleted": True}


@router.post("/research/{run_id}/follow/stream")
async def handle_follow_stream(run_id: str, body: FollowRequest):
    """流式追问：SSE 逐块推送 LLM 回答，前端边生成边显示。"""
    store = get_store()
    run = store.get(run_id)
    if not run:
        raise HTTPException(404, "run not found")

    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "question is required")

    async def gen():
        full = ""
        failed = False
        try:
            async for chunk in stream_followup(question, run, body.context):
                full += chunk
                yield "data: " + json.dumps({"delta": chunk}, ensure_ascii=False) + "\n\n"
        except Exception as exc:
            failed = True
            yield "data: " + json.dumps(
                {"delta": "", "error": str(exc)}, ensure_ascii=False
            ) + "\n\n"
        # 生成完成后落库（新增 or 编辑替换），前端刷新历史即可恢复追问
        if full.strip() and not failed:
            if body.replace_index is None:
                store.append_followup(run_id, question=question, answer=full.strip(), thread=body.thread)
            else:
                store.replace_followup(
                    run_id, body.replace_index, question=question, answer=full.strip(), thread=body.thread
                )
        yield "data: " + json.dumps({"done": True, "ok": bool(full.strip() and not failed)}, ensure_ascii=False) + "\n\n"

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
