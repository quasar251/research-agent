# 上下文 Context

> Context 是「状态 → 视图」的按角色编译，回答"这个 Agent 此刻能看到什么"。

---

## 1. 职责

上下文不是"拼 prompt"，而是**编译一个受控的信息视图**。以 CEMAF 五个质量标准为标尺：

> **相关性、充分性、隔离性、经济性、可溯源**

按 Agent 角色编译不同视图（关键：避免交叉污染判断）：

| 角色 | 上下文内容 | 明确排除 |
| --- | --- | --- |
| Lead | 研究矩阵 + 已完成子任务摘要 + 待补缺口 | 原始抓取全文 |
| 搜集 | 子问题 + 查询历史 + 已覆盖来源列表 | 其他子问题的结论 |
| 核查 | 待核查结论 + 引用来源 + 证据分级规则 | 生成结论的推理过程 |
| 合成 | 所有子任务结论 + 去重规则 | 各子 Agent 的原始检索全文 |

---

## 2. 上下文的组织方式

- **上下文单元**：一条可溯源的原子内容，带类型标记（意图 / 矩阵 / 子任务 / 证据 / 结论 / Skill / 规则）与来源引用。
- **上下文快照**：每次编译落一份快照，记录"该角色看到了哪些来源 / 结论的 id 列表 + 编译参数（角色、预算）"，用于溯源"当时 Agent 看到了什么"。

> 裁剪说明：原设计的"不可变补丁链 + 完整增删回放"是通用 Agent 的重治理机制。调研只需要 **provenance**（结论→来源），用"快照 = 引用列表"即可满足，已移除补丁链。

---

## 3. 与其他模块的耦合

- **读状态**：编译器从状态投影，不持有状态（状态是事实，上下文是视图）。
- **注入 Skill**：Skill 是上下文的一种受控注入形式（见 `skill-design.md`）。
- **产出快照**：每次编译落一份快照，进入审计语义。
- **受安全约束**：检索到的内容一律标记为**不可信数据**，不进入 system instruction 层级。

---

## 4. 关键设计点

- **上下文预算与自动摘要**：搜集 Agent 的对话历史 / 来源列表超预算时触发压缩；**压缩摘要必须保留来源指针**，不能丢可溯源性。
- **每个上下文快照可溯源**：任何一个判断都能追溯到"当时 Agent 看到了什么"。

---

## 5. 生产级关注点

### 5.1 预算压缩阈值（实际实现）

实现落点 `backend/context/`（`select.py` + `compression.py`），入口是 `skills/context_manager.py`（import `compression` / `lexical` / `select`）。

- 上下文筛选器由 `CONTEXT_FILTER` 选择（`variables/default.py` 默认 `auto`）：`auto`（有 `TYPESAFE_API_KEY` 走 jev，否则 keyword）/ `jev` / `keyword`（BM25，本地无模型无 embedding）/ `embeddings`（需 embedding provider）/ `none`（全文不过滤）。任何一档失败都降级到 `keyword`，保证 run 不致无上下文。
- 压缩触发是**字符阈值**而非"上下文窗口 80%"：`ContextCompressor` 在 `COMPRESSION_THRESHOLD`（默认 8000 字符）或文档数超 `max_results` 时才做 embedding 相似度过滤（`SIMILARITY_THRESHOLD` 默认 0.42/回退 0.35）；小上下文直接原样返回，不触发压缩、不建 embedding。
- 关键词模式保留比例阈值 `KEYWORD_RELATIVE_THRESHOLD`（默认 0.5）+ 上限 `KEYWORD_MAX_RESULTS`（默认 25），由 `evals/context_filter` 基准选定。
- 压缩不丢来源指针：压缩段仍以来源 URL / 标题标注（`compression.py` 维护 source url 关联）。

### 5.2 token 计量（现状）

- 未实现"每次编译落 token 数 + 预算余量到上下文快照"——当前无独立上下文快照表；研究 context 全文存 `contexts` 表，token 估算在报告阶段末尾按 tiktoken 一次性算进 `metrics.input_tokens`（见 `state.md`）。
- 超预算处理由任务级 token 刹车兜底（`RESEARCH_TOKEN_LIMIT`，见 `fallback.md` §3.5），而非逐次编译截断。

### 5.3 与设计的差异（勘误）

- 概念层的"按 Agent 角色编译不同视图 + 上下文快照"未逐角色实现：当前是单一研究 context（子任务分段拼接），report/review/followup 各阶段按需 `load_context(run_id)` 读取同一份，未做角色隔离视图。
- 概念层的"上下文预算 80% 窗口"改为字符阈值触发（见 5.1）。
