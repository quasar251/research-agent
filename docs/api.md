# API 契约

> 接口规范：端点、请求/响应 schema、任务状态机、错误码。后端实现见 `backend/api/`（全部挂 `/api/v1` 前缀），前端消费层见 `frontend/realApi.ts`。本文与代码同步（2026-12）。

---

## 1. 端点总览

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/v1/research` | 创建调研任务：`{intent, depth, model}` → `{run_id, status, created_at, intent, depth, model}`（200），**run_id 由后端生成**（uuid4 前 8 位），只落库不执行 |
| GET | `/api/v1/research?limit=N` | 会话列表（默认 30）+ 台账指标（cost/cost_usd/tokens/elapsed/progress…），顺带对 running/pending 会话 `kick_background` 自动续跑 |
| GET | `/api/v1/research/{run_id}` | 查询任务全量记录（report / metrics / stage_data / status），running/pending 同样触发自动续跑 |
| GET | `/api/v1/research/{run_id}/state` | 结构化全局状态（阶段 / 进度 / 产物注册表 / `next_action`） |
| DELETE | `/api/v1/research/{run_id}` | 删除会话（级联清子表） |
| POST | `/api/v1/research/batch-delete` | 批量删除：`{run_ids}` → `{deleted, count, missing}` |
| POST | `/api/v1/research/{run_id}/action` | HITL 审批（confirm / retry）；**只改状态不执行阶段**，响应带 `next_action`（=resume 时前端订阅 `?resume=true`） |
| POST | `/api/v1/research/{run_id}/rating` | 报告评价：`{rating: good|normal|bad}`，覆盖写入（重复评价以最后一次为准） |
| GET | `/api/v1/research/{run_id}/artifacts/{name}` | 下载中间产物（plan / outline / report / sources / context / metrics / review…，以 run 的 `artifacts` 注册表为准） |
| POST | `/api/v1/research/{run_id}/follow` | 追问（非流式，兼容/调试用）：`{question, context?, thread?, replace_index?}` → `{run_id, answer, ok}` |
| POST | `/api/v1/research/{run_id}/follow/stream` | 追问（SSE 流式，主 UI 使用） |
| DELETE | `/api/v1/research/{run_id}/follow/{index}` | 删除指定追问 |
| GET | `/api/v1/research/{run_id}/events` | SSE 流式进度 + **执行入口**；唯一查询参数 `resume: bool`（首次订阅不带 / 审批后与断线重连带 `?resume=true`） |

> 无 `/health` 端点；无旧无前缀兼容路径。`run` 不存在时 REST 返回 404、SSE 返回 `error` 事件（不支持「订阅即创建」）。

---

## 2. 任务状态机

```
pending → running ⇄ waiting_approval → completed
              │
              └──────────► failed
