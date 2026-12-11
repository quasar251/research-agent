"""会话状态存储：SQLite 单文件（默认 data/research.db）。

表结构
------
runs              会话主表：标量列 + 结构化 JSON 列（plan / outline / sources / report ...）
artifacts         中间产物注册表（run_id + name 联合主键）
followups         追问记录（run_id + idx）
hitl_events       人工审批事件（阶段 / 动作 / 用户输入）
progress_history  阶段历史
contexts          研究上下文（检索素材）
meta              键值元数据（迁移标记等）

设计要点
--------
- 对外仍返回与旧 JSON 存储完全一致的「扁平 record」，前端 / API 契约不变。
- 写入走 BEGIN IMMEDIATE 事务（单连接 + RLock 串行），并发更新不会丢写；
  只改一行，不再全量重写整个文件。
- 旧版 data/reports.json 仅作迁移源：已导入过的记录不重复导入（界面删掉的不会被复活），
  迁移之后才出现在旧 JSON 里的记录会被补录进来；文件本身保留作备份。
"""
import json
import os
import sqlite3
import threading
from typing import Any, Callable, List, Optional

from .schema import (
    HITL_STAGE_LABELS,
    STAGE_LABELS,
    add_history,
    make_artifact,
    new_artifacts,
    new_progress,
    new_run,
    now,
    record_step,
    state_view,
    sync_progress,
)

# 标量列（直接对应 record 顶层字段）
_SCALAR_COLUMNS = (
    "status",
    "intent",
    "depth",
    "model",
    "stage",
    "awaiting",
    "error",
    "created_at",
    "updated_at",
    "costs",
    "elapsed_seconds",
    "plan_feedback",
    "outline_feedback",
    "review_feedback",
    "review_rounds",
    "gap_rounds",
)

# 结构化 JSON 列（内容本体仍在这里，artifacts 只登记索引）
_JSON_COLUMNS = (
    "plan",
    "outline",
    "sources",
    "stage_data",
    "report",
    "metrics",
    "stage_seconds",
    "collect_done",
    "collect_summaries",
    "review",
    "gap_targets",
    "memory",
)

# record 顶层键 → 表列映射之外的所有键（extra 列兜底，保证新增字段不丢）
_KNOWN_KEYS = set(_SCALAR_COLUMNS) | set(_JSON_COLUMNS) | {
    "run_id",
    "progress",
    "artifacts",
    "followups",
    "hitl_events",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id             TEXT PRIMARY KEY NOT NULL,
    status             TEXT,
    intent             TEXT,
    depth              TEXT,
    model              TEXT,
    stage              TEXT,
    awaiting           TEXT,
    error              TEXT,
    created_at         TEXT,
    updated_at         TEXT,
    costs              REAL DEFAULT 0,
    elapsed_seconds    REAL DEFAULT 0,
    plan_feedback      TEXT DEFAULT '',
    outline_feedback   TEXT DEFAULT '',
    plan               TEXT,
    outline            TEXT,
    sources            TEXT,
    stage_data         TEXT,
    report             TEXT,
    metrics            TEXT,
    stage_seconds      TEXT,
    collect_done       TEXT,
    collect_summaries  TEXT,
    review             TEXT,
    review_feedback    TEXT DEFAULT '',
    review_rounds      INTEGER DEFAULT 0,
    gap_rounds         INTEGER DEFAULT 0,
    gap_targets        TEXT,
    memory             TEXT,
    progress_stage     TEXT,
    progress_phase     TEXT,
    progress_label     TEXT,
    progress_status    TEXT,
    progress_percent   REAL DEFAULT 0,
    progress_updated_at TEXT,
    extra              TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);

CREATE TABLE IF NOT EXISTS artifacts (
    run_id      TEXT NOT NULL,
    name        TEXT NOT NULL,
    kind        TEXT,
    stage       TEXT,
    stage_label TEXT,
    ref         TEXT,
    created_at  TEXT,
    extra       TEXT,
    PRIMARY KEY (run_id, name)
);

CREATE TABLE IF NOT EXISTS followups (
    run_id   TEXT NOT NULL,
    idx      INTEGER NOT NULL,
    question TEXT,
    answer   TEXT,
    model    TEXT,
    thread   TEXT,
    time     TEXT,
    PRIMARY KEY (run_id, idx)
);

