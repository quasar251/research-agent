---
name: sub-question-planning
description: 把研究 brief 拆解为 MECE 且可独立调研的子问题列表，决定检索覆盖度。Use when 规划调研拆解、生成或评审子任务列表、检查拆解是否有盲区. Do not use for 执行单个子任务的检索（查询生成为 Tool/prompt 即可）或审批流程本身（HITL 节点）.
---

# 子问题规划与拆解（Sub-question Planning）

拆解质量决定检索的覆盖度和并行效率：拆解一旦出现盲区，
后面检索再努力也补不回来。框架跨行业可复用，不靠临场发挥。

## 输入 / 输出契约

**输入**：研究 brief（目标、受众、地域、时效、输出形式、不做什么）。

**输出**：结构化 `SubQuestion` 列表，每条包含：

- `goal`：子问题目标（一句话）
- `evidence_requirements`：需要什么证据（数据 / 案例 / 文件）
- `priority`：P0-P2
- `budget_hint`：检索预算建议（轮次 / 来源数）
- `dependencies`：依赖的其他子问题
- `acceptance`：什么算完成（验收标准）

## 判断原则

- **MECE**：子问题不重叠、关键维度不遗漏；
- 每个子问题可独立调研（能单独交给一个检索会话）；
- 粒度适中：不过粗导致检索发散，不过细导致碎片化；
- 覆盖「市场—竞争—客户—趋势—风险」五维基础框架（按主题裁剪）；
- 每个子问题都要能对应到具体的检索策略和验收标准。

## 停止条件

- 全部子问题通过 MECE 自检（两两不重叠、五维逐项核对）；
- 每条子问题都有明确的 acceptance，能判断"完成"；
- brief 中的"不做什么"显式排除了哪些维度，写进拆解说明。

## 本项目接入点

- 大纲/子任务生成：`researcher/prompts.py` 的 generate_subtopics_prompt（L578）与 `backend/app/adapter/planner.py`；
- 拆解结果经 HITL 审批（确认 / 打回）后才进入检索，验收标准可展示给用户辅助决策；
- 历史调研任务的反哺：成熟的拆解模板可沉淀为 planner 的 few-shot 示例。
