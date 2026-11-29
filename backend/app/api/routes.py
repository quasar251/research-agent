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
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..store.runs import get_store

router = APIRouter()


class ActionRequest(BaseModel):
    action: str  # "confirm" | "retry"
    feedback: str = ""


class FollowRequest(BaseModel):
    question: str


@router.get("/research")
async def list_runs(limit: int = 30):
    store = get_store()
    items = store.list(limit)
    summaries = [
        {
            "run_id": r["run_id"],
            "status": r["status"],
            "intent": r["intent"],
            "created_at": r["created_at"],
            "error": r.get("error"),
            "stage": r.get("stage"),
            "progress": (r.get("progress") or {}).get("percent", 0.0),
            "artifacts": list((r.get("artifacts") or {}).keys()),
        }
        for r in items
    ]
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

    # 简化：基于报告摘要回答（后续可接入 Researcher chat 能力）
    report = run.get("report") or {}
    summary = report.get("summary", "") if isinstance(report, dict) else ""
    answer = f"基于已有调研，关于「{body.question}」：{summary or '暂无相关数据，请先完成一次完整调研'}"
    return {"run_id": run_id, "answer": answer}
