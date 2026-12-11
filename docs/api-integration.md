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

配置在 `.env`（密钥不进仓库），由 `backend/config/settings.py` 加载并桥接给能力层。
实际生效的变量：`API_KEY`（DeepSeek key，桥接为 `DEEPSEEK_API_KEY`）、`EMBEDDING_API_KEY` / `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL`（桥接为 `custom:BAAI/bge-m3`）、`TAVILY_API_KEY`（检索）、`REPORT_STORE_PATH`（SQLite 路径，默认 `data/research.db`）、`USD_TO_CNY`、`RESEARCH_WALL_CLOCK_SECONDS` / `RESEARCH_TOKEN_LIMIT` / `RESEARCH_MAX_STAGE_STEPS`（硬刹车）。
LLM 端点与模型在桥接层钉死为 DeepSeek（`FAST_LLM`/`SMART_LLM`/`STRATEGIC_LLM` 默认 `deepseek:deepseek-chat`，可用同名环境变量显式覆盖）。
> 勘误：`BASE_URL` / `MODEL_ID` / `DB_PATH` 已无代码读取点（legacy 变量），不要再写进部署说明。

---

## 1. 职责边界

| 归属 | 职责 |
| --- | --- |
| **前端** | 路由（History 模式）、渲染、DOM 交互、动画、UI 状态、事件绑定 |
| **后端** | 阶段状态机（plan/research/outline/report/review + research_gap 回流）、检索与写作、证据分级、报告映射、成本计量 |

原则：**前端只「播放」后端真实的调研过程，不自己「演」调研。**

---

## 2. 端点清单

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/research` | 创建会话：`{intent, depth?, model?}` → `{run_id, status, created_at}`，**run_id 由后端生成** |
| GET | `/api/v1/research?limit=N` | 会话列表（侧栏历史 / 控制台台账），顺带对 running/pending 会话自动续跑 |
| GET | `/api/v1/research/{run_id}` | 单次会话详情（report / metrics / stage_data / status），running/pending 自动续跑 |
| GET | `/api/v1/research/{run_id}/state` | 结构化全局状态（阶段 / 进度 / 产物注册表 / `next_action`） |
| GET | `/api/v1/research/{run_id}/artifacts/{name}` | 中间产物下载（plan / outline / report / sources / context / metrics / review） |
| DELETE | `/api/v1/research/{run_id}` | 删除会话 |
| POST | `/api/v1/research/batch-delete` | 批量删除：`{run_ids}` → `{deleted, count, missing}` |
| POST | `/api/v1/research/{run_id}/action` | HITL 审批（confirm / retry）；**只改状态、不执行阶段**，响应带 `next_action` |
| POST | `/api/v1/research/{run_id}/rating` | 报告评价：`{rating: good|normal|bad}`，覆盖写入 |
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
{ "run_id": "3f2a9c1d", "status": "pending", "created_at": "2026-12-11T10:00:00" }
```

- `depth`：`simple` | `deep`（deep 子任务更多、检索更深）
- `model`：`flash` | `pro`
- `intent` 为空 → `400`
- **只建记录、不启动执行**（worker 由首次 SSE 订阅拉起，与订阅解耦、断开不中断）

### 2.2 查询状态与结果

```json
GET /api/v1/research/{run_id}
```

- 未完成：`{run_id, status, stage, progress}`，`waiting_approval` 时带 `awaiting: "plan"|"outline"|"done"`
- 已完成：额外 `report`（topic / summary / takeaways / citations / coverage）、`metrics`、`stage_data`
- 不存在 → `404`

### 2.3 流式订阅（执行入口）

```
GET /api/v1/research/{run_id}/events              # 首次订阅：从 plan 开始执行
GET /api/v1/research/{run_id}/events?resume=true  # 审批后 / 断线重连：按 run.stage 续跑
```

事件类型：`stage` / `approval` / `progress` / `review` / `done` / `error`（详见 `api.md` §3.3）。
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
- 非法 action → `400`；run 不存在 → `404`（非 `waiting_approval` 状态不报 409，只幂等改状态）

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

