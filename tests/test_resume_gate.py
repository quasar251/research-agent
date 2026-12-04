"""断点续跑离线测试：审批门控不被 resume 绕过；/state 可驱动卡片恢复。"""
import os
import tempfile

os.environ["REPORT_STORE_PATH"] = os.path.join(tempfile.mkdtemp(), "reports.json")

from backend.api.app import create_app  # noqa: E402
from backend.storage.runs import get_store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


def test_state_endpoint_drives_card_click():
    app = create_app()
    store = get_store()
    store.create("card1", "储能行业调研", "simple", "flash")
    store.register_artifact("card1", "plan", "plan", "plan", "plan", dims=4)

    client = TestClient(app)
    state = client.get("/api/v1/research/card1/state").json()
    assert state["next_action"] == "resume"
    assert state["meta"]["intent"] == "储能行业调研"
    assert state["artifacts"]["plan"]["ref"] == "plan"

    summary = client.get("/api/v1/research?limit=5").json()["items"][0]
    assert summary["stage"] == "plan"
    assert "plan" in summary["artifacts"]


def test_resume_replays_approval_without_running_next_stage():
    app = create_app()
    store = get_store()
    store.create("gate1", "测试审批门控", "simple", "flash")
    store.update(
        "gate1",
        stage="research",           # 下一阶段是检索
        awaiting="plan",
        status="waiting_approval",
        stage_data={"kind": "plan", "dims": ["A"]},
    )

    client = TestClient(app)
    assert client.get("/api/v1/research/gate1/state").json()["next_action"] == "approval"

    # 若 resume 绕过门控启动 worker，这里会进入真实 LLM 检索而无法快速返回
    with client.stream("GET", "/api/v1/research/gate1/events?resume=true") as resp:
        lines = [line for line in resp.iter_lines() if line]

    assert any('"type": "approval"' in line or '"type":"approval"' in line for line in lines)
    rec = store.get("gate1")
    assert rec["status"] == "waiting_approval"   # 未被推进
    assert rec["stage"] == "research"            # 未跳过用户确认


def test_hitl_interventions_are_recorded_for_final_panel():
    app = create_app()
    store = get_store()
    store.create("hitl1", "HITL 记录", "simple", "flash")
    store.update(
        "hitl1", stage="research", awaiting="plan",
        status="waiting_approval", stage_data={"kind": "plan"},
    )

    client = TestClient(app)
    # 先打回（awaiting 仍是 plan → 反馈落到 plan_feedback），再确认
    assert client.post("/api/v1/research/hitl1/action", json={"action": "retry", "feedback": "补充维度"}).status_code == 200
    assert client.post("/api/v1/research/hitl1/action", json={"action": "confirm"}).status_code == 200

    state = client.get("/api/v1/research/hitl1/state").json()
    notes = [h.get("note", "") for h in state["progress"]["history"]]
    assert any("用户确认" in n for n in notes)          # 确认记录
    assert any("用户打回" in n for n in notes)          # 打回记录
    assert store.get("hitl1")["plan_feedback"] == "补充维度"
