# 多 Agent 调度优化方案（LangGraph 版）：提高调研效率

> 目标：在**不改变现有阶段语义（plan → research → outline → report → review）、HITL 两级审批产品行为、SSE 事件结构、成本台账口径**的前提下，用 LangGraph 重建调度层，压缩深度调研端到端墙钟时间（目标 -30%~-50%），并新增断点续跑能力。
> 依据：`langgraph>=0.2.76` + `langgraph-checkpoint>=2.0.26` 已在 `pyproject.toml:54-55`（由 `backend/stages/graph.py` 使用，开关 `USE_LANGGRAPH_GRAPH`）；旧 `multi_agents/` 目录已移除，其 8-Agent 角色体系**不复活、不迁移**，仅作历史设计参考（见 git 历史）。
> 落地状态（2026-12 核对）：**步骤 1 已完成**——阶段动作层 `backend/stages/flow.py`、LangGraph 骨架 `backend/stages/graph.py` 已落地，`sse.py` 的 `_run_worker` 双执行器分流（`USE_LANGGRAPH_GRAPH`，默认 1）接通，旧内联 while 实现已删除、改由 `run_loop` 复用同一份阶段动作。步骤 2-5 未实施。§1 的行号引用基于步骤 1 之前的实现，保留作为历史依据（现有等价实现见 `flow.py`）。

---

## 1. 现状与瓶颈定位

当前调度是手写异步流水线（`backend/api/sse.py::_run_worker` 串行 await 各 `run_stage_*`）：

```
backend/api/sse.py _run_worker
  └─ run_stage_plan          # LLM 规划
      └─ HITL 审批（阻塞等待用户，后台空闲）
  └─ run_stage_research      # stages/runner.py:436
      └─ _run_task_agents    # runner.py:310：每子任务 1 个 Researcher 实例
          └─ asyncio.gather 全部首轮 → 全部完成 → 再 gather 空结果重试轮
      └─ SourceTriageSkill   # 来源分级
  └─ run_stage_outline → HITL 审批（阻塞）
  └─ run_stage_report        # runner.py:719：一次 write_report 写完整篇
  └─ reviewer.review         # 致命问题 → 整篇重写（再走一次 run_stage_report）
```

| # | 瓶颈 | 位置 | LangGraph 对应解法 |
| --- | --- | --- | --- |
| B1 | 并行无上限：deep 6 子任务同时起 6 个 Agent，每个内部再按 `DEEP_RESEARCH_CONCURRENCY=4` 扇出，撞限流 | `runner.py:357-362` | `Send` 动态 fan-out + `max_concurrency` 固定 worker 池（`docs/orchestration.md` §2.1 承诺但未实现的方案） |
| B2 | 重试全局等待：空结果子任务要等**所有** agent 首轮结束后才批量重试，检索墙钟 ≈ 2×最慢 | `runner.py:403-417` | 每子任务一个 worker 节点调用，重试在节点内部即刻发生，彼此独立 |
| B3 | 报告撰写单点大调用：全量 context 一次 `write_report`，synthesize 是最长串行段 | `runner.py:751-765` | 章节级 `Send` map-reduce（section_writer ×M → chief_editor reduce） |
| B4 | 审查返工整篇重写：一处致命问题 = 全报告 token + 时间翻倍 | `sse.py:781` + `runner.py:709-715` | reviewer 输出按章节归因 → 条件边只把问题章节送回 writer |
| B5 | HITL 等待期后端完全空闲；**检索进行中**页面关闭/服务重启该阶段作废（审批点已有阶段级持久化续跑） | `sse.py:474-475` / `622`；`sse.py:277-281` | `interrupt()` 挂起 + checkpointer 落盘：等待期跑投机预热，重启后可恢复到**子任务粒度** |
| B6 | 各子 Agent 检索结果重叠，仅汇总时按 URL 去重，重复内容进撰写 prompt | `runner.py::_absorb` | state reducer 合并 + 撰写前向量近重复段合并（§5） |

## 2. 为什么用 LangGraph（以及它不解决什么）

