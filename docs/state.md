# 状态 State 与全局约定

> State 是「**单一事实源**」：当前调研任务的全部运行时状态，落在 SQLite 的 run 记录。全局约定是所有模块共享的公共坐标系，在此一并定义。
> 落地实现见 `backend/storage/schema.py` + `backend/storage/runs.py`；本文以当前代码为准。

---

## 一、全局约定

### 1.1 角色集合

设计层四个 Agent 角色。当前实现按「阶段执行体」落地（无独立角色进程 / 类），角色职责映射如下：

| 设计角色 | 职责 | 当前实现载体 |
| --- | --- | --- |
| Lead | 规划：拆解子任务、生成大纲、监控进度 | `stages/planner.py`（generate_plan / generate_outline）+ SSE worker 状态机 |
| 搜集（Collector） | 按子问题检索、抓取、汇素材 | `stages/runner.py::_run_task_agents`（每子任务一个 `Researcher(report_type="subtopic_report")` 实例） |
| 核查（Verifier） | 来源分级、引用/数值校验、报告审查 | `stages/quality_guards.py` + `skills/source_trier.py` + `stages/reviewer.py` |
| 合成（Synthesizer） | 成稿 + 结构化映射 | `skills/writer.py`（ReportGenerator）+ `stages/report_mapper.py` |

**Supervisor 定位**：调度器是 `backend/api/sse.py::_run_worker` 状态机，不是 Agent 角色——不产出结论，只按阶段派发、聚合、回流。与 Lead 的分工不变：Lead 管"查什么、查全没"，调度器管"谁在何时做什么"。

**演示层别名**：前端 mock（`frontend/stages.ts` / `mock.ts`）为可视化使用 `Master / Scout / Analyst / Critic` 四别名；真实模式（`realApi.ts` + `dialog.ts`）直接消费后端 SSE 事件，不再显示角色名。

### 1.2 阶段集合

**内部阶段**（状态机真源，`backend/storage/schema.py::STAGE_ORDER`）：

| Stage | 含义 |
| --- | --- |
| plan | 调研规划（维度 + 子任务清单），完成后触发 HITL 审批 |
| research | 并行检索 + 素材汇总 + 大纲生成，完成后触发 HITL 审批 |
| outline | 大纲打回重做分支（复用已有 context，不重复检索） |
| report | 按大纲撰写报告 |
| review | 报告审查（机械层 + 语义层），fatal 自动返工 |
| research_gap | 证据不足定向补检索（回流分支） |
| done | 终态 |

**展示阶段**（前端契约，`sse.py::_STAGE_TO_DISPLAY`）：`plan→align`，`research / research_gap→collect`，`outline / report / review / done→synthesize`。两套命名并存，沟通时注明所指层级。

**与演示层的阶段映射**：mock 深度调研为五阶段（任务拆解/数据检索/深度分析/交叉审查/生成报告）、简单调研为三阶段；真实模式两档深度统一走三阶段展示 + 两处审批（plan / outline）。

### 1.3 引用语义

- run 内实体（子任务、来源、追问、审批事件、产物）在 JSON 列 / 子表中以数组、键值组织；来源以 **URL 为主键去重**（`merge_sources`），追问以 **index 定位**，产物以 **artifacts 注册表 name→ref** 索引。
- 跨实体引用用名字 / index / URL，不内联副本：`artifacts[name].ref` 指向 run 扁平字段、`contexts:{run_id}`（contexts 表）或磁盘路径（历史遗留）。

### 1.4 报告结构 schema

报告结构单一真源是 `backend/report_spec.py::CHAPTERS`（14 个 `ChapterSpec`），写作 prompt、大纲注入与结构体检共用同一份定义：

| 区块（title） | simple | deep |
| --- | --- | --- |
| 执行摘要（主题定性 + 市场规模 + CAGR + 核心判断） | 简 | 全 |
| 研究方法、证据分级与关键假设 | — | 全（required_deep） |
| 核心结论（每条带 [n] 引用） | 简（3 条） | 全（3-4 条） |
| 行业定义与宏观环境（PEST） | 并入摘要 | 全（required_deep） |
| 市场规模与增长预测（市场速览，trend 图） | 简 | 全 |
| 产业链图谱与价值分布 | — | 全（推荐） |
| 竞争格局与进入壁垒（竞争速览，compare 图） | 简 | 全 |
| 趋势研判与结构性变化 | — | 全（required_deep） |
| 关键假设与预测口径 | — | 全（素材不足可并入研究方法章） |
| 风险提示与应对（风险与机会） | 简 | 全 |
| SWOT 分析 | — | 全（required_deep） |
| 跟踪指标与未来催化剂 | — | 全（required_deep） |
| 结论与行动建议（分优先级） | 简 | 全 |
| 信息来源（[n] 编号清单） | 简 | 全 |

