"""SSE 事件格式化：生成前端契约要求的 stage/approval/done/error/progress 事件。

前端 realApi.ts 的 RealEvent 类型：
  {type:"stage", stage, data?} | {type:"approval", hint?, data?} | {type:"done"}
  | {type:"error", message?} | {type:"progress", data} | {type:"review", data}

SSE 数据行格式：`data: {json}\n\n`
"""
import json
from typing import Any, Optional


def stage_event(stage: str, data: Optional[dict[str, Any]] = None) -> str:
    """生成 stage 事件 SSE 数据行。"""
    payload: dict[str, Any] = {"type": "stage", "stage": stage}
    if data:
        payload["data"] = data
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def approval_event(
    hint: str = "",
    data: Optional[dict[str, Any]] = None,
    stage_seconds: Optional[dict[str, Any]] = None,
) -> str:
    """生成 approval 事件（阶段完成，等待用户审批）。

    stage_seconds 携带各阶段真实耗时，前端据此覆盖本地动画计时。
    """
    payload: dict[str, Any] = {"type": "approval", "hint": hint}
    if data:
        payload["data"] = data
    if stage_seconds:
        payload["stage_seconds"] = stage_seconds
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def done_event() -> str:
    """生成 done 事件（研究完成）。"""
    return f"data: {json.dumps({'type': 'done'})}\n\n"


def progress_event(data: dict[str, Any]) -> str:
    """生成 progress 事件（检索中实时里程碑，如子任务开始/完成）。

    data 由后端适配层构造，例如 {"kind":"subquery_done","query":"...","has_content":true}。
    前端据此实时更新阶段二的任务清单，避免长检索期间只剩空转进度条。
    kind='review' 时 type 直接为 review，前端按审查过程单独记日志（不混入检索清单）。
    """
    etype = "review" if str((data or {}).get("kind") or "") == "review" else "progress"
    return f"data: {json.dumps({'type': etype, 'data': data}, ensure_ascii=False)}\n\n"


def error_event(message: str = "") -> str:
    """生成 error 事件。"""
    return f"data: {json.dumps({'type': 'error', 'message': message}, ensure_ascii=False)}\n\n"