**带来**：
1. `Send` API 动态 fan-out——按子任务数/章节数派发不定数量 worker，天然是 map-reduce，替代手写 gather + 信号量；
2. `interrupt()`——两级 HITL 变成图内断点，替代 `sse.py` 现有「action 只改状态 → resume 订阅重放 worker」的手写状态机（`routes.py` `/research/{id}/action` + `sse.py::_resume_stream`）；
3. checkpointer——**阶段内断点续跑**：现有 `_resume_stream`（`sse.py:277-281`）已能从 `run.stage` 做**阶段级**重启续跑，但检索/撰写进行到一半重启，该阶段从头重跑；checkpointer 让恢复粒度细到**子任务/章节级**（已完成的 Send worker 结果落盘，重启只补缺口）。这是增量能力，不是从零到一；
4. `astream` 节点事件——直接映射前端 DAG 阶段卡片，进度归因更干净。

**依赖核对（重要）**：`langgraph>=0.2.76` 与 `langgraph-checkpoint>=2.0.26` 已在 `pyproject.toml:54-55` 且已锁定于 `uv.lock`，但 **`langgraph-checkpoint-sqlite`（AsyncSqliteSaver）不在依赖里**，步骤 4 需新增该包（或改用现有 `storage/runs.py` 的 SQLite 连接自实现 `BaseCheckpointSaver`，避免新依赖）。方案按前者列，实施时二选一。

**不解决（仍需自己做）**：
- LLM/搜索限流：`max_concurrency` 只限节点并发数，Researcher 内部二级扇出仍需 per-loop `Semaphore`（复用 `context/jev_filter.py:46-53` 模式）；
- 成本台账：LangGraph 不计费，`costs` 仍由节点返回值 reducer 累加进 `storage/runs.py`；
- 章节选段质量：embedding 相似度阈值需要调参。

## 3. 目标架构

新建 `backend/stages/graph.py`，一张 StateGraph 承载全流程；现有 `run_stage_*` 函数降级为**节点实现体**（业务逻辑不动，只是被节点调用），最大限度复用已验证代码。

```
plan ──→ [interrupt: 计划审批] ──→ memory_reuse ∥ research_fanout（并行支路）
                                                    │ Send ×N（子任务，max_concurrency=4）
                                                 research_worker（节点内空结果即刻重试）
                                                    │
                                                 collect_reduce（URL/来源去重合并 + triage）
                                                    │
                                                 outline ──→ [interrupt: 大纲审批]
                                                    │              ▲
                                                prewarm ──────────┘（等待期后台预热章节选段）
                                                    │
                                                 section_writer ×M（Send，max_concurrency=4）
                                                    │
                                                 chief_editor（去重/摘要/引用重排，1 次轻量调用）
                                                    │
                                                 reviewer ──条件路由（三分支）──┬─ ok / 达上限 → done（记忆闸门 + 交付）
                                                                               ├─ 全部致命=证据不足且轮次未超
                                                                               │   → gap_refetch（Send 复用 worker 池）
                                                                               │     → chief_editor 重写（不重跑大纲）
                                                                               └─ 其他致命 → 命中章节 section_writer 返工
```

**必须保留的现有路由语义**（`sse.py:884-945`，图化时逐条对应，不得丢失）：
- 回流式补检索分支：仅当致命 code 集合 ⊆ `{semantic_insufficient}`、缺口数 ≥ `GAP_TRIGGER_MIN`、`gap_rounds < MAX_GAP_ROUNDS` 时走 `research_gap`（定向补检索后**回 report 重写、不重跑大纲**）；出现 refute/citation/structure 致命则必须走改写分支；
- 审查通过后的**记忆闸门**：ok 且非 degraded/超限且无 degradations → `persist_run_memory`；否则撤回同主题旧记忆（`delete_memory`）。done 节点必须承载这两条副作用；
- `MAX_REVIEW_ROUNDS` 超限时 `status=max_rounds_exceeded`、feedback 清空、交付 partial——对应图路由「达上限 → done」。

### 3.1 State 设计

```python
class ResearchState(TypedDict):
    run_id: str
    query: str
    depth: Literal["simple", "deep"]
    plan: dict                    # {dims, subtasks, deliverables}
    subtasks: list[dict]          # {task, gap_queries}，worker 派发单元
    context_chunks: Annotated[list[str], merge_chunks]   # reducer：按子任务序号合并
    sources: Annotated[list[dict], merge_sources_unique] # reducer：URL 去重
    visited_urls: Annotated[set, operator.or_]           # 替代 _run_task_agents 的共享参数
    outline: list[str]
    sections: dict[str, str]      # 章节标题 → 草稿
    review_issues: list[dict]     # {section, severity, detail}
    costs: Annotated[float, operator.add]
    stage_seconds: dict
    degradations: Annotated[list, operator.add]
```

