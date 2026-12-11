# 失败兜底策略 Fallback

> 本文是 `reliability.md` 的**兜底子规范**：`reliability.md` 定义"错误怎么分类、怎么重试"（原则层），本文定义"**每个具体故障点退到哪里、以什么形态交付**"（执行层）。
> 两者关系：`reliability.md` §2/§3 给出 LLM / 工具的重试与熔断**规则**，本文给出五层纵深防御的**落点与代码映射**；策略冲突时以本文为准。
> 定位：兜底不是"吞掉出错"，而是**在每一层用最小代价把失败转换为可交付的降级结果，且降级必须可见、绝不静默**。

---

## 1. 设计原则

兜底策略遵守五条硬原则，任何兜底实现不得违反：

| # | 原则 | 含义 | 反面（禁止） |
|---|---|---|---|
| P1 | **分类先于动作** | 每个故障先按 `reliability.md` §1 归类（瞬时 / 可恢复 / 不可重试 / 静默缺口），再选动作 | 所有异常一把 `except` 全吞 |
| P2 | **降级而非失败** | 能力可退化时返回降级结果，而不是直接抛错让任务死掉 | 单点失败 → 整条流水线失败 |
| P3 | **降级必须可见** | 任何降级写入 `run.degradations[]` 并推给前端，最终交付带降级徽标 | 降级后假装一切正常 |
| P4 | **静默缺口禁止** | 缺口要么重派、要么显式标 `unresolved`（`orchestration.md` §4） | 空结果被静默放过 |
| P5 | **兜底有上限** | 每类重试有次数上限，另有熔断 + 墙钟 + token 预算兜住"无限重试 / 无限循环" | 无界重试、无界循环 |

**降级产出契约**（P2 + P3 的落地）：`partial` 与 `degraded` 是**两个正交维度**，各自独立、不互相强制——

- `partial`（结果完整性）：`true` 表示结果**不完整**（有子任务 `unresolved`、有阶段未完成）。由"覆盖度"决定，与是否降级无关。
- `degraded`（过程降级）：非空数组表示**过程中走过降级路径**（无论最终结果是否完整）。每条含 `{ code, stage, detail, at }`。

```json
// 典型组合
{ "partial": true,  "degraded": [...] }   // 降级且结果不完整（如报告兜底为摘要版）
{ "partial": false, "degraded": [...] }   // 降级但结果完整（如切了备用检索器，最终全覆盖）
{ "partial": false, "degraded": [] }      // 无降级、结果完整（健康路径）
```

前端渲染规则：`degraded` 非空 → 显示"⚠️ 本次结果存在降级"徽标（点开看明细）；`partial=true` → 另显"结果不完整"徽标。**两者独立展示，互不替代**。禁止 `partial=true` 却无 `degraded` 说明（不完整必有原因，原因要可见）。

---

## 2. 五层纵深防御总览

失败从内到外逐层被吸收，内层处理掉的失败不上升到外层；只有内层无法消化时才升级。层号越小越靠近调用点。

```
┌───────────────────────────────────────────────────────────────┐
│ L5 会话层   run 状态机：断点续跑 / 墙钟 / token 预算 / 循环刹车  │  ← 最后一公里不悬挂
├───────────────────────────────────────────────────────────────┤
│ L4 编排层   阶段整体失败 → 降级产出（骨架直写 / 摘要版报告）    │  ← 保底仍交付
├───────────────────────────────────────────────────────────────┤
│ L3 任务层   子任务空/过期 → 放宽重试 → unresolved 显式标记      │  ← 缺口不静默
├───────────────────────────────────────────────────────────────┤
│ L2 工具层   抓取失败 → 换后台 / 摘要降级 / 来源降级入池        │  ← 单源不阻断全局
├───────────────────────────────────────────────────────────────┤
│ L1 调用层   LLM/HTTP 失败 → 分类重试 → 熔断 → 模型降级链       │  ← 模型不打核弹
└───────────────────────────────────────────────────────────────┘
```

