# 前后端接口契约（API Integration）

> 本文是前端（`frontend/`）与后端（`backend/`）之间**当前生效**的接口契约。
> 端点前缀统一为 `/api/v1`；创建与执行分离：`POST` 建会话，`GET .../events` 才是执行入口。

---

## 0. 启动后端

```bash
python backend/serve.py
```

- 监听 `http://127.0.0.1:8000`，交互式文档 `/docs`
- CORS `allow_origins=["*"]`，Vite 5173 可直接跨域调用
- 生产形态：存在 `dist/`（`npm run build` 产物）时，同一进程顺带托管前端，
  并为 History 路由（`/report/:id`、`/research/:id`）提供 SPA fallback；`/api/*` 优先
- 联调自检：`python backend/smoke_test.py`

配置在 `.env`（密钥不进仓库）：`API_KEY`、`BASE_URL`、`MODEL_ID`、`EMBEDDING_*`、`DB_PATH` 等，
由 `backend/config/settings.py` 加载并桥接给能力层。

---

## 1. 职责边界

| 归属 | 职责 |
| --- | --- |
| **前端** | 路由（History 模式）、渲染、DOM 交互、动画、UI 状态、事件绑定 |
| **后端** | 阶段编排（plan/research/outline/report）、检索与写作、证据分级、报告映射、成本计量 |

原则：**前端只「播放」后端真实的调研过程，不自己「演」调研。**

---