CREATE TABLE IF NOT EXISTS hitl_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    at          TEXT,
    stage       TEXT,
    stage_label TEXT,
    action      TEXT,
    feedback    TEXT
);
CREATE INDEX IF NOT EXISTS idx_hitl_run ON hitl_events(run_id, id);

CREATE TABLE IF NOT EXISTS progress_history (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id  TEXT NOT NULL,
    at      TEXT,
    stage   TEXT,
    label   TEXT,
    status  TEXT,
    percent REAL,
    note    TEXT
);
CREATE INDEX IF NOT EXISTS idx_hist_run ON progress_history(run_id, id);

CREATE TABLE IF NOT EXISTS contexts (
    run_id     TEXT PRIMARY KEY,
    content    TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS research_memory (
    fp          TEXT PRIMARY KEY,
    topic       TEXT,
    run_id      TEXT,
    payload     TEXT,
    created_at  TEXT,
    updated_at  TEXT
);
"""


def _dumps(value: Any) -> Optional[str]:
    """结构化值 → JSON 文本（None 原样返回）。"""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _loads(raw: Optional[str], default: Any = None) -> Any:
    """JSON 文本 → 结构化值（空值返回 default）。"""
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


class RunStore:
    """run 记录的全局状态管理器（SQLite + 线程安全 + 事务写）。"""

    def __init__(
        self,
        path: str,
        legacy_paths: Optional[List[str]] = None,
    ):
        """
        path：SQLite 文件路径。
             兼容旧的 .json 路径 —— 自动改用同名 .db，并把该 json 当作迁移源。
        legacy_paths：额外的旧 JSON 迁移源（按顺序尝试，只导入第一个存在的）。
        """
        raw = str(path)
        self.legacy_path: Optional[str] = None
        if raw.endswith(".json"):
            self.legacy_path = raw
            self.path = raw[: -len(".json")] + ".db"
        else:
            self.path = raw
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        # 记忆主题列表进程内缓存（写少读多，save/delete 时失效）
        self._memory_topics_cache: Optional[List[dict[str, str]]] = None

        parent = os.path.dirname(self.path) or "."
        os.makedirs(parent, exist_ok=True)
        self._ensure_schema()

        # 一次性导入旧 JSON 记录（含研究上下文）
        candidates = list(legacy_paths or [])
        if self.legacy_path:
            candidates.insert(0, self.legacy_path)
        self._import_legacy(candidates)

    # ---- 连接与建表 ----

    def _conn_or_create(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
            self._conn = conn
        return self._conn

    def _ensure_schema(self) -> None:
        with self._lock:
            conn = self._conn_or_create()
            conn.executescript(_SCHEMA)
            conn.commit()
            self._migrate_review_columns(conn)
            self._migrate_gap_columns(conn)
            self._migrate_memory_columns(conn)

    def _migrate_memory_columns(self, conn: sqlite3.Connection) -> None:
        """为旧库幂等补齐 memory 列（跨会话调研记忆摘要，新库建表已含）。"""
        if self._meta_get("memory_cols_v1"):
            return
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "memory" not in cols:
            try:
                conn.execute("ALTER TABLE runs ADD COLUMN memory TEXT")
            except sqlite3.OperationalError:
                pass
        conn.commit()
        self._meta_set("memory_cols_v1", "1")

    def _migrate_gap_columns(self, conn: sqlite3.Connection) -> None:
        """为旧库幂等补齐 gap_rounds / gap_targets 列（回流式重检索，新库建表已含）。"""
        if self._meta_get("gap_cols_v1"):
            return
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        adds = [
            ("gap_rounds", "INTEGER DEFAULT 0"),
            ("gap_targets", "TEXT"),
        ]
        for name, decl in adds:
            if name in cols:
                continue
            try:
                conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError:
                pass
        conn.commit()
        self._meta_set("gap_cols_v1", "1")

    def _migrate_review_columns(self, conn: sqlite3.Connection) -> None:
        """为旧库幂等补齐 review / review_feedback / review_rounds 列（新库建表已含）。"""
        if self._meta_get("review_cols_v1"):
            return
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        adds = [
            ("review", "TEXT"),
            ("review_feedback", "TEXT DEFAULT ''"),
            ("review_rounds", "INTEGER DEFAULT 0"),
        ]
        for name, decl in adds:
            if name in cols:
                continue
            try:
                conn.execute(f"ALTER TABLE runs ADD COLUMN {name} {decl}")
            except sqlite3.OperationalError:
                # 列已存在（并发或重复迁移）：忽略
                pass
        conn.commit()
        self._meta_set("review_cols_v1", "1")

    def close(self) -> None:
        """关闭连接（顺带把 WAL 落回主库文件，避免残留大 -wal 文件）。"""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.commit()
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                self._conn.close()
                self._conn = None

    # ---- 旧 JSON 迁移（一次性） ----

    def _meta_get(self, key: str) -> Optional[str]:
        conn = self._conn_or_create()
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def _meta_set(self, key: str, value: str) -> None:
        conn = self._conn_or_create()
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()

    def _import_legacy(self, candidates: List[str]) -> None:
        """把旧 JSON 存储里的记录并入 SQLite。

        规则：SQLite 是唯一事实源。
        - 已经导入过的 run_id 不再重复导入（界面里删掉的记录不会被复活）；
        - 迁移之后才出现在旧 JSON 里的 run（例如老后端进程还在跑）会被补录进来。
        旧 JSON 导入后仅作备份。
        """
        if not candidates:
            return
        with self._lock:
            conn = self._conn_or_create()
            seen = set(_loads(self._meta_get("legacy_imported_runs"), []) or [])
            for path in candidates:
                if not path or not os.path.exists(path):
                    continue
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict) or not data:
                    continue
                known = {
                    r["run_id"]
                    for r in conn.execute("SELECT run_id FROM runs").fetchall()
                }
                missing = [
                    rid for rid in data if rid not in known and rid not in seen
                ]
                if missing:
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        for run_id in missing:
                            rec = data.get(run_id)
                            if not isinstance(rec, dict):
                                continue
                            rec = dict(rec)
                            rec.setdefault("run_id", run_id)
                            rec = self._ensure_shape(rec)
                            self._save(conn, rec, None)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                    # 研究上下文（旧的 md 文件）：对所有 run 补齐（幂等）
                    self._import_legacy_contexts(conn, list(data.keys()))
                    print(
                        f"[store] 已从 {path} 补录 {len(missing)} 条历史记录到 SQLite（{self.path}）"
                    )
                # 记账：这些 run_id 已处理过，之后不再重复导入
                seen.update(data.keys())
                self._meta_set(
                    "legacy_imported_runs",
                    json.dumps(sorted(seen), ensure_ascii=False),
                )
                self._meta_set(
                    "legacy_imported",
                    json.dumps(
                        {"path": path, "at": now(), "runs": len(data)}, ensure_ascii=False
                    ),
                )
                return

    def _import_legacy_contexts(self, conn: sqlite3.Connection, run_ids: List[str]) -> None:
        """旧版研究上下文存在 data/contexts/{run_id}.md，一并导入 contexts 表。"""
        ctx_dir = os.path.join("data", "contexts")
        if not os.path.isdir(ctx_dir):
            return
        imported = 0
        for run_id in run_ids:
            path = os.path.join(ctx_dir, f"{run_id}.md")
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read()
            except OSError:
                continue
            if not content:
                continue
            conn.execute(
                "INSERT INTO contexts(run_id, content, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET content = excluded.content, "
                "updated_at = excluded.updated_at",
                (run_id, content, now()),
            )
            imported += 1
        if imported:
            conn.commit()
            print(f"[store] 已迁移 {imported} 份研究上下文到 SQLite")

    # ---- 行 ↔ record ----

    @staticmethod
    def _to_row(rec: dict[str, Any]) -> dict[str, Any]:
        row: dict[str, Any] = {"run_id": rec.get("run_id")}
        for col in _SCALAR_COLUMNS:
            row[col] = rec.get(col)
        row["costs"] = float(rec.get("costs") or 0.0)
        row["elapsed_seconds"] = float(rec.get("elapsed_seconds") or 0.0)
        row["review_rounds"] = int(rec.get("review_rounds") or 0)
        row["gap_rounds"] = int(rec.get("gap_rounds") or 0)
        for col in _JSON_COLUMNS:
            row[col] = _dumps(rec.get(col))
        progress = rec.get("progress") or {}
        row["progress_stage"] = progress.get("stage")
        row["progress_phase"] = progress.get("phase")
        row["progress_label"] = progress.get("label")
        row["progress_status"] = progress.get("status")
        row["progress_percent"] = float(progress.get("percent") or 0.0)
        row["progress_updated_at"] = progress.get("updated_at")
        extra = {k: v for k, v in rec.items() if k not in _KNOWN_KEYS}
        row["extra"] = _dumps(extra) if extra else None
        return row

    @staticmethod
    def _from_row(row: sqlite3.Row, children: dict[str, Any]) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "run_id": row["run_id"],
            "status": row["status"],
            "intent": row["intent"],
            "depth": row["depth"],
            "model": row["model"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "stage": row["stage"],
            "awaiting": row["awaiting"],
            "plan": _loads(row["plan"]),
            "outline": _loads(row["outline"]),
            "sources": _loads(row["sources"]),
            "stage_data": _loads(row["stage_data"]),
            "report": _loads(row["report"]),
            "metrics": _loads(row["metrics"]),
            "costs": float(row["costs"] or 0.0),
            "stage_seconds": _loads(row["stage_seconds"], {}) or {},
            "elapsed_seconds": float(row["elapsed_seconds"] or 0.0),
            "plan_feedback": row["plan_feedback"] or "",
            "outline_feedback": row["outline_feedback"] or "",
            "review": _loads(row["review"]),
            "review_feedback": row["review_feedback"] or "",
            "review_rounds": int(row["review_rounds"] or 0),
            "gap_rounds": int(row["gap_rounds"] or 0),
            "gap_targets": _loads(row["gap_targets"]),
            "memory": _loads(row["memory"]),
            "hitl_events": children.get("hitl_events") or [],
            "followups": children.get("followups") or [],
            "error": row["error"],
            "progress": {
                "stage": row["progress_stage"] or row["stage"],
                "phase": row["progress_phase"] or row["progress_stage"] or row["stage"],
                "label": row["progress_label"] or STAGE_LABELS.get(row["stage"] or "", ""),
                "status": row["progress_status"] or row["status"],
                "percent": float(row["progress_percent"] or 0.0),
                "history": children.get("history") or [],
                "updated_at": row["progress_updated_at"],
            },
            "artifacts": children.get("artifacts") or {},
        }
        extra = _loads(row["extra"], {}) or {}
        for key, value in extra.items():
            rec.setdefault(key, value)
        return rec

    # ---- 子表读写 ----

    @staticmethod
    def _load_children(conn: sqlite3.Connection, run_ids: List[str]) -> dict[str, dict[str, Any]]:
        """批量读取若干 run 的子表数据（artifacts / followups / hitl_events / history）。"""
        out: dict[str, dict[str, Any]] = {
            rid: {"artifacts": {}, "followups": [], "hitl_events": [], "history": []}
            for rid in run_ids
        }
        if not run_ids:
            return out
        marks = ",".join("?" * len(run_ids))

        for row in conn.execute(
            f"SELECT * FROM artifacts WHERE run_id IN ({marks}) ORDER BY run_id, name", run_ids
        ):
            entry = {
                "kind": row["kind"],
                "stage": row["stage"],
                "stage_label": row["stage_label"],
                "ref": row["ref"],
                "created_at": row["created_at"],
            }
            entry.update(_loads(row["extra"], {}) or {})
            out[row["run_id"]]["artifacts"][row["name"]] = entry

        for row in conn.execute(
            f"SELECT * FROM followups WHERE run_id IN ({marks}) ORDER BY run_id, idx", run_ids
        ):
            out[row["run_id"]]["followups"].append(
                {
                    "question": row["question"] or "",
                    "answer": row["answer"] or "",
                    "model": row["model"] or "",
                    "thread": row["thread"] or "",
                    "time": row["time"] or "",
                }
            )

        for row in conn.execute(
            f"SELECT * FROM hitl_events WHERE run_id IN ({marks}) ORDER BY run_id, id", run_ids
        ):
            out[row["run_id"]]["hitl_events"].append(
                {
                    "at": row["at"] or "",
                    "stage": row["stage"] or "",
                    "stage_label": row["stage_label"] or "",
                    "action": row["action"] or "",
                    "feedback": row["feedback"] or "",
                }
            )

        for row in conn.execute(
            f"SELECT * FROM progress_history WHERE run_id IN ({marks}) ORDER BY run_id, id", run_ids
        ):
            out[row["run_id"]]["history"].append(
                {
                    "stage": row["stage"] or "",
                    "label": row["label"] or "",
                    "status": row["status"] or "",
                    "percent": float(row["percent"] or 0.0),
                    "at": row["at"] or "",
                    "note": row["note"] or "",
                }
            )
        return out

    def _save(
        self,
        conn: sqlite3.Connection,
        rec: dict[str, Any],
        snapshot: Optional[dict[str, Any]],
    ) -> None:
        """把 record 写回数据库（runs 行 upsert + 变化的子表整体重写）。"""
        row = self._to_row(rec)
        cols = list(row.keys())
        placeholders = ",".join("?" * len(cols))
        conn.execute(
            f"INSERT INTO runs ({','.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(run_id) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in cols if c != "run_id"),
            [row[c] for c in cols],
        )

        run_id = rec["run_id"]
        old = snapshot or {"artifacts": {}, "followups": [], "hitl_events": [], "history": []}

        # artifacts：整体重写（数量少，且允许删除）
        if rec.get("artifacts") != old.get("artifacts"):
            conn.execute("DELETE FROM artifacts WHERE run_id = ?", (run_id,))
            for name, entry in (rec.get("artifacts") or {}).items():
                extra = {
                    k: v
                    for k, v in (entry or {}).items()
                    if k not in ("kind", "stage", "stage_label", "ref", "created_at")
                }
                conn.execute(
                    "INSERT INTO artifacts(run_id, name, kind, stage, stage_label, ref, created_at, extra)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        name,
                        entry.get("kind"),
                        entry.get("stage"),
                        entry.get("stage_label"),
                        entry.get("ref"),
                        entry.get("created_at"),
                        _dumps(extra) if extra else None,
                    ),
                )

        # followups：整体重写（支持按索引替换 / 删除）
        if rec.get("followups") != old.get("followups"):
            conn.execute("DELETE FROM followups WHERE run_id = ?", (run_id,))
            for idx, item in enumerate(rec.get("followups") or []):
                conn.execute(
                    "INSERT INTO followups(run_id, idx, question, answer, model, thread, time)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        idx,
                        item.get("question") or "",
                        item.get("answer") or "",
                        item.get("model") or "",
                        item.get("thread") or "",
                        item.get("time") or "",
                    ),
                )

        # hitl_events：追加式，按当前顺序整体重写
        if rec.get("hitl_events") != old.get("hitl_events"):
            conn.execute("DELETE FROM hitl_events WHERE run_id = ?", (run_id,))
            for item in rec.get("hitl_events") or []:
                conn.execute(
                    "INSERT INTO hitl_events(run_id, at, stage, stage_label, action, feedback)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        item.get("at") or "",
                        item.get("stage") or "",
                        item.get("stage_label") or "",
                        item.get("action") or "",
                        item.get("feedback") or "",
                    ),
                )

        # progress.history：追加式（已限长 100），按当前顺序整体重写
        history = (rec.get("progress") or {}).get("history") or []
        if history != old.get("history"):
            conn.execute("DELETE FROM progress_history WHERE run_id = ?", (run_id,))
            for item in history:
                conn.execute(
                    "INSERT INTO progress_history(run_id, at, stage, label, status, percent, note)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        item.get("at") or "",
                        item.get("stage") or "",
                        item.get("label") or "",
                        item.get("status") or "",
                        float(item.get("percent") or 0.0),
                        item.get("note") or "",
                    ),
                )

    # ---- 底层读写（调用方需持有 self._lock） ----

    def _load(self, conn: sqlite3.Connection, run_id: str) -> Optional[dict[str, Any]]:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        children = self._load_children(conn, [run_id])[run_id]
        rec = self._from_row(row, children)
        return self._ensure_shape(rec)

    def _mutate(self, run_id: str, fn: Callable[[dict[str, Any]], Any]) -> Any:
        """读-改-写在一个事务内完成（写锁 + IMMEDIATE 事务，并发不会丢写）。"""
        with self._lock:
            conn = self._conn_or_create()
            try:
                conn.execute("BEGIN IMMEDIATE")
                rec = self._load(conn, run_id)
                if rec is None:
                    conn.rollback()
                    return None
                snapshot = {
                    "artifacts": dict(rec.get("artifacts") or {}),
                    "followups": list(rec.get("followups") or []),
                    "hitl_events": list(rec.get("hitl_events") or []),
                    "history": list((rec.get("progress") or {}).get("history") or []),
                }
                result = fn(rec)
                self._save(conn, rec, snapshot)
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise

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
            conn = self._conn_or_create()
            rec = new_run(run_id, intent, depth, model)
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._save(conn, rec, None)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return rec

    def get(self, run_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_create()
            return self._load(conn, run_id)

    def list(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._conn_or_create()
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            if not rows:
                return []
            run_ids = [r["run_id"] for r in rows]
            children = self._load_children(conn, run_ids)
            return [
                self._ensure_shape(self._from_row(row, children.get(row["run_id"], {})))
                for row in rows
            ]

    def delete(self, run_id: str) -> bool:
        return bool(self.delete_many([run_id]))

    def delete_many(self, run_ids: List[str]) -> List[str]:
        """批量删除会话（单事务，含子表）。

        幂等：不存在 / 已删除的 run_id 直接跳过，不报错。
        返回实际删除的 run_id 列表（保持传入顺序，去重）。
        """
        ids = [rid for rid in dict.fromkeys(run_ids or []) if rid]
        if not ids:
            return []
        deleted: List[str] = []
        with self._lock:
            conn = self._conn_or_create()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for run_id in ids:
                    cur = conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
                    if cur.rowcount <= 0:
                        continue
                    deleted.append(run_id)
                    conn.execute("DELETE FROM artifacts WHERE run_id = ?", (run_id,))
                    conn.execute("DELETE FROM followups WHERE run_id = ?", (run_id,))
                    conn.execute("DELETE FROM hitl_events WHERE run_id = ?", (run_id,))
                    conn.execute("DELETE FROM progress_history WHERE run_id = ?", (run_id,))
                    conn.execute("DELETE FROM contexts WHERE run_id = ?", (run_id,))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return deleted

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

    def update_stage_seconds(
        self, run_id: str, field: str, seconds: float
    ) -> Optional[dict[str, Any]]:
        """把单阶段累计耗时写进 progress.stage_seconds[field]（实时落盘）。

        写入 progress 而非顶层 stage_seconds：stage_view 会把 progress 暴露给前端，
        在线实时计时与断点续跑恢复都从这里读取，口径一致。
        """
        if not field:
            return None

        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            progress = rec.setdefault("progress", new_progress())
            seconds_map = progress.get("stage_seconds")
            if not isinstance(seconds_map, dict):
                seconds_map = {}
            seconds_map[field] = round(float(seconds or 0.0), 1)
            progress["stage_seconds"] = seconds_map
            progress["updated_at"] = now()
            return rec

        return self._mutate(run_id, mutate)

    def record_stage_detail(self, run_id: str, phase: str, detail: str) -> Optional[dict[str, Any]]:
        """把阶段运行中的过程信息（如报告审查进度）落进 progress。

        progress.stage_details[phase]：该阶段最近一次过程文案（重新访问时恢复展示）；
        progress.details[phase]：该阶段过程文案的追加式列表（完整审查/返工过程不丢失）。
        同时写进阶段历史，保证「审查过程」在刷新 / 切换会话后仍然可见。
        """
        text = (detail or "").strip()
        if not text:
            return None

        def mutate(rec: dict[str, Any]) -> dict[str, Any]:
            progress = rec.setdefault("progress", new_progress())
            details = progress.get("details")
            if not isinstance(details, dict):
                details = {}
            lines = details.get(phase)
            if not isinstance(lines, list):
                lines = []
            if not lines or lines[-1] != text:
                lines.append(text)
                details[phase] = lines
            progress["details"] = details
            stage_details = progress.get("stage_details")
            if not isinstance(stage_details, dict):
                stage_details = {}
            stage_details[phase] = text
            progress["stage_details"] = stage_details
            progress["updated_at"] = now()
            add_history(progress, text)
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
        """登记一个中间产物（内容本体在兼容层字段或 ref 指向的表/文件）。实时落盘。"""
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

    # ---- 研究上下文（检索素材） ----

    def set_context(self, run_id: str, content: str) -> None:
        """保存研究上下文（断点续跑 / 大纲生成复用）。"""
        if not run_id or not content:
            return
        with self._lock:
            conn = self._conn_or_create()
            conn.execute(
                "INSERT INTO contexts(run_id, content, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET content = excluded.content, "
                "updated_at = excluded.updated_at",
                (run_id, content, now()),
            )
            conn.commit()

    def get_context(self, run_id: str) -> str:
        """读取研究上下文（不存在返回空串）。"""
        if not run_id:
            return ""
        with self._lock:
            conn = self._conn_or_create()
            row = conn.execute(
                "SELECT content FROM contexts WHERE run_id = ?", (run_id,)
            ).fetchone()
            return (row["content"] if row else "") or ""

    def state_view(self, run_id: str) -> Optional[dict[str, Any]]:
        """结构化全局状态视图。"""
        rec = self.get(run_id)
        return state_view(rec) if rec else None

    # ---- 跨会话调研记忆（已验收运行的来源/证据沉淀） ----

    def save_memory(
        self, fp: str, topic: str, run_id: str, payload: dict[str, Any]
    ) -> None:
        """写入 / 覆盖一条主题记忆（按主题指纹 fp 唯一）。"""
        if not fp:
            return
        with self._lock:
            conn = self._conn_or_create()
            stamp = now()
            conn.execute(
                "INSERT INTO research_memory(fp, topic, run_id, payload, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(fp) DO UPDATE SET topic = excluded.topic, "
                "run_id = excluded.run_id, payload = excluded.payload, "
                "updated_at = excluded.updated_at",
                (fp, topic or "", run_id or "", _dumps(payload), stamp, stamp),
            )
            conn.commit()
            self._memory_topics_cache = None

    def load_memory(self, fp: str) -> Optional[dict[str, Any]]:
        """按主题指纹读取记忆（不存在返回 None）。"""
        if not fp:
            return None
        with self._lock:
            conn = self._conn_or_create()
            row = conn.execute(
                "SELECT payload FROM research_memory WHERE fp = ?", (fp,)
            ).fetchone()
            if row is None:
                return None
            data = _loads(row["payload"], {})
            return data if isinstance(data, dict) else {}

    def delete_memory(self, fp: str) -> bool:
        """撤回一条主题记忆（审查未通过时使用，避免旧结论继续被当作增量依据）。"""
        if not fp:
            return False
        with self._lock:
            conn = self._conn_or_create()
            cur = conn.execute("DELETE FROM research_memory WHERE fp = ?", (fp,))
            conn.commit()
            self._memory_topics_cache = None
            return bool(cur.rowcount)

    def all_memories(self) -> List[dict[str, Any]]:
        """读取全部主题记忆（增量规划做邻近主题召回时使用）。"""
        with self._lock:
            conn = self._conn_or_create()
            rows = conn.execute(
                "SELECT fp, topic, payload FROM research_memory ORDER BY updated_at DESC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                payload = _loads(row["payload"], {})
                if not isinstance(payload, dict):
                    continue
                out.append({"fp": row["fp"], "topic": row["topic"] or "", "payload": payload})
            return out

    def all_memory_topics(self) -> List[dict[str, str]]:
        """轻量读取全部记忆的 fp/topic（不含 payload），供词法匹配用。

        匹配阶段只需要主题字符串，不加载大 payload，避免随记忆数增长的
        JSON 解析开销（all_memories 会全量解析每条 payload，占耗时 90%+）。
        进程内缓存：记忆写少读多，save_memory / delete_memory 时失效。
        """
        with self._lock:
            if self._memory_topics_cache is None:
                conn = self._conn_or_create()
                rows = conn.execute(
                    "SELECT fp, topic FROM research_memory ORDER BY updated_at DESC"
                ).fetchall()
                self._memory_topics_cache = [
                    {"fp": row["fp"], "topic": row["topic"] or ""} for row in rows
                ]
            return list(self._memory_topics_cache)


# 全局单例（由 main.py 创建后注入）
_store: Optional[RunStore] = None


def get_store() -> RunStore:
    if _store is None:
        raise RuntimeError("RunStore 未初始化，请先调用 init_store()")
    return _store


def get_store_optional() -> Optional[RunStore]:
    """未初始化时返回 None（供不依赖服务启动的调用方使用）。"""
    return _store


def init_store(path: str, legacy_paths: Optional[List[str]] = None) -> None:
    global _store
    _store = RunStore(path, legacy_paths=legacy_paths)