跨 worker 共享 `visited_urls/scraped_cache` 从函数参数改为 state reducer——这是图化后最需要注意的语义迁移：LangGraph 超步模型下并发分支各写各的 delta，由 reducer 合并，`scraped_cache`（页面正文缓存）保留为进程内共享 dict（非 checkpoint 状态，太大）。

### 3.2 节点设计

- **research_worker**（B1/B2）：由 `research_fanout` 经 `Send("research_worker", {...})` 派发；编译时 `with_config(max_concurrency=4)` 实现固定 worker 池。节点体即现有 `_run_task_agents` 里 `_make_agent` + 首轮/`_broaden_task` 重试逻辑，重试在同一节点调用内完成。失败单点隔离：节点内 try/except，产出空 chunk + degradation，不 raise。
- **section_writer**（B3）：由 `chief_plan` 后 `Send("section_writer", {section, related_chunks})` 派发。选段：从 `context_chunks` 的「## 子任务 N」分段按关键词/嵌入相似度匹配相关段，失败全段兜底。per-section prompt 从 `_outline_prompt` 拆分（标题逐字一致、不加序号的规则保留），格式规范仍来自单一真源 `backend/report_spec.py`。失败降级：该章节回退 `_build_summary_fallback` 素材摘要，记 degradation `section_writer_fallback`。
- **chief_editor**：单次轻量调用做章节间去重 + 执行摘要 + 引用序号统一重排；产物仍走 `markdown_to_real_report` 校验映射，`report_spec` 体检规则不变。
- **reviewer + 条件边**（B4）：reviewer 节点复用 `stages/reviewer.py`。现有输出为 `{ran, findings, fatal, fixable}`（`reviewer.py:344`），无章节归因；新增 `section` 字段按报告 `##` 标题匹配 fatal 文本，**匹配不到的 fatal 回退整篇重写**（不能因为归因失败就漏改）。路由函数只把命中章节送回 `section_writer`，未命中章节零调用。reviewer 本身有墙钟预算（超时降级 `ran=False` 纯机械结论），图化后保留；返工循环上限沿用现有轮次 cap + 步数 guard，超限交付 partial。
- **HITL**（B5）：`plan` 后与 `outline` 后各一个 `interrupt()`。`sse.py` 发出 approval_event 的 payload 改为 interrupt 载荷；用户批准/打回仍走既有 `/research/{id}/action` 端点（`routes.py`），端点内部从「只改状态等 resume 订阅」改为 `graph.ainvoke(Command(resume={approved, feedback}), config={"thread_id": run_id})`，**前端调用方式与 SSE 契约不变**。打回重做以 `prev_plan`/feedback 作增量修订输入（沿用现有 `run_stage_plan` 语义）。
  注意：现有 worker 循环带三重硬刹车（墙钟 `RUN_WALL_CLOCK_SECONDS` / token 预算 / `RUN_MAX_STAGE_STEPS`，`sse.py:325-338`）。图化后这些 guard 必须等价保留：reviewer→writer 条件边循环用 `recursion_limit` + state 内步数计数实现 loop_guard，墙钟/token 检查放在节点包装层，超限收敛到「有报告→审批态 / 无报告→failed」的现有语义，不得静默丢失。
- **prewarm**：挂在大纲 interrupt 恢复后的边上、正式撰写前——把章节选段匹配 + 要点压缩算完缓存（按大纲 hash 作 key）；大纲被打回变更则 key 失配自动作废。align 等待期把 `run_stage_memory_reuse` 挪为并行支路。

### 3.3 兼容与降级

- SSE 事件契约不变：节点开始/结束经 `astream` 映射到现有 `stage_event / progress_event / approval_event`；`StageTimer` 移入节点包装层，`stage_seconds` 键名沿用，新增细分 `research_queue`、`synthesize_map`、`synthesize_reduce`。
- simple 模式：同一张图，plan 固定 3 子任务、section_writer 退化为单章节节点（等价现行为），**不维护第二套代码路径**。
- 迁移开关：`USE_LANGGRAPH_GRAPH=1`（默认开；置 0 走现 `_run_worker` 串行路径），两套并存到 §6 验收通过后再删旧路径。

## 4. LangGraph 版本对比要点

