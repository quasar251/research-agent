---
name: claim-verification
description: 以独立立场对报告主张做对抗性核验，输出支持/存疑/反驳/证据不足四态结论。Use when 核验草稿中的关键主张、检查结论是否有足够独立来源支撑、标注证据冲突. Do not use for 来源准入分级（source-triage-grading）或引用逐字校验（citation-grounding-check）.
---

# 主张核验（Claim Verification）

> **实现归属**：本 skill 是核验**判定规范**（四态裁决 + 独立立场原则）。其**语义层**实现位于
> `report-review` 的独立 LLM pass（`backend/stages/reviewer.py`）；**机械层**实现位于
> `quality_guards.verify_numeric_claims`。本 skill 负责定义"怎么判"，不重复实现两层的代码。

整条链上最需要独立立场的环节：生成环节天然倾向维护自己的结论，
核验必须是一个"唱反调"的独立节点——与写作分离，独立执行。

## 输入 / 输出契约

**输入**：待核验主张列表（子问题目标或草稿中的承重主张 load-bearing claims）+ 证据池。

**输出**（每条主张一条）：

- `verdict`：support（支持）/ doubt（存疑）/ refute（反驳）/ insufficient（证据不足）
- `evidence_ids`：支撑证据 ID 列表
- `confidence`：高 / 中 / 低
- `conflict`：冲突来源标注（有分歧时必填）

## 判断原则

- **按独立来源计数，不按转载数量计数**：五个来源重复同一个未打开的一手来源，仍然只是一个来源；
- 区分直接支持与间接推断：间接推断链每多一跳，置信度降一档；
- 冲突时不允许"取平均"，必须显式标注分歧及双方来源；
- 数值型主张要复核口径（统计范围、年份、汇率、单位）是否可比。

## 停止条件

- ≥2 个独立来源一致支持才算"通过"；
- 单一来源支撑的主张必须标注"待加强"；
- 无来源的主张不得进入正文，或必须显式标为推测；
- "证据不足"的清单本身就是证据缺口披露，随核验结果一并输出。

## 本项目接入点（机械层已实现）

- 机械核验层：`backend/stages/quality_guards.py` 的 verify_numeric_claims——提取主张中的数值（含单位，逗号归一化），在证据池（context + 来源标题）中查同形数字，四态：supported / partial / insufficient / qualitative；
- 管线位置：report_mapper.markdown_to_real_report 对 takeaways + 摘要执行，结果并入 structure.quality；
- 前端展示：报告头部体检条（数值主张 ✓N/N 或 ⚠N）；
- 机械层是下界：partial / insufficient 表示证据池无同形数字（可能是口径换算）；**独立的对抗性核验 pass（与写作分离的 LLM 校验）已由 report-review 实现**——`backend/stages/reviewer.py` 语义层以独立立场对承重主张输出 support/doubt/refute/insufficient，refute 与无支撑承重主张触发返工；
- 反驳/存疑的主张应触发对应子任务的 retry，而非静默保留。