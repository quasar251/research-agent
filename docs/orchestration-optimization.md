# 多 Agent 调度优化方案：提高调研效率

> 目标：在**不改变现有阶段语义（plan → research → outline → report → review）、HITL 两级审批、SSE 事件结构、成本台账口径**的前提下，压缩深度调研的端到端墙钟时间（目标 -30%~-50%）并降低 synthesize 阶段 token 成本。
> 本方案对应 `docs/orchestration.md` 中已设计但**尚未落地**的 worker 池与阶段内 map-reduce，属于"实现补齐 + 增量优化"，不是架构重构。

> **落地状态（2026-12 核对）**：P0-1 / P0-2 / P1-1 / P1-2 / P2 **均未实施**——`RESEARCH_MAX_PARALLEL` / `SECTION_WRITE_PARALLEL` / `PREWARM_ENABLED` 环境变量不存在，`backend/stages/section_writer.py` 与配套测试未创建。§1 的现状与行号引用（`runner.py:310/436/719`、`sse.py:567`、两段式 gather 等）经核对**与当前代码一致**，仍可作为实施依据。

---

## 1. 现状与瓶颈定位

当前运行时调度链路（代码证据为本仓库实际实现）：

```
backend/api/sse.py _run_worker
  └─ run_stage_plan          # LLM 规划
      └─ HITL 审批（阻塞等待用户）
  └─ run_stage_research      # runner.py:436
      └─ _run_task_agents    # runner.py:310：每子任务 1 个 Researcher 实例
          └─ asyncio.gather 全部首轮 → 全部完成 → 再 gather 空结果重试轮
      └─ SourceTriageSkill   # 来源分级
  └─ run_stage_outline → HITL 审批（阻塞）
  └─ run_stage_report        # runner.py:719：一次 write_report 写完整篇
  └─ reviewer.review         # 致命问题 → 整篇重写（再走一次 run_stage_report）
```

| # | 瓶颈 | 位置 | 影响 |
| --- | --- | --- | --- |
| B1 | 并行无上限：6 个 deep 子任务同时起 6 个 Agent，每个内部再按 `DEEP_RESEARCH_CONCURRENCY=4` 扇出 | `runner.py:357-362` | 撞 LLM/搜索限流 → 重试 → 尾延迟放大；文档承诺的固定 worker 池未实现 |
| B2 | 重试全局等待：空结果子任务要等**所有** agent 首轮结束后才批量重试 | `runner.py:403-417` | 检索阶段墙钟 ≈ 2 × 最慢子任务，而非 max(首轮慢者, 重试者) |
| B3 | 报告撰写单点大调用：全量 context 一次 `write_report` | `runner.py:751-765` | synthesize 是最长串行段；prompt 长度随素材线性增长 |
| B4 | 审查返工整篇重写 | `sse.py:781` + `runner.py:709-715` | 一处致命问题 = 全报告 token + 时间翻倍 |
| B5 | HITL 等待期后端完全空闲 | `sse.py:474-475` / `622` | 用户审批的分钟级空窗没有被利用 |
| B6 | 各子 Agent 检索结果重叠，仅在汇总时按 URL 去重 | `runner.py:_absorb` | 重复内容进入撰写 prompt，白烧 token |

---

## 2. 优化项设计

### P0-1 检索阶段：worker 池 + 单任务即时重试

**改动点**：`backend/stages/runner.py` 的 `_run_task_agents`。

1. 引入模块级 per-loop 信号量（复用 `backend/context/jev_filter.py:46-53` 的 `WeakKeyDictionary[loop, Semaphore]` 模式，避免跨事件循环绑定问题）：

   ```python
   # 新增：research 阶段并发度，默认 4，可经环境变量覆盖
   _RESEARCH_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = ...
   def _research_concurrency() -> asyncio.Semaphore:
       # RESEARCH_MAX_PARALLEL 默认 4
   ```

2. 每个子任务封装为一个自包含 coroutine `_run_one(idx, task, gap_queries)`：
   - `async with _research_concurrency():` 包住 `agent.conduct_research()`；
   - 首轮 context 为空 → **在同一个 coroutine 内立即**用 `_broaden_task(task)` 降级重试一次（不再等全体）；
   - 返回 `(idx, task, agent)`，`_absorb` 汇总逻辑不变。
3. 删除现有的两段式 gather（首轮 gather + 重试 gather），改为一次 `asyncio.gather(*[_run_one(...)])`。

**兼容性**：
- `shared_urls` / `shared_cache` 继续跨 agent 共享（语义不变）；
- SSE 里程碑事件（子任务开始/完成经 `emit_progress`）保持逐子任务上报，且因即时重试的加入，进度粒度更细；
- 单 agent 失败仍被 `return_exceptions=True` 隔离。

**收益**：限流错误率下降；检索阶段墙钟从 `2 × 最慢` 收敛到 ≈ 并发排队下的 `max(单任务含重试)`；子任务 > 并发度时按批排队而不是全员轰击。

### P0-2 撰写阶段：章节级 map-reduce 并行写作

**改动点**：`backend/stages/runner.py` 的 `run_stage_report`，新增 `backend/stages/section_writer.py`。

设计：

```
run_stage_report
  ├─ map（并行，信号量 4）
  │    对 outline 每个章节：
  │      1. 选段：从 context 的「## 子任务 N」分段中挑该章节相关段
  │         （先关键词/嵌入相似度匹配，失败则全段兜底）
  │      2. write_section(prompt=章节标题+格式规范+相关段, sources=子集)
  ├─ reduce（1 次轻量调用）
  │    章节间去重提示 + 执行摘要 + 核心结论 + 过渡衔接
  └─ 组装：沿用 markdown_to_real_report 做最终校验映射
```