```

| 状态 | 含义 |
|---|---|
| pending | 已创建，尚未订阅执行 |
| running | worker 执行中（无订阅者时后台续跑也是 running） |
| waiting_approval | 停在 HITL 审批点（`awaiting=plan|outline`），或预算/超时收敛后的待人工处置（`awaiting=done`，见 `fallback.md` §6.5） |
| completed | 完成（`done` 事件可带 `degraded` / `partial` 标记） |
| failed | 失败（不可重试错误 / 超时且无产物 / 取消） |

> 勘误：旧版本文的 `unresolved` 终态不存在——缺口通过 run 的 `partial=true` + `degradations[]` + 报告内「信息不足」标注表达，状态机只有上述五值。

`next_action`（`state_view` 派生）：`report`（completed）/ `approval`（waiting_approval）/ `error`（failed）/ `resume`（running|pending）/ `none`。

---

## 3. 端点契约

### 3.1 POST /research（创建任务）

请求：
```json
{ "intent": "调研 AI 智能体行业", "depth": "deep", "model": "flash" }
```

- `depth` 归一化为 `simple|deep`（非 simple 一律 deep）；`model` 校验为 `flash|pro`（非法值回落 flash）。
- `intent` 为空 → `400`。

响应（200）：
```json
{ "run_id": "3f2a9c1d", "status": "pending", "created_at": "2026-12-11T10:00:00", "intent": "…", "depth": "deep", "model": "flash" }
```

语义：**只建记录，不启动执行**（旧文档写 202，实际返回 200）。执行入口是首次 `GET .../events` 订阅（见 `api-integration.md` §2.3）。

### 3.2 GET /api/v1/research/{run_id}（查询）

返回整条 run 记录（字段表见 `state.md` §2.2）：未完成为 `{run_id, status, stage, progress, …}`；已完成额外含 `report`（结构化 RealReport）、`metrics`、`stage_data`。`status=waiting_approval` 时 `awaiting` 指出待确认节点（plan / outline / done，旧字段名 `approval_hint` 不存在）。

### 3.3 GET /api/v1/research/{run_id}/events（SSE 进度）

事件行格式 `data: {json}\n\n`，事件类型由 `stages/event_emitter.py` 定义：

| 事件 | 载荷 | 说明 |
|---|---|---|
| `{"type":"stage","stage"}` | stage ∈ align/collect/synthesize | 展示阶段切换 |
| `{"type":"approval","hint","data","stage_seconds"}` | hint ∈ plan/outline | HITL 审批点，data 为待审内容（StageData） |
| `{"type":"progress","data"}` | `data.kind` ∈ subquery_start / subquery_done / collect_timing / collect_partial / gap_refetch / gap_refetch_done / memory | 检索里程碑实时推送 |
| `{"type":"review","data"}` | `data.kind=="review"` 时 type 变为 review | 审查过程逐项点亮 |
| `{"type":"done","degraded?","partial?","hint?"}` | 终态标记正交（见 `fallback.md` §1） | 完成 |
| `{"type":"error","message"}` | message 经脱敏 | 失败 |

> 勘误：旧版本文的 `data: {"node": "align"}` 与 `data: [DONE]` 哨兵不是实际协议。无 `[DONE]`，流在 done/approval/error 后由服务端关闭。

### 3.4 POST /api/v1/research/{run_id}/action（HITL 审批）

请求：
```json
{ "action": "confirm" }
```
或
```json
{ "action": "retry", "feedback": "补充海外市场分析" }
```

响应：`{run_id, status: "running", stage, next_action}`；`next_action=="resume"` 时前端订阅 `GET .../events?resume=true` 继续推进。run 不存在 → `404`；非法 action → `400`。

> 非 `waiting_approval` 状态下发 action 不报 409：代码只改状态（confirm 解审批锁、retry 拨回 stage），由 worker 按 `run.stage` 决定实际执行，天然幂等。

---

## 4. 错误码

当前实现只使用：

| HTTP | 场景 |
|---|---|
| 400 | 参数非法（intent / question 为空、非法 rating、非法 action） |
| 404 | run / artifact / followup 不存在 |

执行期错误不走 HTTP：SSE 推脱敏后的 `error` 事件并落 `run.error` / `status=failed`。

> 勘误：旧版本文列出的 401 / 409 / 429 / 500 / 503 业务码（AUTH_FAILED / WRONG_STATE / RATE_LIMITED / CIRCUIT_OPEN）均未实现——LLM 鉴权失败 / 熔断发生在后台 worker 内，以 error 事件 + failed 状态呈现，不映射为 REST 状态码。

---

## 5. 幂等与版本

- **run 级幂等**：run_id 服务端生成即幂等键；worker 重入按 `run.stage` 续跑不重复建台账。`Idempotency-Key` 头**未实现**。
- **版本**：路径前缀 `/v1` 唯一版本位；`X-Api-Version` 头未实现。
- **分页**：列表仅 `limit` 参数；`cursor` 分页未实现。
