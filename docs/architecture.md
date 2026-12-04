# 项目结构与技术选型 Architecture

> 本文固化后端的技术栈、目录结构、包结构与依赖关系，作为开工依据。设计真源见 `agent-core.md` / `agent-extended.md`，各模块落地说明见 `docs/` 其余文档。

---

## 1. 技术栈

| 层 | 选型 | 用途 |
| --- | --- | --- |
| 语言 | Python | 后端 |
| 模型 SDK | anthropic sdk | Claude 调用 + MCP 接入 |
| Web 框架 | FastAPI | HTTP 接口 + SSE |
| Agent 编排 | LangGraph | StateGraph 图状态 + 检查点 + 四阶段编排 |
| 状态持久化 | SQLite | 检查点（LangGraph SqliteSaver）、台账 |
| 流式交互 | SSE | LangGraph `astream` 事件流转推前端 |

主要依赖（运行时 + 开发）：`fastapi`、`uvicorn`、`anthropic`、`langgraph`、`langgraph-checkpoint-sqlite`、`pydantic`、`pytest`。

---

## 2. 目录结构（单包）

```
research-agent/
├── agent-core.md               # 设计真源·核心
├── agent-extended.md           # 设计真源·扩展
├── pyproject.toml              # 根依赖管理（单包）
├── docs/                       # 落地文档
├── frontend/                   # Mock 前端（TS + Vite）
├── backend/                 # Python 核心包（能力 + 编排 + 存储 + HTTP 层）
│   ├── serve.py                # 启动入口（uvicorn，8000）
│   ├── smoke_test.py           # 联调自检脚本
│   ├── agent.py                # 研究 Agent（Researcher）
│   ├── report_spec.py          # 报告规范单一真源（章节骨架 / 体检规则）
│   ├── prompts.py              # 提示词族
│   ├── api/                    # FastAPI 接口层
│   │   ├── app.py              # 应用工厂（CORS + 路由挂载）
│   │   ├── routes.py           # REST：run CRUD / action / follow
│   │   └── sse.py              # SSE：阶段状态机 + 后台 worker
│   ├── stages/                 # 阶段编排（前后端契约适配）
│   │   ├── runner.py           # 四级流水线（plan/research/outline/report）
│   │   ├── planner.py          # 规划 / 大纲生成
│   │   ├── report_mapper.py    # markdown → 前端报告结构
│   │   ├── reviewer.py         # 报告审查（机械层 + LLM 语义层）
│   │   ├── quality_guards.py   # 来源分级 / 引用校验 / 数值核验
│   │   ├── followup.py         # 追问（流式 / 非流式）
│   │   ├── stage_splitter.py   # 阶段数据 → 前端 StageData
│   │   └── event_emitter.py    # SSE 事件格式化
│   ├── storage/                # 状态模块
│   │   ├── runs.py             # SQLite 会话存储（+ 旧 JSON 迁移）
│   │   └── schema.py           # 台账实体 schema
│   ├── skills/                 # 能力：检索编排 / 写作 / 策展 / 深研 / 上下文
│   ├── retrievers/             # 21 个检索器后端
│   ├── scraper/                # 网页抓取后端
│   ├── actions/                # 查询拆解 / 抓取 / 报告生成
│   └── config/ utils/ context/ memory/ vector_store/ mcp/ document/ llm_provider/
├── evals/                      # 评估（顶层，独立）
│   ├── report_quality.py       # RACE 报告质量评分
│   ├── factuality.py           # FACT 事实引用核验
│   └── process.py              # 过程质量评分
└── tests/                      # 测试（顶层）
    ├── test_session_state.py   # 状态机转换
    ├── test_resume_gate.py     # 审批门控 / 断点续跑
    └── test_report_spec.py     # 报告规范体检
```

---

## 3. 包结构与 import 关系

单包方案：整个项目一个 `pyproject.toml`，`backend`、`evals`、`tests` 都是包。

依赖方向单向，无环：

```
tests/  ──import──▶  backend  ◀──import──  evals/
```

- `backend`：唯一核心包 —— HTTP 层（路由与协议转换）、阶段编排（四级流水线 + HITL）、能力（检索/抓取/写作）与存储（会话状态）都在这里。
- `tests/`：测核心流程，用 stub Agent + mock Tool，不调真实 LLM / 网络。
- `evals/`：复用 `backend.storage`（读状态实体）+ `backend.config`（judge-as-LLM）做三层评估。

---

## 4. 代码目录 ↔ 设计文档映射

| 代码目录 | 对应设计文档 | 说明 |
| --- | --- | --- |
| `state/` | `state.md` | 全局约定 + 状态实体 |
| `orchestration/` | `orchestration.md` | 调度 + ④⑤⑥ 调度侧 |
| `context/` | `context.md` | 上下文编译 |
| `memory/` | `memory.md` | 记忆 + ⑥ 记忆侧 |
| `skill/` | `skill-design.md` | Skill + 渐进式披露 |
| `tools/` | `tool.md` | Tool + 最小权限 |
| `security/` | `security.md` | 安全 |
| `observability/` | `observability.md` | 可观测性（横切聚合） |
| `eval/` | `eval.md` | 调研质量评估 |
| `test/` | `functional-test.md` | 核心流程测试 |
| `agents/` | `state.md` §1.1 | 四角色定义 |

---

## 5. 关键边界（LangGraph 划分）

1. **State 分两半**：图状态（含 reducer、检查点）交给 LangGraph；台账实体 schema 自研，作为 LangGraph 状态字段。
2. **Orchestration 分两半**：图编排（节点、条件边）交给 LangGraph；Supervisor 调度逻辑（阶段机、依赖感知、缺口重派）与阶段内 worker 池并发（按公司/维度分组，见 `orchestration.md` §2.1）自研，跑在节点函数里。
3. **指标共享**：指标派生逻辑在 `observability/metrics.py`，`eval/process.py` 复用打分，不重复实现。
