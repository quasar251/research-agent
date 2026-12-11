# 部署与运维 Operations

> 生产级运维规范：环境配置、密钥管理、监控告警、CI。

---

## 1. 部署形态

ToC 单用户，单进程部署即可，无需集群：

- **进程**：单个 FastAPI（uvicorn）承载 HTTP + SSE + 后台任务（`backend/api/app.py:create_app`）。路由挂 `/api/v1` 前缀，无前缀旧路径已移除（`backend/api/app.py:66-68`）。
- **生产托管前端**：若存在 `dist/` 构建产物，同进程顺带托管 + SPA fallback；`/api/*` 优先，其余交给前端路由（`backend/api/app.py:30-51,79`）。开发期前端走 Vite 5173（`CORS allow_origins=["*"]`，`app.py:8,61`）。
- **后台任务**：调研任务在进程内异步执行，无独立 worker（`backend/api/sse.py:296` 后台 worker）。服务启动时自动接续 `running/pending` 状态的会话（`backend/api/app.py:70-76` `_resume_interrupted_runs`）。
- **持久化**：单文件 SQLite，路径 `REPORT_STORE_PATH` 默认 `data/research.db`；首次启动自动导入旧版 JSON 记录（`backend/config/settings.py:65`、`app.py:55`）。备份即拷贝该文件。
- **无 `/health` 探针端点**（当前路由未实现）。

---

## 2. 配置与环境

> 现文所列 `ANTHROPIC_API_KEY` / `MODEL=claude-sonnet-4-5` / `DB_PATH=checkpoints.sqlite` / `LLM_TIMEOUT_S` / `TASK_TIMEOUT_S` 均与当前代码不符，以下为实际生效变量。

`backend/config/settings.py` 在加载 `.env` 后做一次**幂等桥接**：把旧后端变量映射到核心库期望的变量（仅在目标未显式设置时写入，不覆盖）：

| 变量（.env 实际） | 默认 / 桥接 | 说明 | 证据 |
|---|---|---|---|
| `API_KEY` | — | DeepSeek 密钥，自动桥接为 `DEEPSEEK_API_KEY` | `settings.py:24-25` |
| `BASE_URL` | — | DeepSeek 端点（provider 内置 `https://api.deepseek.com`） | `settings.py:4`、`llm_provider/generic/base.py:257` |
| `DEEPSEEK_API_KEY` | 由 `API_KEY` 填入 | 实际读取的密钥变量 | `base.py:258` |
| `FAST_LLM` / `SMART_LLM` / `STRATEGIC_LLM` | `deepseek:deepseek-chat` | `provider:model` 格式，三档默认同为 deepseek | `settings.py:34-36` |
| `MODEL`（前端 `flash`/`pro`） | 映射到 `FAST_LLM` / `SMART_LLM` | 前端模型选择，**非 `claude-*`** | `settings.py:59-62` |
| `EMBEDDING` | `custom:BAAI/bge-m3` | 由 `EMBEDDING_*` 桥接；`EMBEDDING_PROVIDER` 被主动删除（避免 "provider not found"） | `settings.py:27-46` |
| `REPORT_STORE_PATH` | `data/research.db` | SQLite 单文件（替代原 `DB_PATH=checkpoints.sqlite`） | `settings.py:65` |
| `RESEARCH_WALL_CLOCK_SECONDS` | `1800` | 任务级墙钟硬刹车（替代原 `TASK_TIMEOUT_S`） | `backend/api/sse.py:81` |
| `RESEARCH_TOKEN_LIMIT` | `300000` | 任务级 token 预算 | `backend/api/sse.py:83` |
| `RESEARCH_MAX_STAGE_STEPS` | `40` | 跨阶段总步数上限 | `backend/api/sse.py:85` |
| `MAX_SUBTOPICS` / `MAX_ITERATIONS` / `MAX_SEARCH_RESULTS_PER_QUERY` | `2` / `2` / `4` | 调低研究深度以提速（可用 .env 覆盖） | `settings.py:50-52` |
| `OUTPUTS_DIR` | `outputs` | 核心库写日志/产物目录 | `settings.py:73` |
| `USD_TO_CNY` | `7.2` | 内部 USD 计价 → 前端 ¥ 展示 | `settings.py:76` |

> `LLM_TIMEOUT_S` **不存在**：LLM 调用路径未传逐调用超时（见 `reliability.md` §2）；provider 层仅个别（如 openrouter）硬编码 `request_timeout=180`（`base.py:294`），deepseek 分支未设置（`base.py:257-260`）。

---

## 3. 密钥管理

- 密钥只从环境变量读取，启动时校验缺失（缺失则 fail-fast，报明确错误）。
- 禁止在日志、审计事件、错误信息中输出密钥或含密钥的请求头。
- 密钥轮换：改环境变量重启即可，不涉及代码变更。

---

## 4. 监控与告警

> 当前系统**未接入 Prometheus / 指标采集 / 告警**。下表为目标设计；实际可观测数据落在 `run.metrics`（见 `observability.md` §3 现状），由接口返回给前端展示，不对外暴露 `/metrics` 端点。

| 类别 | 关键指标 | 现状 |
|---|---|---|
| 可用性 | 接口错误率、熔断状态 | 熔断状态仅进程内 `CircuitBreaker`（`backend/utils/resilience.py:85`），无外部暴露；无错误率统计 |
| 时延 | 任务总时长、阶段耗时 | 已记 `run.metrics.elapsed_seconds` 与 `progress.stage_seconds[stage]`（`backend/api/sse.py:95-114`） |
| 质量 | 覆盖度 | 覆盖度由 `evals/quality_eval/metrics.py` 离线计算，非实时指标 |
| 成本 | token 消耗、调用次数 | 已记 `run.metrics.token_consumed_total` / `cost_usd` / `total_calls`（`backend/api/routes.py:123-127`） |

无 `unresolved` 占比指标：当前系统用 `research_gap` 阶段状态表示缺口（`backend/api/sse.py:62,478`），而非 `unresolved` 标记。

---

## 5. 日志

- 当前用**标准库 `logging`**（散落 `import logging`，如 `backend/utils/llm.py:143`、`backend/agent.py:249+`），**无结构化 JSON 输出**，也无统一字段规范。
- `thread_id` 字段**不存在**（全仓无引用）；贯穿全链路的关联键只有 `run_id`。
- 无日志脱敏管道（`security.md` §2 边界二的隐私脱敏未实现，见其现状说明）。

---

## 6. CI 与发布

- **CI**：PR 触发 `pytest`（单测 + 集成）+ 覆盖率门禁（见 `functional-test.md`）。
- **发布**：语义化版本，打 tag 触发构建。
- **回滚**：SQLite 文件 + 代码可整体回滚；检查点 schema 迁移需向后兼容（见 `state.md`）。
