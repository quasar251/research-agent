"""会话全局状态 schema（单会话 = run_id）。

状态落在 SQLite（data/research.db）的会话记录里，分三层：
  兼容层  status / intent / stage / plan / report / metrics ...（前端契约不变）
  progress 当前阶段、进度百分比、追加式阶段历史（回答「到哪个阶段了」）
  artifacts 中间产物注册表（回答「中间产物是什么、在哪」）

artifacts[name].ref 约定：
  - 普通字符串（如 "plan"）→ 同记录里的扁平字段名
  - "contexts:{run_id}" → SQLite contexts 表里的研究上下文
  - 以 "data/" 开头 → 磁盘文件路径（历史遗留）
"""
import time
from typing import Any

# 内部阶段（与 sse.py 状态机一致）；与前端展示阶段 align/collect/synthesize 解耦
STAGE_ORDER = ["plan", "research", "outline", "report", "review", "done"]
STAGE_LABELS = {
    "plan": "任务规划",
    "research": "数据检索与深度分析",
    "outline": "大纲设计",
    "report": "报告生成",
    "review": "报告审查",
    "done": "已完成",
}

# 进入阶段时的基准进度；waiting_approval 停在该阶段刻度
STAGE_PROGRESS = {
    "plan": 0.05,
    "research": 0.45,
    "outline": 0.75,
    "report": 0.90,
    "review": 0.96,
    "done": 1.0,
}

HISTORY_LIMIT = 100  # 阶段历史上限，防止状态无限膨胀

# 人工审批（HITL）阶段名：内部阶段 → 展示名
HITL_STAGE_LABELS = {
    "plan": "调研规划",
    "outline": "报告大纲",
}


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def new_progress() -> dict[str, Any]:
    return {
        "stage": "plan",          # 内部阶段机（plan/research/outline/report/done）
        "phase": "plan",          # 最近一次运行中展示阶段（align/collect/synthesize）
        "label": STAGE_LABELS["plan"],
        "status": "pending",
        "percent": 0.0,
        "history": [],
        "updated_at": now(),
    }


def new_artifacts() -> dict[str, dict[str, Any]]:
    return {}


def new_run(run_id: str, intent: str, depth: str, model: str) -> dict[str, Any]:
    """构造一个会话的初始全局状态（兼容字段 + progress + artifacts）。"""
    return {
        "run_id": run_id,
        "status": "pending",
        "intent": intent,
        "depth": depth,
        "model": model,
        "created_at": now(),
        "updated_at": now(),
        # 阶段机
        "stage": "plan",
        "awaiting": None,
        # 兼容层的中间产物（内容本体仍在这里，artifacts 只登记索引）
        "plan": None,
        "outline": None,
        "sources": None,
        "stage_data": None,
        "report": None,
        "metrics": None,
        "costs": 0.0,
        "stage_seconds": {},
        "elapsed_seconds": 0.0,
        # HITL 反馈与错误
        "plan_feedback": "",
        "outline_feedback": "",
        # 报告审查：结果 / 返工反馈 / 返工轮次（防死循环）
        "review": None,
        "review_feedback": "",
        "review_rounds": 0,
        # 回流式重检索：补检索轮次 / 本轮缺口目标（缺证据的承重主张 → 子任务）
        "gap_rounds": 0,
        "gap_targets": None,
        # HITL 审批事件流（阶段 / 动作 / 用户输入），追加式
        "hitl_events": [],
        # 追问对话历史（问题 / 回答 / 时间 / 模型），追加式
        "followups": [],
        "error": None,
        # 新增：实时进度 + 中间产物注册表
        "progress": new_progress(),
        "artifacts": new_artifacts(),
    }


def make_artifact(kind: str, stage: str, ref: str, **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "kind": kind,
        "stage": stage,
        "stage_label": STAGE_LABELS.get(stage, stage),
        "ref": ref,
        "created_at": now(),
    }
    entry.update(extra)
    return entry