**升级规则**：每一层在处理失败时，先尝试本层兜底；本层兜底成功则记录降级并**就地消化**，失败才抛给上一层。层与层的失败是**有损转换**——越往上，信息越"粗"（从"某 URL 抓取失败"到"某子任务 unresolved"到"整篇报告 `partial`"），所以内层要尽可能挽回信息。

---

## 3. 故障矩阵（Fault Matrix）

这是整套策略的**单一决策依据**。实现时逐行对照，不允许出现表外未定义的处理路径。

### 3.1 L1 · 调用层（LLM / HTTP）

| 故障 | 检测 | 兜底动作序列（按序尝试，命中即停） | 上限 | 落点 |
|---|---|---|---|---|
| LLM 超时 | `TimeoutError` / `read timeout` | ① 指数退避重试 → ② 熔断器放行时换下一档模型 → ③ 返回 `partial` 空值 | 重试 3 次；模型链 2 档 | `llm_timeout` |
| LLM 429 限流 | `status==429` | ① 尊重 `Retry-After` 退避 → ② 全局背压暂停派发 → ③ 超限则换模型 | 按 `Retry-After`；退避上限 8s | `llm_rate_limited` |
| LLM 5xx / 网络抖动 | `status>=500` / 连接错误 | ① 退避重试 → ② 记熔断计数 | 重试 3 次 | `llm_transient` |
| LLM 鉴权失败 | `status==401` | **立即失败**，不重试，错误脱敏（`security.md` §6.1） | 0 次重试 | `llm_auth` |
| 空响应 | `not response` | 视为瞬时，重试；连续空 → 熔断 | 重试 3 次 | `llm_empty` |
| 结构化输出非法 | JSON / schema 解析失败 | ① `json_repair` 修复 → ② 换采样参数重试 → ③ 降级为默认结构 | 重试 2 次 | `llm_schema` |
| **熔断触发** | 同一 `(provider, model)` 连续 5 次失败 | 冷却 30s，冷却期内**不发真实请求**，直接走模型降级链 | 冷却 30s | `llm_circuit_open` |

> 现状对齐（2026-12）：`backend/utils/resilience.py` 已落地错误分类器 `classify`（TRANSIENT / RECOVERABLE / FATAL，401/403 立即失败）+ `CircuitBreaker`（连续 5 次失败熔断、冷却 30s、按 `(provider, model)` 分桶）+ `with_retry`（指数退避封顶 8s，仅幂等调用）。`utils/llm.py::create_chat_completion` 已接入 `with_retry` + `_DEFAULT_BREAKER`（最多 10 次尝试；流式+websocket 场景不重试）。**尚未实现**：熔断开启后自动跳「模型降级链下一档」（当前熔断期内直接判失败，交上层兜底）、预算感知的降级链跳档（§5 尾注）。

### 3.2 L2 · 工具层（检索 / 抓取）

| 故障 | 检测 | 兜底动作 | 落点 |
|---|---|---|---|
| 抓取超时 | 超时器 | 放弃该 URL，改用摘要来源入池 | `fetch_timeout` |
| 反爬 / 挑战页 | `_looks_like_block_page` | 拒收 → 换 `browser` 后台重试一次 → 仍失败放弃 | `source_blocked` |
| 未解压 PDF 二进制 | `_looks_like_unextracted_pdf` | 转 `PyMuPDFScraper` 重试（现有） | — |
| 内容过短 / 空 | `len<100` | 拒收，不进证据池，记入 `sources_rejected` | `source_too_short` |
| 单 URL 异常 | `Exception` | 结构性返回 `raw_content=None`，不打断 `gather`（现有） | `fetch_error` |
| **主检索器全挂** | 主检索器调用抛异常 / 返回空 | ① 运行时切下一档备用检索器（复用现有 `get_retrievers` 的多检索器装配）→ ② 放宽 query 重试 → ③ 备用链全失败时 `unresolved` | `retriever_fallback` |

