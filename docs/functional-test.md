# 核心流程功能测试 Functional Test

> 本文定义研小报**核心主线**的功能测试规格，覆盖 align → collect → verify → synthesize 的概念运行时视图。
> 目标是验证 State 状态机 + Orchestration 派发/缺口的正确性，不含对扩展模块（Context/Memory/Skill/Tool/Security）的深度测试。

> **现状对齐（2026-12 修订）**：本文 §1–§4 是围绕"研究矩阵 + unresolved"的**概念设计**。当前后端**没有研究矩阵与 unresolved 态**：实际流程为 `plan → research → outline → report → review → done`（含 `research_gap` 缺口回补），断点续跑以阶段边界（`run.stage`）为粒度（见 `state.md` / `orchestration.md` / `reliability.md` §5 实现现状）。已落地测试与概念的映射见 §3 表。

---

## 1. 测试范围

核心主线一次完整执行：

> Supervisor 接收调研意图 → align 生成研究矩阵 → 按阶段派发子任务 → 子 Agent 采集信息、写结论、更新证据台账 → 检查点持久化 → 对比预期 vs 实际，重派缺口 → 核查证据分级、合成聚合去重 → 报告生成 → 任务收尾。

测试只关注这条主线的**状态转换正确性**和**缺口处理正确性**，不测 LLM 生成质量（那是 `eval.md` 的事）。

---

## 2. 覆盖模块与断言点

### 2.1 State 状态机

- 子任务执行状态按 `pending → running → completed` 流转，失败进入 `unresolved`。
- 研究矩阵格子状态在 `covered / gap / unresolved` 之间合法切换。
- 结论 Claim 状态按 `草稿 → 已验证` 流转，收尾可转 `已沉淀`。
- 检查点持久化后，从检查点恢复能还原状态（幂等）。

### 2.2 Orchestration 派发

- 按阶段顺序派发，不跳阶段（align 完成才进 collect）。
- 依赖未满足的子任务不提前派发（依赖感知）。
- 派发单元携带正确的指派角色。

### 2.3 缺口重派

- 预期产出 vs 实际落地不一致时，生成缺口单元并重派。
- 重试达到上限后，显式标记 unresolved，**不静默跳过**。
- 只重派缺口，已完成部分不重跑。

---

## 3. 关键场景

| 场景 | 输入 | 期望输出 |
| --- | --- | --- |
| 正常流 | 主题明确、覆盖度达标 | 四阶段走完，覆盖度=1，报告生成 |
| 缺口重派 | collect 阶段部分格子未覆盖 | verify 重派缺口，补齐后覆盖度达标 |
| unresolved | 缺口重试超上限 | 显式标 unresolved，报告含 unresolved 章节 |
| 断点续跑 | 第 3 步崩溃后恢复 | 从第 3 步检查点续跑，结果与不中断一致 |
| HITL 审批 | align 阶段等审批 | 通过则继续，打回则重跑 align |

**实现现状**：以上场景为概念设计；实际流水线阶段是 `plan → research → outline → report → review → done`（加 `research_gap` 回补态），缺口用 `research_gap` 而非 `unresolved`（见 `orchestration.md` / `state.md` 现状）。对应的已落地测试：

| 概念场景 | 实际测试 | 证据 |
|---|---|---|
| 状态机流转（run 生命周期 / status / stage / awaiting） | `tests/storage/test_session_state.py` | RunStore 状态断言 |
| 断点续跑 / resume 闸门 | `tests/api/test_resume_gate.py`（用 TestClient 打 HTTP 层） | 恢复语义 |
| HITL 审批（plan / outline 两门） | `tests/api/test_resume_gate.py`、`tests/api/test_batch_delete.py` | 审批 action 只改状态 + resume 推进 |
| 报告结构规范（章节不变量 / coverage 计算） | `tests/core/test_report_spec.py` | `backend/report_spec.py` |
| 质量闸门（引用保真 / 来源治理） | `tests/stages/test_quality_guards.py`、`tests/evals/test_quality_metrics.py` | `backend/stages/quality_guards.py` |
| 审查阶段（机械层 / 语义层 / `_parse_json` 容错） | `tests/stages/test_reviewer.py` | `backend/stages/reviewer.py` |
| 正常流端到端（四阶段全走通） | **无**——无 LangGraph 图流程测试，真实全链路依赖 LLM/网络，仅靠 evals 脚本手工验证 | — |

---

## 4. 测试数据与 mock 依赖

- **mock 数据**：预置一个小型研究矩阵（如 2 公司 × 3 维度），覆盖 covered / gap / unresolved 三种格子状态。
- **mock Agent**：子 Agent 用 stub 实现，返回预设结论，不调真实 LLM / 网络。
- **mock Tool**：用内存实现替代网页抓取 / 搜索等原子能力。
- **断言目标**：以状态转换和覆盖度为核心断言，不依赖真实模型输出。

---

## 5. 与 eval.md 的边界

- `functional-test.md`：测**流程对不对**（状态转换、缺口处理、断点续跑）。
- `eval.md`：评**产出好不好**（报告质量、事实引用、过程溯源）。

---

## 6. 生产级关注点（测试金字塔）

### 6.1 分层

| 层 | 对应测试 | 说明 |
|---|---|---|
| 单元测试 | `test_state` / `test_orchestration` / `test_crosscutting` | 状态转换、reducer、纯逻辑 |
| 集成测试 | `test_flow` / `test_api` | 图流程、接口 |
| 端到端冒烟 | 真实 LLM（可选） | CI 不强制，发布前手动 |

**实现现状**：`tests/` 按被测子系统归档在 `tests/<子系统>/` 下（约定见 `tests/README.md`），分布与上表不符——

- 表中 `test_state` / `test_orchestration` / `test_flow` / `test_api` / `test_crosscutting` **均不存在**（无 LangGraph 图流程测试）。
- 实际构成：绝大多数是**检索器/抓取器边界防御单测**（`tests/retrievers/`、`tests/scraper/`、`tests/skills/` 等，配合 `test_*_json_repair.py` 系列）；核心流水线单测为上文 §3 表所列 6 个文件；HTTP 层用 `TestClient`（`tests/api/test_batch_delete.py`、`tests/api/test_resume_gate.py`）。
- pytest 配置（`pyproject.toml:73-77`）：`asyncio_mode = "auto"`、`testpaths = ["tests"]`，可离线跑（MockModel / monkeypatch，无需 API key）；设 `GPTR_BLOCK_NETWORK=1` 时任何非回环连接都会直接报错。

### 6.2 覆盖率目标

- 核心模块（state / orchestration / stages）覆盖率 ≥ 80%。

> **现状**：pytest 配置未启用 `--cov`，无覆盖率门禁；ruff 的 `where`/`include` 覆盖 `backend*` / `evals*`（`pyproject.toml`）但仅用于 lint。

### 6.3 CI 集成

- PR 触发 pytest + 覆盖率门禁（见 `operations.md` §6）。
- 失败阻断合并。

> **未实现**：仓库无 CI 配置（无 `.github/workflows/` 等），测试为本地手动 `pytest` 执行，无自动阻断。