| 关注点 | 手写 asyncio（旧方案） | LangGraph |
| --- | --- | --- |
| worker 池 | 手动 per-loop Semaphore | `max_concurrency` 编译参数 |
| 动态 fan-out | 手动 gather 列表推导 | `Send` API |
| HITL | sse.py 手写状态机 + 轮询 | `interrupt()` + `Command(resume)` |
| 断点续跑 | 做不到（进程内协程） | checkpointer 落 SQLite |
| 阶段进度事件 | 回调穿透三层函数 | `astream` 节点事件 |
| 调试 | 断点 + log | LangGraph Studio 可视化（本地 `langgraph up`，仅开发用） |
| 代价 | — | 新增 graph.py 抽象层；state reducer 心智负担；版本升级跟随 |

## 5. 可观测与配置

| 项 | 值 | 说明 |
| --- | --- | --- |
| `USE_LANGGRAPH_GRAPH` | 默认 1 | 总开关，置 0 回退旧路径 |
| `RESEARCH_MAX_PARALLEL` | 默认 4 | research_worker max_concurrency |
| `SECTION_WRITE_PARALLEL` | 默认 4 | section_writer max_concurrency |
| `CHECKPOINT_DB_PATH` | 默认随 `DB_PATH` | SQLite checkpointer 落库位置 |

台账：`runs.py` 继续记成本/阶段耗时（reducer 汇总后写入），prewarm 成本单记 `prewarm` 键，便于评估预热收益与回滚。

## 6. 实施顺序与测试

| 步骤 | 内容 | 产出 | 验证 |
| --- | --- | --- | --- |
| 1 ✅ | 阶段动作层 + 线性图骨架 + 双执行器分流开关（**已完成**） | `stages/flow.py`、`stages/graph.py`、`api/sse.py` | `tests/stages/test_stage_flow_graph.py`（10 例）：图与循环阶段序列等价、可从非 plan 阶段起跑、三分支路由、三重硬刹车、未知阶段兜底、两条 worker 入口均跑通；既有 `tests/` 无新增失败 |
| 2 | research 接 `Send` + `max_concurrency=4` + 节点内即时重试（B1/B2） | graph.py | 新增 `tests/stages/test_research_worker_pool.py`（待落地）：并发峰值 ≤4、空结果节点内重试、单点失败隔离 |
| 3 | 章节 map-reduce：section_writer / chief_editor（B3） | `stages/section_writer.py` | `tests/stages/test_section_writer.py`（待落地）：选段匹配、失败降级、引用重排；`backend/smoke_test.py` 离线链路 |
| 4 | HITL 改 `interrupt()` + SQLite checkpointer（B5）；新增 `langgraph-checkpoint-sqlite` 依赖（或自实现 saver） | graph.py + sse.py/routes.py resume 通道 + pyproject.toml | **检索中途**服务重启按 `thread_id` 恢复、已完成 worker 不重跑的用例；审批打回→增量重规划用例；action→Command(resume) 契约不变回归 |
| 5 | reviewer 章节归因 + 条件边返工（B4）+ prewarm 节点 | reviewer.py 输出结构调整 | 返工只重写命中章节 writer 的断言；大纲变更→预热缓存失效用例 |

步骤 1 是纯等价重构（行为不变，先建骨架）；2-3 拿到大部分提速；4 是 LangGraph 独有能力；5 收尾。每步独立可回滚（开关置 0）。全程离线 Mock 可测，不依赖真实 API key。

**效率验收指标**（`evals/quality_eval/benchmark.py` 固定题集，新旧路径各 3 次取中位数）：
1. deep 端到端中位墙钟 **-30%** 以上；
2. synthesize input token 总量 **-40%** 以上；
3. 限流类降级（429/retry）次数不上升；
4. `report_spec.py` 体检通过率不下降；
5. 步骤 4 后：检索/撰写中途重启的 run 恢复完成率 100%，且已完成子任务/章节不重复计费（对照台账 costs）。
6. 语义回归：gap 回流触发条件、记忆闸门（通过沉淀/未通过撤回）、超限 partial 交付三类行为与旧路径逐一一致（各配一个离线用例）。

## 7. 明确不做的事

- 不复活已移除的 `multi_agents/` 8-Agent 角色体系（Human/Chief Editor/Revisor…）与 `ag2/` 设计，仅作历史参考；
- 不改前端 StageData 结构（`stage_splitter.py` 输出契约不变）；
- 不引入 langgraph-cli 部署 / LangGraph Platform，仍由 `backend/serve.py`（uvicorn/FastAPI）承载，checkpointer 用本地 SQLite；
- 不做「每格子一 agent」无界并行（`docs/orchestration.md` §2.1 已定性为反模式）。