def add_history(progress: dict[str, Any], note: str = "") -> None:
    """向 progress.history 追加一条阶段事件（原地修改，去重 + 限长）。"""
    history = progress.setdefault("history", [])
    event = {
        "stage": progress.get("stage", ""),
        "label": progress.get("label", ""),
        "status": progress.get("status", ""),
        "percent": progress.get("percent", 0.0),
        "at": now(),
        "note": note or "",
    }
    last = history[-1] if history else None
    if last and all(last.get(k) == event[k] for k in ("stage", "status", "note")):
        return
    history.append(event)
    if len(history) > HISTORY_LIMIT:
        del history[: len(history) - HISTORY_LIMIT]


def sync_progress(run: dict[str, Any], note: str = "") -> None:
    """把顶层 stage/status 映射到 progress，并在变化时追加历史。原地修改。"""
    progress = run.setdefault("progress", new_progress())
    stage = run.get("stage") or "plan"
    status = run.get("status") or "pending"
    stage_changed = stage != progress.get("stage")
    changed = stage_changed or status != progress.get("status")
    progress["stage"] = stage
    progress["label"] = STAGE_LABELS.get(stage, stage)
    progress["status"] = status
    # 新建但尚未开始（pending）的会话保持 0%；进入阶段或实际运行后才推进刻度
    if stage_changed or status != "pending":
        progress["percent"] = max(
            float(progress.get("percent") or 0.0), STAGE_PROGRESS.get(stage, 0.0)
        )
    progress["updated_at"] = now()
    if changed or note:
        add_history(progress, note)


def record_step(run: dict[str, Any], stage: str, note: str = "") -> None:
    """记录一次运行中进度回调：只更新展示 phase，不覆盖内部阶段机 stage。原地修改。"""
    progress = run.setdefault("progress", new_progress())
    if stage and stage != progress.get("phase"):
        progress["phase"] = stage
    progress["updated_at"] = now()
    add_history(progress, note or f"进入阶段：{stage}")


def state_view(run: dict[str, Any]) -> dict[str, Any]:
    """对外的结构化全局状态视图（GET /research/{run_id}/state）。

    next_action 告诉点击会话卡片的客户端下一步该做什么：
      report → 直接渲染报告；approval → 恢复审批面板；resume → 从保存阶段续跑；
      error → 展示错误；none → 仅展示状态。
    """
    progress = run.get("progress") or new_progress()
    status = run.get("status")
    if status == "completed":
        next_action = "report"
    elif status == "waiting_approval":
        next_action = "approval"
    elif status == "failed":
        next_action = "error"
    elif status in ("running", "pending"):
        next_action = "resume"
    else:
        next_action = "none"
    return {
        "run_id": run.get("run_id"),
        "status": status,
        "next_action": next_action,
        "meta": {
            "intent": run.get("intent"),
            "depth": run.get("depth"),
            "model": run.get("model"),
            "created_at": run.get("created_at"),
            "updated_at": run.get("updated_at"),
            "awaiting": run.get("awaiting"),
            "error": run.get("error"),
        },
        "progress": {
            "stage": progress.get("stage") or run.get("stage"),
            "phase": progress.get("phase") or progress.get("stage") or run.get("stage"),
            "label": progress.get("label") or STAGE_LABELS.get(run.get("stage", ""), ""),
            "status": progress.get("status") or run.get("status"),
            "percent": progress.get("percent", 0.0),
            "history": list(progress.get("history") or []),
            "stage_details": dict(progress.get("stage_details") or {}),
            "stage_seconds": dict(progress.get("stage_seconds") or {}),
            "details": {
                name: list(lines)
                for name, lines in (progress.get("details") or {}).items()
                if isinstance(lines, list)
            },
            "updated_at": progress.get("updated_at"),
        },
        "artifacts": {
            name: dict(entry) for name, entry in (run.get("artifacts") or {}).items()
        },
        # HITL 反馈原文：前端恢复/回放时回显用户填的修改意见
        "feedback": {
            "plan": run.get("plan_feedback") or "",
            "outline": run.get("outline_feedback") or "",
            "review": run.get("review_feedback") or "",
        },
        # HITL 审批事件（阶段 / 动作 / 用户输入），同一阶段可有多条
        "hitl_events": [dict(e) for e in (run.get("hitl_events") or []) if isinstance(e, dict)],
    }