关键约束：
- `_outline_prompt` 的大纲执行规则（标题逐字一致、不加序号）拆分为 per-section prompt，规范仍来自单一真源 `backend/report_spec.py`；
- 引用编号一致性：reduce 阶段统一重排引用序号，`markdown_to_real_report` 的溯源校验不变；
- **失败降级**：任一章节 writer 失败 → 该章节回退用「素材摘要式」产物（复用 `_build_summary_fallback` 的按章节截取逻辑）并记 degradation `section_writer_fallback`，不整篇判死；
- 章节数 ≤ 2（simple 模式短报告）或 outline 为空 → 走原单次 `write_report` 路径，行为不变。

**收益**：synthesize 墙钟 ≈ 单章节撰写时间 + 一次 reduce（6 章节约提速 3~4 倍）；每次调用的 context 输入缩到 ~1/6，token 成本下降。

### P1-1 审查返工：章节级重写在 P0-2 之上自然获得

**改动点**：`backend/stages/reviewer.py` 致命问题清单增加 `section` 归因字段（问题文本匹配章节标题即可，报告本就有明确 `##` 结构）；`sse.py` 返工路径调用 `run_stage_report(review_feedback=..., only_sections=[...])`：
- 命中章节：带返工意见重跑该章节 writer；
- 未命中章节：直接复用上一稿文本，零 LLM 调用。

**收益**：返工成本从 O(全报告) 降到 O(问题章节数)。

### P1-2 HITL 等待期投机预热

**改动点**：`backend/api/sse.py`。
- 发出 outline `approval_event` 的**同时**启动后台任务 `_prewarm_writing`：把 context 按拟定大纲章节做一次相关段匹配 + 每章节要点压缩缓存（纯本地 + 少量廉价 LLM 调用，可用 lite 模型）；
- 用户批准后 `run_stage_report` 直接读缓存；用户打回改大纲 → 缓存作废（按大纲 hash 作 key）。
- align 审批等待期同理，把 `run_stage_memory_reuse`（现于 research 前串行执行，`sse.py:567`）提前到与等待重叠。

**收益**：把分钟级人工空窗转成计算时间，用户感知延迟直接减掉预热段。风险可控：预热产物只是缓存，不进正式台账（成本单记 `prewarm` 便于回滚评估）。

### P2 跨 Agent 证据去重前移（可选，后置）

在 `run_stage_research` 汇总后、撰写前，用 `vector_store` 对各子任务 context 分段做嵌入近似重复检测，合并近重复证据段。仅当 P0-2 上线后发现章节选段重叠仍明显时再做。

---

## 3. 配置与可观测

| 项 | 值 | 说明 |
| --- | --- | --- |
| `RESEARCH_MAX_PARALLEL` | 默认 4 | P0-1 检索 worker 池并发度，env 覆盖 |
| `SECTION_WRITE_PARALLEL` | 默认 4 | P0-2 章节 writer 并发度 |
| `PREWARM_ENABLED` | 默认 true | P1-2 开关，异常可一键关闭回退串行 |

可观测（复用现有 `StageTimer` + `runs.py` 台账）：
- `stage_seconds` 新增细分键：`research_queue`（排队等待信号量的时间）、`synthesize_map` / `synthesize_reduce`；
- degradations 新增 code：`section_writer_fallback`、`research_partial`（语义不变）；
- SSE `collect_timing` 事件在并发排队下仍按 2s 节流刷新，前端不需改造即可显示。

**效率验收指标**（对照 `evals/` 现有 benchmark 跑同题前后各 3 次取中位数）：
1. deep 模式端到端中位墙钟时间 -30% 以上；
2. synthesize 阶段 input token 总量 -40% 以上（章节选段生效的直接证据）；
3. 限流类降级（429/retry）次数不上升；
4. 报告结构校验（`report_spec.py` 体检规则）通过率不下降。

---

## 4. 实施顺序与测试

| 步骤 | 内容 | 文件 | 验证 |
| --- | --- | --- | --- |
| 1 | P0-1 worker 池 + 即时重试 | `stages/runner.py` | 新增 `tests/test_research_worker_pool.py`（Mock Researcher 断言并发峰值 ≤ 4、空结果同 coroutine 内重试、异常隔离）；跑通现有 `tests/` 全量 |
| 2 | P0-2 章节 map-reduce | `stages/runner.py` + 新 `stages/section_writer.py` | `tests/test_section_writer.py`（选段匹配、失败降级、引用重排）；`backend/smoke_test.py` 离线链路 |
| 3 | P1-1 章节级返工 | `stages/reviewer.py` + `api/sse.py` | 返工用例断言只重写命中章节 |
| 4 | P1-2 投机预热 | `api/sse.py` | 大纲打回时缓存失效用例；`PREWARM_ENABLED=false` 回退路径 |

每步独立可发布、可回滚（各自有 env 开关或路径回退）。全程离线 Mock 可测，不依赖真实 API key。

---

## 5. 明确不做的事

- **不复活 `multi_agents/`**：旧 LangGraph 8-Agent 编排每步过 SMART_LLM、流程更长，仅作保留代码，优化不以其为目标；
- 不改 HITL 两级审批的产品语义（只把等待期利用起来）；
- 不改前端 StageData 结构（`stage_splitter.py` 输出契约不变）；
- 不做"每格子一 agent"的无界并行（`docs/orchestration.md` §2.1 已定性为反模式）。
