# 可靠性设计 Reliability

> 生产级横切关注点：LLM 与工具调用的容错、幂等、断点恢复。本文是各模块的公共可靠性规范，`orchestration.md` / `context.md` 引用本文。

---

## 1. 错误分类

所有外部调用先归类，决定重试策略：

| 错误类别 | 判定 | 处理 |
|---|---|---|
| 可重试（瞬时） | 超时、429 限流、5xx、网络抖动 | 指数退避重试 |
| 可重试（可恢复） | JSON 解析失败、schema 校验失败 | 重试（换采样参数），重试仍失败则降级 |
| 不可重试 | 401 鉴权失败、参数非法、注入命中 | 立即失败，记审计 |
| 静默缺口 | 缺口未被处理也未标 unresolved | 禁止出现，见 `orchestration.md` |

---

## 2. LLM 调用可靠性

> 以下为设计规范；实际落地见本节末「实现现状」。当前系统经 langchain provider 调用 LLM（默认 `deepseek:deepseek-chat`），**不使用 anthropic tool use 强制 schema**。

- **超时**：单次调用可配置超时。
- **重试**：可重试错误按指数退避重试。
- **结构化输出**：非法输出视为「可重试（可恢复）」，重试后仍失败则**降级**。
- **降级**：降级链为「当前模型重试 → 换更小/更快模型 → 返回带 `partial=true` 的部分结果并显式标注未完成」。
- **熔断**：同一模型连续失败进入熔断，冷却后再放行，期间直接走降级。

**实现现状**：

| 设计项 | 落地 | 证据 |
|---|---|---|
| 超时 | **无逐调用硬超时配置**（`with_retry` 的 `timeout` 参数默认 `None`，LLM 调用路径未传入） | `backend/utils/resilience.py:147`、`backend/utils/llm.py:135` |
| 重试 | `with_retry`，LLM 路径 `max_attempts=10`（即 `max_retries=9`）；退避 `retry_delay` 为 1s→2s→4s…，**封顶 8s** | `backend/utils/llm.py:125,139`、`backend/utils/resilience.py:80-82` |
| 结构化输出 | `planner._parse_json` 容错解析（提取首个 `{` 到末个 `}`），失败时用 `json_repair` 修复；**非强制 schema** | `backend/stages/planner.py:59,74-76` |
| 降级链 | `with_fallback` 已实现逐档 `with_retry` + `model_fallback` 记录，但当前仅用于特定降级场景，主链路尚未全面接入 | `backend/utils/resilience.py:187-225` |
| 熔断 | `CircuitBreaker` 连续失败阈值 **5**、冷却 **30s**，key 为 `(provider, model)` | `backend/utils/resilience.py:94`、`backend/utils/llm.py:124,137` |
| 错误分类 | `classify()` 四分法（FATAL 立即抛、TRANSIENT/RECOVERABLE 退避重试、其余默认 TRANSIENT），对齐 `fallback.md` | `backend/utils/resilience.py:52-77` |

---

## 3. 工具调用可靠性

- **超时**：单次工具调用可配置超时。
- **重试**：仅幂等的工具（抓取、搜索）可重试；写操作不自动重试。
- **错误码**：工具返回结构化错误码，调用方据此分类（见 §1）。

**实现现状**：工具层无统一的可配置超时——各检索器/抓取器**各自硬编码** HTTP 超时（如 `backend/scraper/beautiful_soup/beautiful_soup.py:70` `timeout=10`、`backend/retrievers/bing/bing.py:67` 与 `backend/retrievers/brave/brave.py:62` `timeout=20`、`backend/retrievers/bocha/bocha.py:44` `timeout=10`、`backend/document/online_document.py:51` `timeout=6`）。重试/熔断统一由 `backend/utils/resilience.py` 的 `classify()` + `with_retry` 承担（见 §2），但工具侧尚未普遍经该封装调用；无独立的「结构化错误码」协议，异常直接以 Python 异常冒泡后由 `classify()` 按关键字/状态码归类。

---

## 4. 幂等性

- **run 级幂等**：以 `run_id` 为幂等键。同一个 `run_id` 重复执行，不重复创建台账、不重复计费。
- **子任务级幂等**：子任务 id 全局唯一，重派时合并，不产生重复条目。

**实现现状**：`run_id` 作为 RunStore 主键（SQLite 单文件），重复写同键以最后一次为准；`with_retry` 仅 `idempotent=True` 才自动重试（`backend/utils/resilience.py:145,177`）。无独立的幂等键机制（如 UUIDv5 去重）。

---

## 5. 断点恢复

- **恢复粒度**：每完成一个阶段落一次持久化状态（见 `state.md` 检查点）。
- **恢复语义**：崩溃后从最近状态续跑，**不重放已完成阶段**。
- **恢复入口**：`run_id` → 读取 `run.stage` → 从该阶段继续。

**实现现状**：

- 恢复以**阶段边界**为粒度（非 super-step）：后台 worker 按 `run.stage` 执行对应阶段，进程重启后也能从 SQLite 持久化状态续跑（`backend/api/sse.py:185,277,296`）。
- 续跑入口：`GET /research/{run_id}/events?resume=true` 执行 `run.stage` 指向的阶段（`backend/api/sse.py:12,179-180,222-223`）；审批端点只改状态，靠客户端 resume 订阅推进（`backend/api/routes.py:17,204`）。
- 启动时自动接续中断的 run（`backend/api/app.py:71` `_resume_interrupted_runs`）。
- **三重停止（硬刹车）已实现**（`backend/api/sse.py:324-354`）：① 墙钟 `RESEARCH_WALL_CLOCK_SECONDS` 默认 **1800s**（`sse.py:81`）；② token 预算 `RESEARCH_TOKEN_LIMIT` 默认 **300000**（`sse.py:83`，读 `run.tokens_used`，未埋点则等价不限）；③ 跨阶段总步数 `RESEARCH_MAX_STAGE_STEPS` 默认 **40**（`sse.py:85`，替代原「反思 loop 上限」，防审查↔返工↔补检索互踢死循环）。任一触发即收敛交付并写 `degradations`（`wall_clock_timeout` / `token_budget_exceeded` / `loop_guard`），不悬挂。
- 无独立 super-step checkpoint 表；断点状态即 RunStore 的 `run` 行（stage / stage_data / stage_seconds / progress / collect_done）。

---

## 6. 与各模块的关系

| 模块 | 引用本文的可靠性关注点 |
|---|---|
| `orchestration.md` | 缺口重派的重试上限、幂等、静默缺口禁止 |
| `context.md` | 预算压缩的触发阈值、降级时保留来源指针 |
| `tool.md` | 工具超时、错误码、幂等 |
| `state.md` | 检查点持久化、run 级幂等 |