## 2. 端点清单

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/research` | 创建会话：`{intent, depth?, model?}` → `{run_id, status, created_at}`，**run_id 由后端生成** |
| GET | `/api/v1/research?limit=N` | 会话列表（侧栏历史 / 控制台） |
| GET | `/api/v1/research/{run_id}` | 单次会话详情（report / metrics / stage_data / status） |
| GET | `/api/v1/research/{run_id}/state` | 结构化全局状态（阶段 / 进度 / 产物注册表 / `next_action`） |
| GET | `/api/v1/research/{run_id}/artifacts/{name}` | 中间产物下载（plan / outline / report / sources / context / metrics / review） |
| DELETE | `/api/v1/research/{run_id}` | 删除会话 |
| POST | `/api/v1/research/{run_id}/action` | HITL 审批（confirm / retry）；**只改状态、不执行阶段**，响应带 `next_action` |
| POST | `/api/v1/research/{run_id}/follow` | 追问（非流式，保留兼容 / 调试） |
| POST | `/api/v1/research/{run_id}/follow/stream` | 追问（SSE 流式，主 UI 使用） |
| DELETE | `/api/v1/research/{run_id}/follow/{index}` | 删除指定追问 |
| GET | `/api/v1/research/{run_id}/events` | SSE 阶段事件流；`?resume=true` 为续跑 |

### 2.1 创建会话

```json
POST /api/v1/research
{ "intent": "AI 智能体行业", "depth": "deep", "model": "flash" }
```

```json
{ "run_id": "3f2a9c1d", "status": "pending", "created_at": 1799... }
```

- `depth`：`simple` | `deep`（deep 子任务更多、检索更深）
- `model`：`flash` | `pro`
- `intent` 为空 → `400`
- **只建记录、不启动执行**（worker 由首次 SSE 订阅拉起，与订阅解耦、断开不中断）

### 2.2 查询状态与结果

```json
GET /api/v1/research/{run_id}
```

- 未完成：`{run_id, status, stage, progress}`，`waiting_approval` 时带 `awaiting: "plan"|"outline"`
- 已完成：额外 `report`（topic / summary / takeaways / citations / coverage）、`metrics`、`stage_data`
- 不存在 → `404`

### 2.3 流式订阅（执行入口）

```
GET /api/v1/research/{run_id}/events              # 首次订阅：从 plan 开始执行
GET /api/v1/research/{run_id}/events?resume=true  # 审批后 / 断线重连：按 run.stage 续跑
```

事件类型：`stage` / `approval` / `progress` / `done` / `error`。
run 不存在 → 直接返回 `error` 事件（`run not found`），不再支持「订阅即创建」。

> `EventSource` 只能 GET、不能带自定义 header；若后续需要 header 认证，改用
> `fetch` + `ReadableStream` 自行解析 SSE。

### 2.4 HITL 审批

```json
POST /api/v1/research/{run_id}/action
{ "action": "confirm", "feedback": "" }
```

- `action`：`confirm`（通过）/ `retry`（打回重做，可带 `feedback`）
- 只写状态与审批事件，**不执行阶段**
- 响应：`{run_id, status, stage, next_action}`；`next_action == "resume"` 时前端订阅
  `GET .../events?resume=true` 继续推进
- 非 `waiting_approval` 状态 → `409`；非法 action → `400`

### 2.5 中间产物

```
GET /api/v1/research/{run_id}/artifacts/{name}
```

- `name` 取值见会话记录的 `artifacts` 键（`plan` / `outline` / `report` / `sources` / `context` / `metrics` / `review` …）
- `dict` / `list` → `application/json`；文本 → `text/markdown`
- 未登记或内容缺失 → `404`

### 2.6 追问

```json
POST /api/v1/research/{run_id}/follow
{ "question": "头部厂商的护城河是什么？" }
```

基于已产出报告回答（复用调研结论，不重新检索）。可选字段：`replace_index`（编辑回填）、
`context`（继续追问时注入的历史问答）、`thread`（会话分组）。
流式版本 `POST /follow/stream` 逐块推 `{delta}`，末尾推 `{done, ok}`。

---

## 3. 数据模型

会话记录（`backend/storage/runs.py`，SQLite）主要字段：

| 字段 | 说明 |
| --- | --- |
| `run_id` / `intent` / `depth` / `model` | 会话元数据（`run_id` 服务端生成） |
| `stage` | 当前阶段：`plan` / `research` / `outline` / `report` / `review` / `done` |
| `status` | `pending` / `running` / `waiting_approval` / `completed` / `failed` |
| `awaiting` | 待审批节点：`plan` / `outline` / 空 |
| `plan` / `outline` / `report` / `sources` / `metrics` | 阶段产物（`report` 为结构化 `RealReport`） |
| `artifacts` | 产物注册表：`name → {kind, stage, ref}` |
| `hitl_events` | 审批审计（阶段 / 动作 / 输入内容） |
| `followups` | 追问记录（按 `thread` 分组） |
| `progress` / `stage_seconds` / `costs` | 进度百分比 / 阶段耗时 / 成本 |

`GET /api/v1/research/{run_id}/state` 返回派生视图（阶段、进度、产物列表、`next_action`），
与 `action` 端点的 `next_action` 同源，避免两处判定漂移。

---

## 4. 前端路由与接口的对应

| 路由 | 依赖接口 |
| --- | --- |
| `/` | `GET /api/v1/research?limit=N`（侧栏历史） |
| `/research/:id` | `GET /api/v1/research/:id`（状态）+ `GET .../events`（SSE） |
| `/report/:id` | `GET /api/v1/research/:id`（取 `report` 渲染；刷新可直达） |
| 审批面板 | `POST .../action` → `next_action` → `GET .../events?resume=true` |
| 追问 | `POST .../follow/stream` |

前端 API 层集中在 `frontend/realApi.ts`：`createResearch` / `startRealResearch` /
`resumeRealResearch` / `realAction` / `streamRealFollow`，前缀常量 `API_BASE`。

---

## 5. 阶段映射

后端内部阶段 → 前端展示阶段（`backend/api/sse.py` 的 `_STAGE_TO_DISPLAY`）：

| 后端阶段 | 前端深度（5 阶段视觉） | 前端简版（3 阶段） |
| --- | --- | --- |
| plan | 任务拆解 | 规划与检索 |
| research | 数据检索 + 深度分析 | 规划与检索 + 速览分析 |
| outline | 交叉审查 | 核验与报告 |
| report / review | 生成报告 | 核验与报告 |

---

## 6. 契约红线

1. **创建与执行分离**：`POST /research` 只建记录；执行只能由 `GET .../events` 触发。
2. **`action` 只改状态**：绝不在 REST 里同步跑阶段（否则 SSE 失去实时性，且长请求易超时）。
3. **`next_action` 单一来源**：`state_view()`；前端不另造状态机。
4. **run_id 由后端生成**：前端不得自造 id。
5. **路径单一前缀**：所有接口在 `/api/v1` 下；不保留无前缀兼容路径。