- simple 取 `scope=common` 且 `simple=True` 的章节（7 章）；deep 取全部（14 章）。简报大纲锁章节数（`planner.py` 按规范骨架裁剪）。
- 硬性规范：trend 图覆盖「过去 10 年（历史）+ 未来 5 年（预测）」；深报 ≥4 图、简报 ≥2 图；正文 [n] 编号引用；参考文献条目格式校验（`quality_guards.validate_reference_format`）。
- 章节匹配 / 缺章检测 / 覆盖统计由 `report_spec.check_structure` 落进报告 `structure` 体检条（见 `observability.md`）。

---

## 二、状态 State

### 2.1 职责

存的是**任务运行时状态**，不是对话历史。实现为「SQLite run 行 + 阶段状态机」，而非图检查点：

- worker 每轮迭代从库重读 run（`store.get(run_id)`），执行一个阶段后**状态更新整体写回**（无 reducer）。
- 「检查点」语义由阶段边界承担：每阶段结束（含停在审批点）都已落库，进程重启 / 断线后按 `run.stage` + `run.awaiting` 从断点续跑，不重放已完成阶段。

### 2.2 状态包含的实体

**run 根状态**（`schema.py::new_run`）关键字段：

| 字段 | 说明 |
| --- | --- |
| `run_id` / `intent` / `depth` / `model` | 运行标识与任务参数（depth=simple/deep；model=flash/pro，当前仅存档透传） |
| `status` | `pending / running / waiting_approval / completed / failed` |
| `stage` / `awaiting` | 当前阶段 / 待审批节点（plan / outline / done / 空） |
| `plan` | 规划产物 `{dims, subtasks, deliverables}`（维度×子任务清单，替代原「公司×维度矩阵格子」） |
| `outline` / `report` / `sources` | 大纲、结构化报告（RealReport）、证据来源列表（每条含 grade 1/2/3 分级） |
| `stage_data` / `progress` | 前端阶段视图数据 / 实时进度（stage、phase、percent、history 追加式 ≤100 条、stage_seconds） |
| `artifacts` | 中间产物注册表 `name → {kind, stage, ref, created_at, …}` |
| `costs` / `metrics` | 成本与用量（cost_usd/cost、token 估算、total_calls、coverage、stage_seconds、elapsed_seconds） |
| `plan_feedback` / `outline_feedback` / `review_feedback` | HITL 打回反馈（多轮由 `hitl_events` 累积合并） |
| `review` / `review_rounds` / `gap_rounds` / `gap_targets` | 审查结果 / 返工轮次 / 补检索轮次与缺口目标 |
| `hitl_events` / `followups` | 审批审计流 / 追问记录（thread 分组） |
| `degradations` / `partial` | 降级记录（`{code, stage, detail, at}`）/ 结果不完整标记（见 `fallback.md`） |
| `rating` / `memory` | 报告评价（good/normal/bad）/ 本次 run 命中的调研记忆摘要 |
| `tokens_used` / `token_limit` | token 预算刹车读写字段（tokens_used 依赖上游埋点，未埋点等价不限） |

**研究矩阵（现状形态）**：设计中的「公司×维度格子矩阵 + covered/gap/unresolved 三态」未实现为独立台账；运行时以 `plan.dims × plan.subtasks` 清单为派发单元，覆盖情况由 context 分段是否为空体现（空段走放宽重试与 `collect_partial` 事件），整体覆盖度以 `metrics.coverage` 记录（当前由来源数量启发式派生，`report_mapper.py:150`；`stage_splitter.py` 注释明示事实核查前不下发占位 coverage）。

**证据台账**：`sources` 列表——URL / 标题 / 正文（或摘要）/ **grade（1 权威可信 / 2 参考辅助 / 3 低质拒收，`quality_guards.grade_source` 域名与标题规则表）** / cost；跨并行 Agent 以共享 `visited_urls` + `scraped_cache` 天然去重；拒收来源记 `sources_rejected`。

