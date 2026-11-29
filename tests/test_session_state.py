"""会话全局状态离线测试：不依赖 API key / 网络。"""
import json
from concurrent.futures import ThreadPoolExecutor

from backend.app.store.runs import RunStore
from backend.app.state.schema import STAGE_LABELS


def _store(tmp_path):
    return RunStore(str(tmp_path / "reports.json"))


def test_create_initial_state(tmp_path):
    store = _store(tmp_path)
    rec = store.create("r1", "储能行业调研", "simple", "flash")

    assert rec["run_id"] == "r1"
    assert rec["status"] == "pending"
    assert rec["stage"] == "plan"
    assert rec["progress"]["stage"] == "plan"
    assert rec["progress"]["label"] == STAGE_LABELS["plan"]
    assert rec["progress"]["percent"] == 0.0
    assert rec["artifacts"] == {}
    assert rec["updated_at"]


def test_stage_status_and_artifacts_persist_in_realtime(tmp_path):
    store = _store(tmp_path)
    store.create("r2", "AI 行业调研", "deep", "pro")

    store.update(
        "r2", stage="research", status="waiting_approval",
        awaiting="plan", note="规划完成，等待确认",
    )
    store.record_progress("r2", "collect", "进入检索阶段")
    store.register_artifact("r2", "plan", "plan", "plan", "plan", dims=4, subtasks=4)
    store.register_artifact(
        "r2", "context", "context", "research", "data/contexts/r2.md", chars=1234
    )

    # 用新的 store 实例重新读盘，验证每次调用已即时落盘
    reloaded = _store(tmp_path).get("r2")
    assert reloaded["stage"] == "research"
    assert reloaded["status"] == "waiting_approval"
    assert reloaded["progress"]["phase"] == "collect"
    assert reloaded["progress"]["percent"] == 0.45
    notes = [h["note"] for h in reloaded["progress"]["history"]]
    assert "规划完成，等待确认" in notes
    assert "进入检索阶段" in notes
    assert reloaded["artifacts"]["plan"]["ref"] == "plan"
    assert reloaded["artifacts"]["context"]["ref"] == "data/contexts/r2.md"
    assert reloaded["artifacts"]["context"]["chars"] == 1234


def test_state_view_projection(tmp_path):
    store = _store(tmp_path)
    store.create("r3", "光伏行业调研", "simple", "flash")
    store.update("r3", stage="done", status="completed", note="报告完成")
    store.register_artifact("r3", "report", "report", "report", "report", sections=8)

    view = store.state_view("r3")
    assert view["run_id"] == "r3"
    assert view["status"] == "completed"
    assert view["next_action"] == "report"
    assert view["meta"]["intent"] == "光伏行业调研"
    assert view["progress"]["stage"] == "done"
    assert view["progress"]["percent"] == 1.0
    assert view["progress"]["history"][-1]["note"] == "报告完成"
    assert "report" in view["artifacts"]

    store.update("r3", status="waiting_approval", awaiting="outline")
    assert store.state_view("r3")["next_action"] == "approval"
    store.update("r3", status="failed", error="boom")
    assert store.state_view("r3")["next_action"] == "error"


def test_legacy_record_backfill(tmp_path):
    path = tmp_path / "reports.json"
    legacy = {
        "old1": {
            "run_id": "old1", "status": "completed", "intent": "旧记录",
            "depth": "simple", "model": "flash", "created_at": "2026-01-01T00:00:00",
            "stage": "done", "report": {"topic": "旧"}, "metrics": {},
        }
    }
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    rec = RunStore(str(path)).get("old1")
    assert rec["progress"]["stage"] == "done"
    assert rec["progress"]["label"] == STAGE_LABELS["done"]
    assert rec["artifacts"] == {}
    assert rec["updated_at"]


def test_atomic_write_and_concurrent_updates(tmp_path):
    store = _store(tmp_path)
    store.create("r4", "并发测试", "simple", "flash")

    def register(i):
        store.register_artifact("r4", f"a{i}", "test", "research", f"ref{i}")
        store.record_progress("r4", "collect", f"step{i}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(register, range(40)))

    rec = store.get("r4")
    assert len(rec["artifacts"]) == 40
    assert len([h for h in rec["progress"]["history"] if h["note"].startswith("step")]) == 40
    # 原子写不残留临时文件
    assert not list(tmp_path.glob(".reports-*.tmp"))
