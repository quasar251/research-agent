"""会话状态存储：每个会话（run_id）一个全局状态，JSON 原子写、实时落盘。

兼容字段（status/stage/plan/report/metrics ...）保持前端契约不变；
新增 progress（阶段 + 进度 + 历史）与 artifacts（中间产物注册表）。

写盘策略：tempfile 同目录写临时文件 → fsync → os.replace 原子替换；
所有读写由 RLock 串行化，update 立即落盘（无批量/延迟提交）。
"""
import json
import os
import tempfile
import threading
from typing import Any, Callable, List, Optional

from ..state.schema import (
    HITL_STAGE_LABELS,
    make_artifact,
    new_artifacts,
    new_progress,
    new_run,
    now,
    record_step,
    state_view,
    sync_progress,
)


class RunStore:
    """run 记录的全局状态管理器（线程安全 + 原子写 + 实时保存）。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        with self._lock:
            if not os.path.exists(path):
                self._write({})

    # ---- 底层读写（调用方需持有 self._lock） ----

    def _read(self) -> dict[str, Any]:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _write(self, data: dict[str, Any]) -> None:
        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".reports-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _mutate(self, run_id: str, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """读-改-原子写在同一个锁内完成；run 不存在时返回 None。"""
        with self._lock:
            data = self._read()
            rec = data.get(run_id)
            if rec is None:
                return None
            result = fn(self._ensure_shape(rec))
            self._write(data)
            return result

    @staticmethod
    def _ensure_shape(rec: dict[str, Any]) -> dict[str, Any]:
        """兼容旧记录：补齐 progress / artifacts / updated_at（仅内存补齐，下次写盘固化）。"""
        if not isinstance(rec.get("progress"), dict):
            rec["progress"] = new_progress()
        if not isinstance(rec.get("artifacts"), dict):
            rec["artifacts"] = new_artifacts()
        rec.setdefault("updated_at", rec.get("created_at") or now())
        sync_progress(rec)  # 旧记录首次读取时把 stage/status 映射进 progress
        return rec

    # ---- 对外 API ----

    def create(self, run_id: str, intent: str, depth: str, model: str) -> dict[str, Any]:
        with self._lock:
            data = self._read()
            if run_id not in data:
                data[run_id] = new_run(run_id, intent, depth, model)
                self._write(data)
            return self._ensure_shape(data[run_id])

    def get(self, run_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            rec = self._read().get(run_id)
            return self._ensure_shape(rec) if rec else None

    def list(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            data = self._read()
            items = [
                self._ensure_shape(r)
                for r in data.values()
                if isinstance(r, dict)
            ]
        items.sort(key=lambda r: (r.get("created_at") or ""), reverse=True)
        return items[:limit]

    def delete(self, run_id: str) -> bool:
        with self._lock:
            data = self._read()
            if run_id not in data:
                return False
            del data[run_id]
            self._write(data)
            return True

    def update(self, run_id: str, *, note: str = "", **fields: Any) -> Optional[dict[str, Any]]:
        """更新字段并实时落盘；stage/status 变化自动同步 progress 并记一条历史。"""
        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            rec.update(fields)
            rec["updated_at"] = now()
            sync_progress(rec, note)
            return rec

        return self._mutate(run_id, mutate)

    def record_progress(self, run_id: str, stage: str, note: str = "") -> Optional[dict[str, Any]]:
        """记录运行中的实时进度（ researcher / multi_agents 的阶段回调）。"""
        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            rec["updated_at"] = now()
            record_step(rec, stage, note)
            return rec

        return self._mutate(run_id, mutate)

    def record_collect_done(self, run_id: str, query: str, summary: str = "") -> Optional[dict[str, Any]]:
        """登记一条已完成的检索子任务（去重、实时落盘），并保存搜到的内容摘要。

        collect_done: 已完成子任务文本列表（前端据此恢复打勾态）；
        collect_summaries: {子任务文本: 摘要}（前端据此恢复「搜到了 xx」子行）。
        与 plan/sources/outline 走同一套 run 记录持久化，刷新/切换会话不丢失。
        """
        q = (query or "").strip()
        if not q:
            return None

        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            done = rec.get("collect_done")
            if not isinstance(done, list):
                done = []
            if q not in done:
                done.append(q)
                rec["collect_done"] = done
            if summary:
                summaries = rec.get("collect_summaries")
                if not isinstance(summaries, dict):
                    summaries = {}
                summaries[q] = summary
                rec["collect_summaries"] = summaries
            rec["updated_at"] = now()
            return rec

        return self._mutate(run_id, mutate)

    def record_sources(self, run_id: str, sources: List[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """检索中实时追加来源（按 url 去重、即时落盘），供刷新后恢复文献卡片。

        注：参数注解用 typing.List——类体内置名 list 已被下方同名方法遮蔽，
        直接写 list[...] 会在类定义时对方法做下标而报 TypeError。

        research 阶段结束后 run_stage_research 会用全量列表覆盖 rec["sources"]，
        此处只负责「过程中的增量」，让中途刷新也能看到已检索到的文献。
        """
        if not sources:
            return None

        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            cur = rec.get("sources")
            if not isinstance(cur, list):
                cur = []
            seen = {str(s.get("url") or "") for s in cur if isinstance(s, dict)}
            added = 0
            for s in sources:
                if not isinstance(s, dict):
                    continue
                u = str(s.get("url") or "").strip()
                if not u or u in seen:
                    continue
                seen.add(u)
                cur.append({"title": str(s.get("title") or u), "url": u})
                added += 1
            if added:
                rec["sources"] = cur
                rec["updated_at"] = now()
            return rec

        return self._mutate(run_id, mutate)

    def register_artifact(
        self, run_id: str, name: str, kind: str, stage: str, ref: str, **extra: Any
    ) -> Optional[dict[str, Any]]:
        """登记一个中间产物（内容本体在兼容层字段或 ref 指向的文件）。实时落盘。"""
        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            rec.setdefault("artifacts", new_artifacts())[name] = make_artifact(
                kind, stage, ref, **extra
            )
            rec["updated_at"] = now()
            return rec

        return self._mutate(run_id, mutate)

    def append_hitl_event(
        self, run_id: str, *, stage: str, action: str, feedback: str = ""
    ) -> Optional[dict[str, Any]]:
        """追加一条人工审批事件（阶段 / 动作 / 用户输入）。

        同一阶段可以有多条（多次确认或多次打回），全部保留、不去重。
        """

        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            events = rec.setdefault("hitl_events", [])
            events.append(
                {
                    "at": now(),
                    "stage": stage,
                    "stage_label": HITL_STAGE_LABELS.get(stage, stage),
                    "action": action,  # confirm / retry
                    "feedback": feedback or "",
                }
            )
            rec["updated_at"] = now()
            return rec

        return self._mutate(run_id, mutate)

    def append_followup(
        self,
        run_id: str,
        *,
        question: str,
        answer: str,
        model: str = "",
        thread: str = "",
    ) -> Optional[dict[str, Any]]:
        """追加一条追问记录（问题 + 回答），归属到某个会话（thread）。"""
        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            rec.setdefault("followups", []).append(
                {
                    "question": question,
                    "answer": answer,
                    "model": model,
                    "thread": thread,
                    "time": now(),
                }
            )
            rec["updated_at"] = now()
            return rec

        return self._mutate(run_id, mutate)

    def replace_followup(
        self,
        run_id: str,
        index: int,
        *,
        question: str,
        answer: str,
        model: str = "",
        thread: str = "",
    ) -> Optional[dict[str, Any]]:
        """按索引替换一条追问记录（编辑后重新生成）。"""
        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            items = rec.setdefault("followups", [])
            if 0 <= index < len(items):
                items[index] = {
                    "question": question,
                    "answer": answer,
                    "model": model,
                    "thread": thread,
                    "time": now(),
                }
                rec["updated_at"] = now()
            return rec

        return self._mutate(run_id, mutate)

    def remove_followup(self, run_id: str, index: int) -> Optional[dict[str, Any]]:
        """按索引删除一条追问记录。"""
        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            items = rec.setdefault("followups", [])
            if 0 <= index < len(items):
                items.pop(index)
                rec["updated_at"] = now()
            return rec

        return self._mutate(run_id, mutate)

    def state_view(self, run_id: str) -> Optional[dict[str, Any]]:
        """结构化全局状态视图。"""
        rec = self.get(run_id)
        return state_view(rec) if rec else None


# 全局单例（由 main.py 创建后注入）
_store: Optional[RunStore] = None


def get_store() -> RunStore:
    if _store is None:
        raise RuntimeError("RunStore 未初始化，请先调用 init_store()")
    return _store


def init_store(path: str) -> None:
    global _store
    _store = RunStore(path)