> 现状对齐：项目 [get_retrievers](file:///d:/AgentProjects/00-2611/raw_proj/research-agent/backend/actions/retriever.py) **已支持多检索器**（`headers.retrievers` / `cfg.retrievers` 逗号分隔，返回 `list[retriever_class]`），且**名字无效**时会自动降级到默认 `TavilySearch`。但这是**静态功能配置**（并行/并列使用），并**不是"主失败才切备"的运行时降级**——请求运行期失败时不会自动切换。所以 L2 缺口是"补**运行时**主备降级"，而非"从零建多检索器"能力。

> **重试幂等约束（适用于 §3.1 / §3.2 所有重试）**：上表的"重试 N 次"**仅对幂等调用适用**（LLM 生成、检索、抓取均为幂等，重试安全）。对非幂等的写类 / 计费类动作（未来接入付费工具、状态变更），**禁止盲目重试**，须由调用方显式声明 `idempotent=True` 方可进入重试路径，否则一次失败即走降级/失败，杜绝重复扣费与重复副作用。

### 3.3 L3 · 任务层（子任务）

| 故障 | 检测 | 兜底动作 | 矩阵状态 |
|---|---|---|---|
| 子任务首轮空 | 该段 `context` 空 | `_broaden_task` 放宽 query 再检索一次（现有） | 保持 `gap` |
| 放宽后仍空 | 二轮仍空 | **标 `unresolved` + "信息不足"标注** | `unresolved` |
| 部分缺口 | `filled < total` | `collect_partial` 事件显式告知前端（现有） | 矩阵 `gap` |
| 单 Agent 抛异常 | `return_exceptions=True` | 单 Agent 失败不连累其它（现有）；失败 Agent 计入 `agent_errors[]` | — |
| 子任务超时 | 单 Agent 墙钟 | 取消该 Agent，其余继续；结果按已完成部分汇总 | `gap` |

### 3.4 L4 · 编排层（阶段整体产出）

| 故障 | 检测 | 兜底动作 | 标记 |
|---|---|---|---|
| 规划生成失败 | `generate_plan` 异常 / 空 | 固定子任务兜底（deep 6 / simple 3，现有） | `plan_fallback` |
| 大纲生成失败 | `generate_outline` 异常 | 空大纲 → 用规范骨架直写（`report_spec.py`，现有） | `outline_fallback` |
| **报告撰写失败** | `write_report` 抛异常 | 用素材直拼"摘要版报告"（只含已覆盖结论 + 来源清单） | `report_fallback` / `partial=true` |
| **审查自身崩溃** | `review_report` 异常 | 降级为"机械层单跑"，跳过语义层，标注"未完成语义核验" | `review_degraded` |
| 返工超限 | `rounds > MAX_REVIEW_ROUNDS` | 交付当前版本（现有） | `max_rounds_exceeded` |
| 补检索超限 | `gap_rounds >= MAX_GAP_ROUNDS` | 停止补检索，改走纯改写路线（现有） | `gap_rounds_exceeded` |
| 审查↔返工互踢 | 全局循环计数超限 | 强制收敛到 `done`，交付当前版本 | `loop_guard` |

### 3.5 L5 · 会话层（run 状态机）

| 故障 | 检测 | 兜底动作 |
|---|---|---|
| SSE 断连 | 前端断开 | worker 不取消，结果落盘；重订阅 `gen_watch` 恢复观察（现有） |
| 进程重启 | 服务启动扫描 | `running/pending` 的 run 交 `kick_background` 断点续跑（现有） |
| **任务墙钟超时** | `now > wall_deadline` | 落检查点 → 有报告则转 **`pending_review`（待人工处置）** 并附部分结果，无报告则 `failed(timeout)` |
| **token 预算超限** | `tokens_used > token_limit` | 强制收敛到 `synthesize` / `review`，停止进一步检索；完成后转 `pending_review` |
| 未知阶段 | `stage` 不在枚举内 | 标 `done` + `status=completed`（现有），记降级 |

> 现状对齐（2026-12）：`_run_worker` 循环顶部已实现**三重硬刹车**（`sse.py:328-378`）——墙钟 `RESEARCH_WALL_CLOCK_SECONDS=1800`、token 预算 `RESEARCH_TOKEN_LIMIT=300000`（读 `run.tokens_used`，上游未埋点则等价不限）、跨阶段总步数 `RESEARCH_MAX_STAGE_STEPS=40`（loop_guard）。触发后：有报告 → `waiting_approval + awaiting="done"` + `partial=true` + `degradations[wall_clock_timeout|token_budget_exceeded|loop_guard]`；无报告 → `failed`。即 §6.5 的"pending_review 概念态"已按 §6.5 尾注映射落地为 `waiting_approval + awaiting="done"`。

---

## 4. 熔断器（Circuit Breaker）

熔断器是 L1 / L2 的共用护栏，防止"一个坏依赖拖死全部调用"。

### 4.1 状态机

```
CLOSED ──连续 N 次失败──▶ OPEN ──冷却 T 秒──▶ HALF_OPEN
  ▲                                              │
  └──────────── 试调用成功 ──────────────────────┘
               试调用失败 ──▶ OPEN（重置冷却）
```

- `N`（失败阈值）：LLM 默认 5，工具默认 5，可配置。
- `T`（冷却时长）：默认 30s，可配置。
- HALF_OPEN：放行**单个**探测请求，成功即回 CLOSED，失败即回 OPEN。

### 4.2 作用域

- **按 `(provider, model)` 分桶**：某档模型熔断不影响其它模型（这正是模型降级链能生效的前提）。
- **按 `tool_id` 分桶**：某检索器熔断不影响其它检索器。
- 熔断状态**进程内共享**（单进程部署即可，见 `operations.md` §1，无需分布式协调）。

### 4.3 与降级链的关系

熔断开启（OPEN）期间，调用方**不再发真实请求**，直接跳到降级链下一档（换模型 / 换检索器）；只有整条链都 OPEN 才真正判失败。这样"一个模型额度耗尽"不会导致全站失败。

---

## 5. 降级链（Fallback Chain）

降级链是"能力可退化"的具体清单。降级是**有序**的，命中即停，不贪心。

| 维度 | 降级链（左 → 右逐级降级） | 终止态 |
|---|---|---|
| 模型 | `smart(model)` → `fast(model)` → 返回 `partial` 部分结果 | `partial=true` |
| 检索器 | 配置的主检索器 → 备用检索器（按可用性优先 `tavily`）→ `duckduckgo`（免 key 普适兜底）→ 空 | `unresolved` |
| 抓取 | 首选抓取器 → 备用抓取器（`browser`） → 摘要 → 拒收 | `sources_rejected` |
| 报告 | 按大纲完整撰写 → 规范骨架直写 → 素材摘要版 | `partial=true` |
| 审查 | 机械层 + 语义层 → 仅机械层 → 跳过审查（交付 + 标记未审） | `review_degraded` |

> **降级链以"实际主配置"为链头**：链头不是写死的具体检索器，而是当前 `cfg.retrievers` 解析出的首个可用检索器（默认 `TavilySearch`）；后续链档按"是否可用（有 key / 免 key）"排序，`duckduckgo` 作为免 key 的最终兜底。这样既贴合实际配置，又不会因硬编码顺序在主检索器不是 tavily 时错位。

> **降级链 vs 重试**：重试是"同一档再试一次"（应对瞬时抖动），降级是"换一档更弱但更可能成功的路径"（应对该档持续不可用）。二者串联使用：先重试耗尽 → 再降级。

> **降级链的预算感知（防止兜底加速预算耗尽）**：一次"重试 3 次 + 模型降级 2 档"最坏要 5~6 次 LLM 调用；若剩余 token 预算不足，兜底本身会**加速预算耗尽**。因此降级链必须读取 `budget.remaining`：剩余 > 50% 时允许完整链路；剩余 ≤ 20% 时**跳过模型降级档，直接返回 `partial`**，把预算留给收尾综合而非无效重试。

**实现现状（运行时切备链）**：上表的**有序降级链目前大多停留在设计层**，实际运行时行为如下——

- **模型降级链**：`with_fallback` 执行器已在 `backend/utils/resilience.py:187-225` 实现（逐档 `with_retry` + 记录 `model_fallback`），但**全仓无任何调用点**——`backend/utils/llm.py` 只接了 `with_retry` + `_DEFAULT_BREAKER`（重试+熔断），**未接 `with_fallback`**。即：单模型重试耗尽或熔断开后直接抛错，交由上层走 `partial` 收敛，**没有自动切到 fast 档再试**。`FAST_LLM`/`SMART_LLM` 三档虽都配置（且当前默认同为 `deepseek:deepseek-chat`），但不构成运行时降级链。
- **检索器降级链**：**未实现**。主检索器失败不切换备用检索器，而是走 `_broaden_task` 放宽查询重试（见 §7-P1-2）；`get_retrievers` 支持配置多检索器，但无"按可用性逐级降级"的运行时逻辑。
- **抓取降级链**：**未实现**。`browser` 备用抓取器存在（`backend/scraper/browser/nodriver_scraper.py`），但无"首选失败→切 browser→摘要→拒收"的编排。
- **报告降级链**：已实现"完整撰写失败→素材摘要版 `partial`"这一档（`report_fallback`，见 §7-P1-3）。
- **审查降级链**：已实现"语义层崩溃→机械层单跑"（`review_degraded`，见 §7-P1-4）。

> 结论：**只有"报告""审查"两维的降级真正落地为运行时行为；模型/检索器/抓取三维的有序切备链仍是 `with_fallback` 待接入的设计**（对应 §7 的 P1-1 / P1-2）。

---

## 6. 缺口语义（unresolved）

承接 `orchestration.md` §4 与 `state.md` §2.2，兜底必须显式维护缺口三态，禁止静默：

| 状态 | 触发 | 交付形态 |
|---|---|---|
| `gap`（缺口） | 子任务首轮空，尚可重试 | 不交付为结论，进入重派 / 放宽重试 |
| `unresolved`（无法解决） | 放宽重试仍空 / 检索器全熔断 / 重试超限 | 报告中显式"信息不足"章节，**绝不伪造填充** |
| `covered`（已覆盖） | 有实质素材 | 正常进结论与报告 |

- **unresolved 必须可被用户看见**：报告"信息来源"与相关章节要对 `unresolved` 格子打标，前端列表页也展示 `unresolved_ratio`（见 `observability.md` §7.1 `research_unresolved_ratio`）。
- **降级 ≠ unresolved**：降级是"用更弱手段拿到了结果"，unresolved 是"确实没拿到"。前者交付但标记 `degraded`，后者显式空缺。

### 6.5 人审闭环（兜底与审批的接缝）

兜底不是"绕过人工"，终态为降级/超限的 run 必须接入项目已有的人审机制（`approval` 事件 / `_accumulated_feedback` 打回重做），而非直接判死。

| 场景 | 终态 | 给用户的处置选项 |
|---|---|---|
| 墙钟超时 / token 预算超限（已有报告） | **`pending_review`**（非 `failed`） | ① 续跑（追加预算重跑剩余阶段）② 接受当前部分结果 ③ 放弃 |
| 报告兜底为摘要版（`report_fallback`） | `pending_review` + `partial=true` | ① 接受 ② 回退重写 ③ 补检索后再写 |
| 审查降级（`review_degraded`） | `pending_review` + 标记"未完成语义核验" | ① 接受（知晓未审） ② 触发人工审查 |
| 重试/返工全部超限（`max_rounds_exceeded`） | `pending_review`（现有 `approval` 流） | 按现有审批流处置 |

> 原则：**只有"无可交付内容"才判 `failed`**（终态、需用户重开）；凡"有部分成果"一律落 `pending_review`（可操作态），把决策权交还用户，避免"兜底把用户锁死在失败页"。

> **术语与代码映射**：本表 `pending_review` 是**概念名**（"待人工处置的可操作终态"）。当前代码状态机的合法取值不含此值（仅认 `pending/completed/waiting_approval/failed/running`），故落地时映射为 **`waiting_approval` + `awaiting="done"`**（复用既有审批语义，不破坏前端契约），并额外在 run 上落 `partial=true` 与 `degradations[]`。待未来状态机正式引入 `pending_review` 再切换。`failed(timeout)` 则映射为 `status="failed"` + `degradations[]` 记 `wall_clock_timeout` 等。

### 6.6 降级结果的记忆写入约束

项目有跨会话调研记忆（`recall_memory` / `incremental_view`），会把已验收 run 的成果沉淀为后续续研的复用来源。**降级产出的 run 不得污染长期记忆**：

- `partial=true` 或 `degraded` 非空的 run，**默认不写入长期记忆**（不进 `reuse_sources` / `claims`）。
- 仅当用户在 `pending_review` 中**显式"接受"降级结果**后，方可按正常流程验收并写入记忆；写入时**同时持久化 `degraded` 标记**，使后续续研能识别该来源的降级背景。
- 目的：防止一次降级产生的弱证据被当作"已验证事实"，污染后续所有续研结论（坏数据会随记忆链放大）。

---

## 7. 落地改造清单（代码映射）

> 状态更新（2026-12）：P0 三项与多数 P1/P2 已落地，下表「状态」列以代码为准；未落地项保留为待办。

| 优先级 | 改造 | 目标文件 | 状态 |
|---|---|---|---|
| **P0-1** | 错误分类器 + `CircuitBreaker` + `with_retry` / `with_fallback` | `backend/utils/resilience.py` | ✅ 已落地 |
| **P0-2** | `_run_worker` 循环顶部加墙钟 + token 预算 + 步数刹车 | `backend/api/sse.py` | ✅ 已落地（常量见 `sse.py:79-85`，判定见 328-378） |
| **P0-3** | `error_event` 脱敏：不透传原始异常串 | `backend/stages/event_emitter.py` | ✅ 已落地（`sanitize_error`，含密钥/连接串/堆栈剥离；`run.error` 落库前同样脱敏） |
| **P1-1** | `create_chat_completion` 接入重试 + 熔断 + 模型降级链 | `backend/utils/llm.py` | ⚠️ 部分：重试 + 熔断已接（`with_retry` + `_DEFAULT_BREAKER`）；**熔断后自动切下一档模型未实现** |
| **P1-2** | 检索器**运行时**主备降级 | `backend/actions/retriever.py` | ❌ 未实现（主检索器失败仍走 `_broaden_task` 放宽重试，无备检索器切换；全失败标 unresolved 逻辑在 `runner.py` 已有） |
| **P1-3** | 报告撰写异常 → 素材摘要版 `partial` 报告 | `backend/stages/runner.py` | ✅ 已落地（`report_fallback` 降级记录 + 素材摘要兜底 `runner.py:768/822`） |
| **P1-4** | 审查崩溃 → 机械层单跑降级 | `backend/stages/reviewer.py` | ✅ 已落地（except → `status="degraded"` 尽力机械层单跑；`sse.py:792` 记 `review_degraded`） |
| **P2-1** | `done_event` 携带终态标记 | `backend/stages/event_emitter.py` | ✅ 已落地（`done_event(degraded, partial, hint)`，健康路径保持最小载荷） |
| **P2-2** | `record_degradation` + 前端降级徽标 | `backend/storage/runs.py` + 前端 | ⚠️ 部分：`degradations[]` 经 `store.update` 落库（`extra` 列兜底）、SSE `done` 带标记；**`progress kind="degradation"` 事件未实现，前端降级徽标未渲染**（`degradations` 未透出到 GET 详情的消费 UI） |
| **P2-3** | 降级终态接入人审 | `backend/api/sse.py` | ✅ 已落地（映射为 `waiting_approval + awaiting="done"`，见 §3.5 注；confirm=接受续跑。注意 `action retry` 在 `awaiting=done` 时会落到 outline 分支，属边界缺陷） |
| **P2-4** | 降级 run 记忆写入闸门 | `backend/api/sse.py` + `stages/memory.py` | ✅ 已落地（`sse.py:846-853`：`ok` 且非 `max_rounds_exceeded/degraded` 且 `degradations` 为空才 `persist_run_memory`，否则撤回同主题记忆） |
| **P2-5** | 跨阶段全局循环计数刹车 | `backend/api/sse.py` | ✅ 已落地（`RUN_MAX_STAGE_STEPS=40` → `loop_guard`） |
| **P3** | 文档交叉引用同步 | docs | ✅ 本次修订完成 |

---

## 8. 降级可视化（可观测性对接）

兜底若不可见，等于给用户"假装的完整"。降级必须进入可观测体系（对接 `observability.md`）：

- **数据落点**：`run.degradations[]`，每条含 `{ code, stage, detail, at }`。（已实现，经 `store.update` 落库）
- **实时推送**：设计意图为 `progress` 事件加 `kind="degradation"` 实时提示——**未实现**；当前降级信息只在终态 `done` 事件与 run 记录中体现。
- **终态标记**：`done_event(degraded, partial, hint)` 已扩展签名（健康路径保持最小载荷 `{"type":"done"}` 不破坏前端契约）；`awaiting="done"` 收敛态同样经 done 事件（带 hint）送达。**前端现状**：`realApi.ts` 类型已含 `partial?`，但报告页未渲染"降级/不完整"徽标（见 §7-P2-2）。
- **指标**（设计目标，Prometheus 式采集未实现；同口径数据以 run 台账 `metrics` 落 SQLite）：
  - `fallback_trigger_total{code}`（counter）：各类降级触发次数，供告警。
  - `circuit_open_total{target}`（counter）：熔断开启次数。
  - `degraded_run_ratio`（gauge）：降级运行占比，超过阈值（建议 10%）告警（见 `operations.md` §4）。
- **审计**：降级记录随 run 持久化（追加式合并）；独立审计事件流未实现（见 `security.md` §6.2 现状）。

---

## 9. 与各模块的关系

| 模块 | 本文对其兜底关注点 |
|---|---|
| `reliability.md` | 本文是其执行层子规范：错误分类 / 重试上限 / 熔断参数沿用其原则 |
| `orchestration.md` | 缺口重派上限、`unresolved` 显式标记、三重停止（反思 / token / 墙钟） |
| `state.md` | 检查点断点续跑、矩阵缺口三态、run 级幂等 |
| `tool.md` | 工具超时 / 错误码 → 本文 L2 兜底动作；检索器降级链 |
| `context.md` | 预算压缩是降级手段之一，压缩须保留来源指针 |
| `security.md` | 错误脱敏（§6.1）、熔断与降级记审计（§3） |
| `observability.md` | 降级指标与可视化归口（`fallback_trigger_total` 等） |
| `operations.md` | 熔断阈值 / 重试上限 / 墙钟 / token 预算均为可配置项 |

---

## 10. 故障注入验证矩阵（验收口径）

兜底策略必须有**可执行的验收证据**，否则无法证明"降级真的生效且可见"。§7 各改造项须至少对应一条故障注入用例，验证"触发 → 兜底 → 落点 → 可视化"全链路：

| 用例 | 注入方式 | 期望兜底路径 | 期望可观测结果 |
|---|---|---|---|
| L1 超时 | mock LLM 抛 `TimeoutError` | 退避重试 →（耗尽）模型降级 → `partial` | `degradations` 含 `llm_timeout`；`fallback_trigger_total{code="llm_timeout"}` +1 |
| L1 429 | mock 返回 `status==429` + `Retry-After` | 按 `Retry-After` 退避 / 背压 / 换模型 | `llm_rate_limited` 落点；不无限重试 |
| L1 鉴权 | mock 返回 `status==401` | **立即失败，0 重试**，错误脱敏 | 无重试日志；`error_event` 不含原始异常串 |
| L1 熔断 | 连续 mock 同 `(provider, model)` 5 次失败 | 第 6 次走模型降级链，不发真实请求 | `llm_circuit_open` + `circuit_open_total{target}` +1 |
| L2 主检索器全挂 | mock 主检索器异常 / 返回空 | 运行时切备用检索器 →（全失败）`unresolved` | `retriever_fallback`；最终 `unresolved` 可见 |
| L2 抓取反爬 | mock `_looks_like_block_page` 命中 | 换 `browser` 重试一次 → 放弃入 `sources_rejected` | `source_blocked` 落点 |
| L3 放宽仍空 | mock 两轮检索均空 | 标 `unresolved` + "信息不足"标注 | 报告空缺章节显式标注，绝不伪造 |
| L4 报告撰写失败 | mock `write_report` 抛异常 | 素材摘要版 `partial` 报告 | `report_fallback` + `partial=true` + 降级徽标 |
| L4 审查崩溃 | mock `review_report` 抛异常 | 机械层单跑降级 | `review_degraded` + "未完成语义核验"标注 |
| L5 墙钟超时 | 注入小 `wall_deadline` | 落检查点 → 有报告转 `pending_review`，无报告 `failed(timeout)` | 终态正确，`pending_review` 带可操作选项 |
| L5 token 预算超限 | 注入小 `token_limit` | 强制收敛到 `synthesize`/`review` → `pending_review` | 停止派发新检索；`partial`/`degraded` 可见 |
| L5 循环刹车 | 构造审查↔返工互踢 | 全局计数超限 → 强制 `done` | `loop_guard` 降级记录 |
| 记忆闸门 | 构造 `degraded` 非空 run 并试图写记忆 | 默认拒绝写入；显式接受后才写入并持久化 `degraded` | 长期记忆无污染；接受路径带降级标记 |

> 验收要求：每条用例的"期望可观测结果"须能在测试中**断言到具体字段/指标**（`degradations[]` 条目、counter 增量、终态取值），而非仅"不报错"。故障注入用 mock / monkeypatch 实现，不依赖真实外部服务。

---

## 修改说明

- §1：`partial` 与 `degraded` 解耦为**正交两维**，修正原"`partial=false` 时 `degraded` 必须为空"的自相矛盾。
- §3.2：修正检索器现状——`get_retrievers` **已支持多检索器**，缺口是"补**运行时**主备降级"而非"从零建能力"；并补"重试仅对幂等调用"约束。
- §3.5：墙钟 / token 超限的终态改为 `pending_review`（可操作）而非直接 `failed`。
- §5：检索器降级链**以实际主配置为链头**（默认 `TavilySearch`），`duckduckgo` 为免 key 兜底；新增降级链的**预算感知**约束。
- §6.5 / §6.6：新增**人审闭环**（兜底终态接入 `pending_review` + 处置选项）与**降级结果的记忆写入闸门**（防污染长期记忆）。
- §7：检索器措辞修正；新增 `done_event` 签名扩展、人审接入、记忆闸门三项。
- §8：明确 `done_event` 需由无参扩展为携带终态标记。
- §9 / 引用：对外部文档具体章节号仅作**指引**，不作为唯一事实来源，如有出入以实现与本文兜底矩阵为准。
- §10：新增**故障注入验证矩阵**，为各改造项提供可断言的验收用例。