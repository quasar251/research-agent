# 记忆 Memory

> Memory 是状态的**跨会话投影**：跨任务沉淀的知识，与本次任务状态严格解耦。

---

## 1. 职责

记忆是状态的**跨会话投影**，与状态严格解耦。ToC 个人场景两层即可：

| 层 | 内容 | 存取方式 |
| --- | --- | --- |
| 核心记忆 | 常驻上下文、可编辑的记忆块 | 常驻注入 |
| 长期记忆 | 个人跨任务沉淀的结论 / 口径 / 来源 / 关注维度，用命名空间细分 | 检索式（向量 / 结构化库） |

> 裁剪说明：不设企业知识库 / 领域知识库，不设 enterprise 级跨用户共享——ToC 单用户没有"企业上传分类框架 / 统一口径"的协作需求，个人知识即长期记忆的全部内容。

---

## 2. 记忆的组织方式

- **scope 显式设计**：每条记忆带 scope，取值 run（本次任务）/ user（个人跨任务）。ToC 单用户两档够用。
- **核心记忆块**：常驻内容 + scope + 是否可编辑 + 更新时间。
- **长期记忆条目**：检索式存储，含命名空间（结论 / 口径 / 来源 / 关注维度 / 用户偏好）、内容、来源引用、冲突标记。
- **用户偏好**：scope=user 的长期记忆，由对话中写时提取，含偏好维度、置信度 / 出现频次、来源引用（哪次对话提取）、是否可编辑。

---

## 3. 与其他模块的耦合

- **从状态蒸馏**：任务收尾时，由**蒸馏节点**（pipeline 的收尾步骤，非独立常驻进程）把验证有效的结论 / 框架 / 来源 / 口径沉淀为长期记忆。

> 裁剪说明：原设计的 "sleep-time Agent 空闲期巩固" 是持续对话型 Agent 的机制，调研是任务驱动型、无空闲期，已改为任务收尾的普通节点。

- **写时处理优先于检索**（2025–2026 共识）：写入时用 LLM 做结构化提取、冲突检测与整合，而非存原始数据检索时再处理。
- **冲突标记而非静默覆盖**：抓到的来源与已有记忆矛盾时，标记冲突，不覆盖。

---

## 4. 跨会话复用（⑥ 持续监测的记忆侧）

第二档功能 ⑥，记忆侧负责长期记忆的跨会话复用（实现见 §6）：

- 已沉淀的调研记忆（来源 / 章节 / 结论）在新任务 **plan 阶段**被 `recall_memory` 检索复用（内部阶段 plan ≈ 展示层 align）。
- 调度侧据此做增量续研（跳过已完结维度、复用时效内来源，见 `orchestration.md` §6）。

---

## 5. 关键设计点

- 个人长期记忆（user）与本次任务记忆（run）不混用。
- 写入长期记忆的是**结构化结论 / 事实**（实体 / 指标 / 时间 / 来源可信度），不是抓取全文。

---

## 6. 生产级关注点（实现落点）

跨会话调研记忆的实现主体是 `backend/stages/memory.py` + SQLite `research_memory` 表（`fp` 主键，payload 存 JSON），与 `backend/memory/`（embedding provider 封装，`Memory` 类）是两回事——后者只在记忆语义匹配兜底时被 `stages/memory.py` 惰性调用（`Memory(...).get_embeddings()`）。

### 6.1 检索实现（两级召回，先快后慢）

`recall_memory(query, store)`（`memory.py:402`）：

1. **精确指纹**：`topic_fingerprint(query)`（归一化主题 → md5）直查 `research_memory`，命中即用（score=1.0）。
2. **词法召回**：精确未命中时按子串 / 去通用字 2-gram overlap 匹配邻近主题（~1ms，`_fuzzy_match_memory`），命中路径不付语义延迟。
3. **语义兜底**：词法仍未命中才调 embedding 余弦匹配（~0.4s，`_semantic_match_memory`，走 `backend/memory/embeddings.py`）。

匹配只在轻量 topic 列表上选 fp，命中才加载单条 payload（不全量解析）。命中结果运行时注入 `_match`（reason/score），仅供可观测，不写库。

### 6.2 沉淀与闸门（写时处理）

- **蒸馏节点** = 任务收尾的 `persist_run_memory`（`memory.py:482`），非独立常驻进程；`build_memory_payload` 只留带分级（1/2 级，兼容旧 P1-P3）的可复用来源 + 定稿章节 + `verdict==supported` 的结论，不存抓取全文。
- **沉淀闸门** `should_persist`（`memory.py:259`）：仅 `status==completed` 且 `review.ok` 且非 `max_rounds_exceeded` 且确有可复用来源才写。
- **降级闸门**（`fallback.md` §6.6 已落地）：`degradations` 非空 / `review.status` 为 `degraded`|`max_rounds_exceeded` 的 run **默认不写记忆**；未通过验收时还会 `delete_memory(topic_fingerprint)` 撤回同主题旧记忆，避免坏数据污染后续续研（`sse.py:829-876`）。

### 6.3 增量复用（⑥ 记忆侧）

`incremental_view`（`memory.py:444`）把记忆拆成三类资产供 plan/research 阶段决策：
- `reuse_sources`：1/2 级 + 有发布时间 + 365 天内 → 直接并入证据池，不重复检索（`run_stage_memory_reuse`）；
- `stale_sources`：陈旧 / 无时间 → 需重检索确认时效；
- `sections`：已定稿章节标题 → 结构沿用、跳过已完结维度（非照搬旧正文）。
freshness 判定见 `is_fresh`（`memory.py:154`，365 天窗口）。

### 6.4 淘汰 / 冲突

- 同主题新验收覆盖旧 payload（fp 相同即 `INSERT OR REPLACE`）；主题变更走 `delete_memory` 撤回。
- 「命名空间 + scope 索引」「冲突标记而非覆盖」「低频归档淘汰」等设计项**未实现**——当前无 namespace 维度、无 scope 列、无 TTL 归档，索引仅 `fp` 主键。属于后续演进。