基于已产出报告回答（复用报告正文 + 检索 context 作证据，不重新检索）。可选字段：`replace_index`（编辑回填）、
`context`（继续追问时注入的历史问答）、`thread`（会话分组）。
流式版本 `POST /follow/stream` 逐块推 `{delta}`，异常推 `{delta:"", error}`，末尾推 `{done, ok}`；成功生成的回答自动落库（新增或按 `replace_index` 替换）。

---

## 3. 数据模型

会话记录（`backend/storage/runs.py`，SQLite）主要字段：

| 字段 | 说明 |
| --- | --- |
| `run_id` / `intent` / `depth` / `model` | 会话元数据（`run_id` 服务端生成；`model` 当前仅透传存档，不影响实际模型） |
| `stage` | 当前阶段：`plan` / `research` / `outline` / `report` / `review` / `research_gap` / `done` |
| `status` | `pending` / `running` / `waiting_approval` / `completed` / `failed` |
| `awaiting` | 待审批节点：`plan` / `outline` / `done`（预算·超时收敛）/ 空 |
| `plan` / `outline` / `report` / `sources` / `metrics` | 阶段产物（`report` 为结构化 `RealReport`；`metrics` 含 cost/cost_usd/token 估算/coverage/stage_seconds） |
| `stage_data` | 当前阶段的前端视图数据（待审内容随 `approval` 事件同帧下发） |
| `artifacts` | 产物注册表：`name → {kind, stage, ref, created_at}` |
| `hitl_events` | 审批审计（阶段 / 动作 / 输入内容），多轮反馈的权威累积源 |
| `followups` | 追问记录（按 `thread` 分组） |
| `review` / `review_rounds` / `gap_rounds` / `gap_targets` | 审查结果 / 返工轮次 / 补检索轮次与缺口目标 |
| `degradations` / `partial` | 降级记录 `{code, stage, detail, at}` / 结果不完整标记（见 `fallback.md`） |
| `progress` / `stage_seconds` / `costs` | 进度（stage/phase/percent/history）/ 阶段耗时 / 成本 |
| `memory` / `rating` / `error` | 命中的调研记忆摘要 / 报告评价 / 脱敏错误 |

`GET /api/v1/research/{run_id}/state` 返回派生视图（阶段、进度、产物列表、`feedback`、`hitl_events`、`next_action`），
与 `action` 端点的 `next_action` 同源（均出自 `state_view()`），避免两处判定漂移。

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
`resumeRealResearch` / `realAction` / `rateRealRun` / `realFollow` / `streamRealFollow` /
`deleteRealRun` / `deleteRealRuns`，前缀常量 `REAL_BASE` + `API_BASE`（`http://127.0.0.1:8000/api/v1`）。

---

## 5. 阶段映射

后端内部阶段 → SSE 展示阶段（`backend/api/sse.py` 的 `_STAGE_TO_DISPLAY`），真实模式前端固定三张阶段卡（`dialog.ts::REAL_STAGE_INDEX = {align:0, collect:1, synthesize:2}`）：

| 后端阶段 | SSE 展示阶段 | 真实模式卡片标题 | mock 演示（仅 Mock 模式） |
| --- | --- | --- | --- |
| plan | align | 规划与检索 | 任务拆解 |
| research / research_gap | collect | 数据检索 | 数据检索 + 深度分析 |
| outline / report / review / done | synthesize | 核验与报告 | 交叉审查 / 生成报告 |

> 五阶段视觉只存在于 mock 编排（`frontend/stages.ts`）；真实后端把大纲、撰写、审查全部收敛进第三张卡（审查耗时并入 synthesize 计时）。

---

## 6. 契约红线

1. **创建与执行分离**：`POST /research` 只建记录；执行只能由 `GET .../events` 触发。
2. **`action` 只改状态**：绝不在 REST 里同步跑阶段（否则 SSE 失去实时性，且长请求易超时）。
3. **`next_action` 单一来源**：`state_view()`；前端不另造状态机。
4. **run_id 由后端生成**：前端不得自造 id。
5. **路径单一前缀**：所有接口在 `/api/v1` 下；不保留无前缀兼容路径。
