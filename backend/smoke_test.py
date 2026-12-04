"""HTTP 层冒烟测试：验证 REST + SSE 端点的基本可用性。

阶段 1（大纲）不消耗 API，可离线测试；
阶段 2（完整研究）需 OPENAI_API_KEY / TAVILY_API_KEY，此处跳过。

运行：python backend/smoke_test.py
"""
import os
import sys

# 让 `backend.*` 可导入（支持 `python backend/smoke_test.py` 直接运行）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.api.app import create_app
from starlette.testclient import TestClient

app = create_app()
client = TestClient(app)

print("=== 适配层冒烟测试 ===\n")

# 测试 1: list runs（空列表）
r = client.get("/api/v1/research?limit=5")
print(f"[GET /research] {r.status_code} → {r.json()}")

# 测试 2: 创建会话（run_id 由后端生成）→ SSE 阶段 1（大纲生成 + approval）
r = client.post("/api/v1/research", json={"intent": "AI行业调研", "depth": "simple", "model": "flash"})
run_id = r.json()["run_id"]
print(f"\n[POST /research] {r.status_code} → run_id={run_id}")
print("[GET /research/{run_id}/events] SSE 事件流:")
with client.stream(
    "GET",
    f"/api/v1/research/{run_id}/events",
) as resp:
    print(f"  HTTP {resp.status_code}")
    for line in resp.iter_lines():
        if line:
            print(f"  | {line}")

# 测试 3: get run（应处于 waiting_approval）
r = client.get(f"/api/v1/research/{run_id}")
data = r.json()
print(f"\n[GET /research/{run_id}] {r.status_code} → status={data.get('status')}")

# 测试 4: list runs（应含 smoke01）
r = client.get("/api/v1/research?limit=5")
items = r.json().get("items", [])
print(f"\n[GET /research] {r.status_code} → {len(items)} 条记录")
for it in items:
    print(f"  - {it['run_id']} {it['status']} {it['intent']}")

# 测试 5: delete run
r = client.delete(f"/api/v1/research/{run_id}")
print(f"\n[DELETE /research/{run_id}] {r.status_code} → {r.json()}")

# 测试 6: follow（无 report 时降级）
r = client.post(f"/api/v1/research/{run_id}/follow", json={"question": "测试追问"})
print(f"\n[POST /research/{run_id}/follow] {r.status_code} → {r.json()}")

print("\n=== 冒烟测试完成 ===")
print("注：阶段 2（action confirm）需 API key，未测试。")
