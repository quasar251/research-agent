# 项目结构与技术选型 Architecture

> 本文固化后端**当前实际运行**的技术栈、目录结构、包结构与依赖关系；各模块落地说明见 `docs/` 其余文档，本文以 `backend/` 代码为准。

---

## 1. 技术栈

| 层 | 选型 | 用途 |
| --- | --- | --- |
| 语言 | Python 3.12+ | 后端 |
| 模型接入 | langchain（`langchain-openai` 的 `ChatOpenAI`） | LLM 调用；运行时默认 DeepSeek（OpenAI 兼容端点 `https://api.deepseek.com`，模型 `deepseek-chat`） |
| Web 框架 | FastAPI + uvicorn | HTTP 接口 + SSE |
| Agent 编排 | **自研阶段状态机**（`backend/api/sse.py` 后台 worker 循环 + SQLite 状态行） | 阶段派发、HITL 审批、断点续跑；backend 运行时**不使用 LangGraph** |
| 状态持久化 | SQLite 单文件（`data/research.db`，`RunStore`） | 会话台账 / 中间产物 / 追问 / 审批事件 / 调研记忆 |
| 流式交互 | SSE（`asyncio.Queue` 事件流转推） | 阶段事件实时推前端；追问流式回答 |
| 检索 | tavily-python（`RETRIEVER=tavily`） | 网页搜索（工厂另注册 20 个可选后端） |
| 抓取 | beautifulsoup4 + pymupdf（`SCRAPER=bs`） | 正文抓取 / PDF 解析 |

主要依赖（`pyproject.toml`）：`fastapi`、`uvicorn`、`sse-starlette`、`langchain` / `langchain-openai` / `langchain-community`、`openai`、`litellm`、`tavily-python`、`duckduckgo-search`、`beautifulsoup4`、`lxml`、`pymupdf`、`json-repair`、`tiktoken`、`python-dotenv`、`mcp`、`sqlalchemy`；`langgraph` / `langgraph-checkpoint` 仅服务遗留目录 `multi_agents/`，不在 backend 运行链路上。

> 历史勘误：旧版本文写「模型 SDK anthropic sdk、LangGraph StateGraph + SqliteSaver 检查点、SSE = LangGraph `astream`」——backend 代码中无 `import anthropic`、无 LangGraph 图与 checkpointer。LLM 走 langchain provider；断点恢复靠 run 行的 `stage` / `awaiting` 字段 + 订阅续跑，而非图检查点。

---

## 2. 目录结构（单包）

```
research-agent/
├── pyproject.toml              # 根依赖管理（单包）
├── package.json / vite.config.ts  # 前端构建
├── docs/                       # 落地文档
├── frontend/                   # 前端（TS + Vite，mock 演示 + real 真实模式双轨）
│   ├── mock.ts / stages.ts     # 演示数据与五阶段/三阶段 mock 编排
│   ├── realApi.ts              # 真实后端 API 层（REST + SSE）
│   └── dialog.ts / report.ts   # 调研过程、审批面板、报告渲染
├── backend/                    # Python 核心包
│   ├── serve.py                # 启动入口（uvicorn，127.0.0.1:8000）
│   ├── smoke_test.py           # HTTP 层冒烟自检（TestClient，可离线跑阶段 1）
│   ├── agent.py                # Researcher（检索/写作能力编排类，非图节点）
│   ├── report_spec.py          # 报告规范单一真源（14 章骨架 / 体检规则 / 图表规则）
│   ├── prompts.py              # 提示词族
│   ├── api/                    # FastAPI 接口层
│   │   ├── app.py              # 应用工厂（CORS + /api/v1 路由挂载 + dist 静态托管 + 重启续跑钩子）
│   │   ├── routes.py           # REST：run CRUD / action / rating / follow
│   │   └── sse.py              # SSE：阶段状态机 worker（plan/research/outline/report/review）
│   ├── stages/                 # 阶段编排（前后端契约适配）
│   │   ├── runner.py           # 各阶段执行体（plan/research/gap_refetch/outline/report/memory_reuse）
│   │   ├── planner.py          # 规划 / 大纲生成（simple 3 / deep 6 子任务）
│   │   ├── report_mapper.py    # markdown → 前端 RealReport（章节/引用/图表/结构体检）
│   │   ├── reviewer.py         # 报告审查（机械层 + LLM 语义层；simple 仅机械层）
│   │   ├── quality_guards.py   # 来源分级 / 引用校验 / 数值核验
│   │   ├── followup.py         # 追问（流式 / 非流式）
│   │   ├── memory.py           # 跨会话调研记忆（召回 / 增量续研 / 沉淀）
│   │   ├── stage_splitter.py   # 阶段数据 → 前端 StageData
│   │   └── event_emitter.py    # SSE 事件行格式化 + 错误脱敏
│   ├── storage/                # 状态模块
│   │   ├── runs.py             # SQLite RunStore（8 张表 + 增量迁移 + 旧 JSON 迁移）
│   │   └── schema.py           # run 状态 schema（STAGE_ORDER / new_run / state_view）
│   ├── skills/                 # 能力类：researcher/writer/browser/curator/context_manager/
│   │                           #   source_trier/report_reviewer/image_generator/deep_research
│   ├── retrievers/             # 21 个检索器后端（运行时默认 tavily）
│   ├── scraper/                # 抓取后端（bs / pymupdf / arxiv / browser / firecrawl…，运行时默认 bs）
│   ├── actions/                # 检索装配 / 抓取 / 报告生成 / agent 选择
│   ├── llm_provider/           # langchain provider 工厂（deepseek/openai/anthropic… 28 家）
│   ├── context/                # 上下文过滤器（keyword/jev/embeddings/none）
│   ├── memory/                 # embedding provider（记忆语义匹配兜底，惰性构建）
│   ├── utils/                  # llm 调用 / resilience（分类+熔断+重试）/ costs / url_security …
│   └── config/ mcp/ document/ vector_store/
├── skills/                     # 8 个质量 Skill 的 SKILL.md（设计真源，无代码加载）
├── multi_agents/               # 遗留：gpt-researcher 原版 LangGraph 编排（backend 不引用）
├── evals/                      # 评估：quality_eval / hallucination_eval / simple_evals / context_filter
├── tests/                      # pytest 单元/流程测试
└── data/                       # research.db（SQLite 单文件）
```

