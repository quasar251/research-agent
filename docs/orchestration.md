# 调度 Orchestration

> 落地实现是 `backend/api/sse.py` 的**阶段状态机 worker** + `backend/stages/` 阶段执行体；本文以当前代码为准。

---

## 1. 职责

调度 = 阶段状态机上的**串行派发 + 阶段内并行**：worker 按 `run.stage` 执行当前阶段、写回状态、推进下一阶段；缺口回流与审批停在状态字段上，由订阅续跑恢复。

关键定位：调度器（原设计称 Supervisor）**不是 Agent 角色**——它不产出结论，只负责「谁在何时做什么」。实现载体是 `_run_worker` 循环（`backend/api/sse.py`），无独立进程、无图框架。

---

## 2. 阶段状态机（实际）

内部阶段 `STAGE_ORDER = plan → research → outline → report → review → done`（`backend/storage/schema.py:17`），另有回流分支 `research_gap`；对前端展示收敛为三阶段 `align / collect / synthesize`（映射表 `_STAGE_TO_DISPLAY`，`backend/api/sse.py:59`）。

| 内部阶段 | 做什么 | 执行体 | 出口 |
| --- | --- | --- | --- |
| plan | LLM 生成调研规划（dims + subtasks + deliverables） | `stages/planner.py::generate_plan` | 停 `waiting_approval / awaiting=plan` |
| research | 按审核子任务并行检索 + 生成大纲 | `stages/runner.py::run_stage_research` + `planner.generate_outline` | 停 `waiting_approval / awaiting=outline` |
| outline | retry 时仅重生成大纲（复用已有 context，不重复检索） | `run_stage_outline` | 再停 `awaiting=outline` |
| research_gap | 审查判定「证据不足」后定向补检索，结果追加证据池 | `run_stage_gap_refetch` | 回 `report` 重写 |
| report | 按大纲撰写报告 + markdown → RealReport 映射 | `run_stage_report` + `stages/report_mapper.py` | 进 `review` |
| review | 机械层 + LLM 语义层审查；fatal 自动返工 | `stages/reviewer.py`（经 `skills/report_reviewer.py` 薄封装） | pass→`done`；fatal→回 `report` 或 `research_gap` |

两级 HITL 审批（plan / outline）对 simple 与 deep **统一生效**（`backend/api/sse.py:579` 注释明示）。审批不用 interrupt 原语：worker 写 `status="waiting_approval"` 后直接 return，`POST action` 只改状态，客户端再订阅 `GET events?resume=true` 续跑。

### 2.1 阶段内并行（实际形态）

research 阶段是「每子任务一个 Agent 的 map-reduce」：

- **派发粒度 = 子任务**：`runner.py::_run_task_agents` 为每个子任务建一个 `Researcher(report_type="subtopic_report")` 实例，`asyncio.gather(..., return_exceptions=True)` 并行执行——单 Agent 失败不连累其它。
- **并发度不设独立旋钮**：并行度 = 子任务数（simple 3 / deep 6，`planner.py` 子任务数常量），靠子任务数量封顶而非 worker 池；旧文档「固定 worker 池默认并发 4」未实现。
- **跨 Agent 去重共享**：实例间共享 `visited_urls` 集合与 `scraped_cache`（URL → 已抓正文），同一页面不重复抓取；汇总时按子任务分段拼接 context、来源按 URL 去重合并、成本累加。
- 阶段间仍是严格线性（含 gap 回流环），依赖即阶段顺序，无跨阶段乱序派发。

**先广后深检索**（collect 内的「深」）：检索结果逐 URL 抓正文入证据池（非只留摘要）；抓取深度由配置封顶——`MAX_SEARCH_RESULTS_PER_QUERY=4`、`MAX_ITERATIONS=2`、正文块上限 `BROWSE_CHUNK_MAX_LENGTH=8192`（`backend/config/settings.py` 桥接 + `variables/default.py`），PDF 走 PyMuPDF、失败不入库记 `sources_rejected`。

---

## 3. 与其他模块的耦合

- **读 / 写状态**：每次迭代从 SQLite 重读 run 行（`store.get`），阶段产物写回 run 字段（plan / outline / sources / report / metrics…），见 `state.md`。
- **聚合**：`report_mapper.py` 把 markdown 映射为结构化报告（章节 / 引用 / 图表 / 核心结论带 strength）；合成侧不做多 Agent 结论去重拼接，去重发生在来源合并（按 URL）与章节归并（按规范骨架）。

