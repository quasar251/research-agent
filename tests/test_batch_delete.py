"""批量删除调研会话：RunStore.delete_many + POST /research/batch-delete。

覆盖三件事：
1. 只删选中的 run，未选中的保留；
2. 不存在的 run_id 幂等跳过（missing 回给前端，便于提示）；
3. 删除同时清理子表（artifacts 等），不会留下孤儿记录。
"""
import os
import tempfile

os.environ["REPORT_STORE_PATH"] = os.path.join(tempfile.mkdtemp(), "reports.json")

from backend.api.app import create_app  # noqa: E402
from backend.storage.runs import get_store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


def test_batch_delete_removes_only_selected():
    app = create_app()
    store = get_store()
    for rid in ("b1", "b2", "b3"):
        store.create(rid, f"调研{rid}", "simple", "flash")

    client = TestClient(app)
    resp = client.post(
        "/api/v1/research/batch-delete",
        json={"run_ids": ["b1", "b3", "nope"]},
    )

    assert resp.status_code == 200
    data = resp.json()
    assert data["deleted"] == ["b1", "b3"]
    assert data["count"] == 2
    assert data["missing"] == ["nope"]

    ids = [r["run_id"] for r in store.list(100)]
    assert "b1" not in ids and "b3" not in ids
    assert "b2" in ids


def test_batch_delete_is_idempotent_and_clears_children():
    app = create_app()
    store = get_store()
    store.create("c1", "调研", "simple", "flash")
    store.register_artifact("c1", "plan", "plan", "plan", "plan", dims=4)

    client = TestClient(app)
    first = client.post("/api/v1/research/batch-delete", json={"run_ids": ["c1"]}).json()
    assert first["deleted"] == ["c1"] and first["count"] == 1

    # 重复删除：不报错，计入 missing
    again = client.post("/api/v1/research/batch-delete", json={"run_ids": ["c1"]}).json()
    assert again["deleted"] == [] and again["missing"] == ["c1"]

    # 记录与子表一并清除
    assert store.get("c1") is None
    assert client.get("/api/v1/research/c1/state").status_code == 404


def test_batch_delete_empty_payload():
    app = create_app()
    client = TestClient(app)

    resp = client.post("/api/v1/research/batch-delete", json={"run_ids": []})

    assert resp.status_code == 200
    assert resp.json() == {"deleted": [], "count": 0, "missing": []}