---

## 3. 包结构与 import 关系

单包方案：整个项目一个 `pyproject.toml`，`backend`、`evals`、`tests` 都是包。

依赖方向单向，无环：

```
tests/  ──import──▶  backend  ◀──import──  evals/
```

- `backend`：唯一核心包——HTTP 层（REST + SSE 状态机）、阶段编排、能力（检索/抓取/写作）与存储都在这里。`api/sse.py` 是唯一执行入口，`stages/*` 提供阶段执行体，`skills/*` 提供能力类。
- `tests/`：测状态机、阶段逻辑、检索/抓取器边界，用 stub + mock，不调真实 LLM / 网络。
- `evals/`：复用 `backend`（`Researcher` / `backend.storage` / `backend.config`）做报告质量、幻觉、事实性评估。
- `multi_agents/` 与顶层 `skills/` 不被 backend import：前者是遗留 LangGraph 编排（仅 `evals/quality_eval/benchmark.py` 与个别测试引用），后者是质量 Skill 的设计真源文档。

---

## 4. 代码目录 ↔ 设计文档映射

| 代码目录 | 对应设计文档 | 说明 |
| --- | --- | --- |
| `storage/` | `state.md` | run 状态 schema + SQLite 持久化 |
| `api/sse.py` + `stages/` | `orchestration.md`、`api-integration.md` | 阶段状态机 + HITL + 缺口回流 |
| `api/` | `api.md` | REST / SSE 契约 |
| `context/` | `context.md` | 上下文过滤与压缩 |
| `stages/memory.py` + `memory/` | `memory.md` | 跨会话调研记忆 |
| 顶层 `skills/` + `backend/skills/` | `skill-design.md` | Skill 设计真源与运行时实现 |
| `retrievers/` `scraper/` `actions/` `mcp/` | `tool.md` | 原子能力 |
| `utils/resilience.py` + `utils/llm.py` | `reliability.md`、`fallback.md` | 重试 / 熔断 / 降级 |
| `utils/url_security.py` + `stages/event_emitter.py` | `security.md` | SSRF 防护 / 错误脱敏 |
| `storage/` 台账字段 + `metrics` | `observability.md` | 成本 / 耗时 / 进度可观测 |
| `evals/` | `eval.md` | 调研质量评估 |
| `tests/` | `functional-test.md` | 核心流程测试 |

---

## 5. 关键边界（阶段状态机划分）

1. **State 是 run 行**：全部运行时状态存 SQLite run 记录（dict），无独立图状态、无 reducer；`storage/schema.py::state_view` 是对外状态视图与 `next_action` 的唯一派生源。
2. **执行权归 SSE worker**：`POST /research` 只建记录；阶段推进由首次 `GET .../events` 订阅拉起 `_run_worker` 后台任务；`action` 端点只改状态不执行阶段；worker 与 SSE 连接解耦（断开不中断，重启后 startup 钩子 / 列表 / 详情访问均 `kick_background` 续跑）。
3. **编排分两半**：阶段派发 / HITL / 缺口回流 / 三重刹车在 `api/sse.py` 状态机；阶段内能力（检索、写作、审查）在 `stages/` + `skills/`，子任务并行用 `asyncio.gather`（每子任务一个 Researcher 实例，共享 visited_urls / scraped_cache）。
4. **指标共享**：成本 / token / 阶段耗时统一落 run 的 `metrics` 与 `stage_seconds`，`evals/` 与前端控制台读同一份台账，不重复实现。
