"""REST 端点：research 任务的 CRUD + 创建 + action + artifact + follow。

全部挂在 /api/v1 前缀下（见 api/app.py），契约对齐 frontend/realApi.ts：
  POST   /research                      body {intent, depth?, model?} → {run_id, status, created_at}
  GET    /research?limit=N              → {items}
  GET    /research/{run_id}             → {run_id, status, report?, metrics?, stage_data?, error?}
  GET    /research/{run_id}/state       → 结构化全局状态（含 next_action）
  GET    /research/{run_id}/artifacts/{name} → 中间产物（dict/list → JSON，文本 → markdown）
  DELETE /research/{run_id}             → {run_id, deleted: true}
  POST   /research/batch-delete         body {run_ids} → {deleted, count, missing}
  POST   /research/{run_id}/action      body {action, feedback?} → {run_id, status, stage, next_action}
  POST   /research/{run_id}/follow      body {question} → {run_id, answer, ok}
  POST   /research/{run_id}/follow/stream → SSE 增量
  DELETE /research/{run_id}/follow/{index} → {run_id, deleted: true}

执行权归 SSE：创建只落记录，阶段推进由 GET /research/{id}/events 触发。
action 只改状态、不执行阶段，响应回 next_action；客户端收到后订阅 ?resume=true。
"""
import json
import uuid
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

from ..stages.followup import answer_followup, stream_followup
from ..storage.runs import get_store
from ..storage.schema import state_view
from .sse import kick_background

router = APIRouter()


def _next_action(store, run_id: str) -> str:
    """该 run 的下一步动作（report / approval / resume / error / none）。

    与 GET /research/{id}/state 同源，避免两处判定漂移。
    """
    rec = store.get(run_id)
    return state_view(rec)["next_action"] if rec else "none"


class CreateRequest(BaseModel):
    """创建调研请求：只建会话记录，不启动执行（执行由 SSE 订阅触发）。"""

    intent: str
    depth: str = "simple"
    model: str = "flash"


@router.post("/research")
async def create_research(body: CreateRequest):
    """显式创建调研会话：run_id 由后端生成，执行仍由首次 SSE 订阅触发。

    与旧的「前端自造 run_id + GET /events?intent=…」等价，但 run_id 由服务端保证唯一。
    """
    intent = (body.intent or "").strip()
    if not intent:
        raise HTTPException(400, "intent is required")
    store = get_store()
    run_id = uuid.uuid4().hex[:8]
    depth = "simple" if body.depth == "simple" else "deep"
    model = body.model if body.model in ("flash", "pro") else "flash"
    rec = store.create(run_id, intent, depth, model)
    return {
        "run_id": run_id,
        "status": rec.get("status", "pending"),
        "created_at": rec.get("created_at"),
        "intent": intent,
        "depth": depth,
        "model": model,
    }


class ActionRequest(BaseModel):
    action: str  # "confirm" | "retry"
    feedback: str = ""


class RatingRequest(BaseModel):
    """报告质量评价：好 / 一般 / 差。"""

    rating: str  # "good" | "normal" | "bad"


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
    # 无订阅者的进行中会话由后台接续执行：重新打开列表即自动恢复，不依赖前端再订阅
    for r in items:
        if r.get("status") in ("running", "pending"):
            kick_background(r["run_id"])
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
    # 断网 / 关页面导致 SSE 断开后，研究不应停摆：重新打开会话时自动续跑
    if run.get("status") in ("running", "pending"):
        kick_background(run_id)
    return run


@router.delete("/research/{run_id}")
async def delete_run(run_id: str):
    store = get_store()
    ok = store.delete(run_id)
    if not ok:
        raise HTTPException(404, "run not found")
    return {"run_id": run_id, "deleted": True}


class BatchDeleteRequest(BaseModel):
    """批量删除请求：一次事务删掉多个会话。"""

    run_ids: list[str]


@router.post("/research/batch-delete")
async def batch_delete_runs(body: BatchDeleteRequest):
    """批量删除调研记录（幂等：不存在 / 已删除的 id 直接跳过）。

    放在 /research/{run_id} 之下的独立路径，避免与单个 GET/DELETE 通配路径冲突。
    """
    store = get_store()
    deleted = store.delete_many(body.run_ids)
    deleted_set = set(deleted)
    missing = [rid for rid in dict.fromkeys(body.run_ids) if rid and rid not in deleted_set]
    return {"deleted": deleted, "count": len(deleted), "missing": missing}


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
        return {
            "run_id": run_id,
            "status": "running",
            "stage": run.get("stage"),
            # 本端点只改状态、不执行阶段；客户端据此订阅 ?resume=true 继续推进
            "next_action": _next_action(store, run_id),
        }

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
        return {
            "run_id": run_id,
            "status": "running",
            "stage": stage,
            # 同上：只改状态，客户端需订阅 ?resume=true 继续推进
            "next_action": _next_action(store, run_id),
        }

    raise HTTPException(400, f"unknown action: {body.action}")


@router.post("/research/{run_id}/rating")
async def rate_run(run_id: str, body: RatingRequest):
    """报告质量评价：好 / 一般 / 差，覆盖写入（重复评价以最后一次为准）。"""
    rating = (body.rating or "").strip().lower()
    if rating not in ("good", "normal", "bad"):
        raise HTTPException(400, f"invalid rating: {body.rating}")
    store = get_store()
    run = store.get(run_id)
    if not run:
        raise HTTPException(404, "run not found")
    rec = store.update(run_id, rating=rating, note=f"用户评价报告质量：{rating}")
    return {"run_id": run_id, "rating": (rec or {}).get("rating", rating)}


@router.get("/research/{run_id}/artifacts/{name}")
async def get_artifact(run_id: str, name: str):
    """下载中间产物（plan / outline / report / sources / context / metrics / review）。

    产物索引在 record["artifacts"]，内容本体在 record 顶层同名字段；
    context 例外（存在 contexts 表）。
    """
    store = get_store()
    run = store.get(run_id)
    if not run:
        raise HTTPException(404, "run not found")
    art = (run.get("artifacts") or {}).get(name)
    if not art:
        raise HTTPException(404, "artifact not found")
    ref = art.get("ref") or name
    if name == "context":
        content = store.get_context(run_id)
    else:
        content = run.get(ref)
        if content is None:
            content = run.get(name)
    if content is None:
        raise HTTPException(404, "artifact content not found")
    if isinstance(content, (dict, list)):
        return JSONResponse(content)
    return PlainTextResponse(str(content), media_type="text/markdown; charset=utf-8")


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