**结论台账（Claim）**：未独立建表——结论内嵌在 `report.takeaways[{text, strength, refs}]` 与 `report.citations[{…, strength}]`，strength 四档（solid 实锤 / inferred 推断 / consensus 共识 / divided 分歧）；refs 指向 [n] 编号来源。

> 裁剪说明：原设计把"记忆层事实"与"状态层发现"拆成两套结构，实为同一实体的两个生命周期：任务内是 report 结论字段，跨会话沉淀进 `research_memory` 表（见 `memory.md`）。

**人工干预记录**：`hitl_events`（阶段 / 动作 confirm|retry / 反馈原文 / 时间），落 `hitl_events` 表，追加式，审批面板回放以此为准。

### 2.3 与其他模块的耦合

- **供调度派发**：worker 读 `run.stage` 决定执行体，产物写回 run 字段（见 `orchestration.md`）。
- **供上下文使用**：研究 context 全文存 `contexts` 表（`contexts:{run_id}`），report / review / followup 阶段按需加载（`runner.py::load_context`）。
- **供记忆投影**：任务收尾且审查通过（且无降级）时 `persist_run_memory` 沉淀 `research_memory` 表（见 `memory.md`）。
- **供安全横切**：错误信息经 `sanitize_error` 脱敏后才落 `run.error` / 推前端（见 `security.md`）。

### 2.4 关键设计点

- **断点续跑**：worker 与 SSE 连接解耦；断开不中断执行，重连 `?resume=true` 按落库阶段恢复；进程重启由 startup 钩子扫描 `running/pending` 自动 `kick_background`。
- **静默缺口是最危险的状态**：缺口要么回流补检索，要么报告显式「信息不足」+ `partial=true`，绝不静默跳过。
- **`next_action` 单一派生源**：`state_view()`（completed→report / waiting_approval→approval / failed→error / running|pending→resume / 其它→none），REST action 响应与前端恢复共用同一函数，避免两处判定漂移。

---

## 三、持久化 schema（实际）

全部落 SQLite 单文件 `data/research.db`（`REPORT_STORE_PATH` 可覆盖；WAL 模式，单连接 + RLock + `BEGIN IMMEDIATE` 事务）。无 LangGraph SqliteSaver。

### 3.1 表结构（`backend/storage/runs.py::_SCHEMA`，8 张表）

| 表 | 主键 | 说明 |
|---|---|---|
| `runs` | run_id | 主表：标量列（status/stage/intent/depth/model/costs/elapsed_seconds/review_rounds/gap_rounds/…）+ JSON 列（plan/outline/sources/stage_data/report/metrics/stage_seconds/progress/artifacts/hitl_events/followups/degradations/memory/review/…）+ progress_* 展平列 + `extra` 兜底列（未映射新字段自动 JSON 收纳，不丢数据） |
| `artifacts` | (run_id, name) | 产物正文外置（kind 决定 JSON / 文本存储） |
| `followups` | (run_id, idx) | 追问（question/answer/model/thread/time） |
| `hitl_events` | 自增 | 审批审计（stage/action/feedback） |
| `progress_history` | 自增 | 阶段历史事件 |
| `contexts` | run_id | 研究 context 全文（替代旧 `data/contexts/*.md`，旧目录仅迁移兜底读取） |
| `meta` | key | 库级元数据（迁移标记等） |
| `research_memory` | fp | 跨会话调研记忆（topic/run_id/payload，见 `memory.md`） |

### 3.2 查询口径

- 会话列表：`GET /research?limit=N` 读 runs 主表（含台账字段 cost_usd / token_consumed_total / elapsed_seconds），无分页 cursor。
- 状态恢复：`state_view` 从 run 行派生，不查台账子表；`artifacts/{name}` 按注册表 ref 取扁平字段 / contexts 表 / 磁盘路径。

### 3.3 迁移策略

- 增量列迁移：`_migrate_review_columns` / `_migrate_gap_columns` / `_migrate_memory_columns` 以 `PRAGMA table_info` 探测后 `ALTER TABLE ADD COLUMN`，向后兼容（新字段给默认值，不删旧字段）。
- 旧 JSON 存储 `data/reports.json` 仅作一次性迁移源（`LEGACY_REPORT_PATHS`），导入后不再使用；`data/contexts/*.md` 同理。
- 数据生命周期：90 天归档 / 超期清理**未实现**——runs 随用户删除（单删 / 批量删）级联清理子表；预算留待 `operations.md` 演进。