---

## 4. 缺口回流（迭代式缺口填补）

实现为「审查 → 定向补检索」回流环，而非矩阵格子重派：

1. review 阶段 `reviewer.py::extract_evidence_gaps` 提取「无证据支撑的承重主张」（verdict=insufficient；refute 证伪类补检索无效，直接走改写）。
2. 全部致命都是 `semantic_insufficient` 且有可定向子任务、`gap_rounds < MAX_GAP_ROUNDS`（=1，`sse.py:74`）→ 进 `research_gap`：每个子任务只围绕其缺口主张检索（`subtopics=缺口主张集合`），追加进证据池后回 `report` 重写，**不重跑大纲、不重检索已覆盖部分**。
3. 超限或混合致命 → 纯改写返工（`review_feedback` 注入写作 prompt）；`review_rounds > MAX_REVIEW_ROUNDS`（=1，`sse.py:71`）→ 交付当前版本并标 `max_rounds_exceeded`。
4. **绝不静默跳过**：未补上的缺口在报告里显式「信息不足」标注，`done` 事件带 `partial` 标记。

---

## 5. HITL 审批点

- 注入点：plan 完成后（`approval hint="plan"`）与大纲生成后（`approval hint="outline"`），worker 停下 return。
- 审计：每次 confirm / retry 追加 `hitl_events`（阶段 / 动作 / 反馈原文 / 时间），落 SQLite `hitl_events` 表。
- 打回：`retry` 写 `plan_feedback` / `outline_feedback` 并把 `stage` 拨回对应阶段重做；多轮反馈由 `_accumulated_feedback`（`sse.py:139`）从 hitl_events 累积合并，重放时以事件流为权威源。

---

## 6. 跨会话记忆注入（持续监测的调度侧）

plan 阶段先 `stages/memory.py::recall_memory` 按主题指纹召回同主题已验收记忆，注入 `memory_prompt_block` 做增量续研（跳过已完结维度）；research 阶段 `run_stage_memory_reuse` 复用时效内来源并入证据池，不重复抓取。记忆侧细节见 `memory.md`。

---

## 7. 关键设计点

- **对比预期与落地**：预期产出 = 规划子任务清单；实际落地 = 各子任务 context 分段，空段走放宽重试与显式标记。
- **聚合不用简单拼接**：来源分级准入在检索后（`skills/source_trier.py` + `quality_guards.grade_sources`）；审查阶段独立 pass 做证据核验（`reviewer.py` 机械层 + 语义层）；结论强度（solid/inferred/consensus/divided）由映射与审查标注。
- **阶段感知**：先规划、再检索、后撰写审查；依赖未满足（上一阶段未 confirm）不推进。

---

## 8. 生产级关注点

### 8.1 循环终止（三重刹车，已实现）

`_run_worker` 每轮迭代顶部判定（`sse.py:328-378`）：

| 刹车 | 阈值（默认） | 触发后 |
| --- | --- | --- |
| 墙钟 | `RESEARCH_WALL_CLOCK_SECONDS=1800` | 有报告 → `waiting_approval + awaiting="done"`（可操作：接受/续跑/放弃）+ `degradations[wall_clock_timeout]` + `partial`；无报告 → `failed` |
| token 预算 | `RESEARCH_TOKEN_LIMIT=300000`（读 `run.tokens_used`，上游未埋点则等价不限） | 同上（`token_budget_exceeded`） |
| 跨阶段总步数 | `RESEARCH_MAX_STAGE_STEPS=40`（兜底审查↔返工↔补检索互踢） | 同上（`loop_guard`） |

叠加阶段内局部上限：`MAX_REVIEW_ROUNDS=1`、`MAX_GAP_ROUNDS=1`。

### 8.2 并发与去重

- 并行只存在于 research 阶段内（子任务级），无全局 worker 池；限流由 LLM 重试退避吸收（`utils/llm.py` + `utils/resilience.py`，见 `fallback.md` §3.1）。
- 去重是**确定性幂等**：来源按 URL 去重合并（`merge_sources`），抓取按 `scraped_cache` / `visited_urls` 共享去重，追问按 index 定位。

### 8.3 幂等与静默缺口

- run 以 `run_id` 为幂等键：worker 重入按 `run.stage` 续跑，产物写回整字段覆盖，不重复追加台账。
- 缺口必须回流补检索或显式标注，`collect_partial` progress 事件把部分完成告知前端（`runner.py:509`）。
