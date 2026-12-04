---
name: report-structure-schema-check
description: 按指定的报告骨架规范校验章节结构：判断必需要素（执行摘要/核心结论/参考文献）是否齐备、规范章节命中与覆盖度、缺失推荐章节，并输出 matched/missing/coverage。Use when 需校验报告章节结构是否符合规范骨架、或不同报告类型要换一套章节规范时. Do not use for 报告质量审查（引用/数值/语义，report-review）或 markdown 结构化解析（report-markdown-normalizer）.
---

# 报告章节骨架合规校验（Report Structure Schema Check）

给定「实际章节标题」+「报告骨架规范」，判定**必需要素是否齐备、规范章节命中与覆盖**。
本 skill 是**章节结构合规判定的唯一权威**：其它 skill / 模块（`report-review`、`report-markdown-normalizer`）
只**消费**本 skill 的判定结果，不重复实现结构规则。本 skill 只做结构性合规判定，不做引用核验、
数值核验、语义溯源（那些属 `report-review`），也不做 markdown 解析（属 `report-markdown-normalizer`）。

设计上把「骨架定义」与「审查执行」分离：骨架集中在单一真源 `backend/report_spec.py`（当前是常量定义，
**修改骨架即改该文件**，无需改校验逻辑），本 skill 按骨架判合规。本质是**判定型单点流程**，与行业无关，可复用。

## 输入 / 输出契约

**输入**：
- `headings`：报告实际出现的标题文本（h1～h4）；
- `has_summary` / `has_takeaways` / `has_references`：必需要素是否已单独渲染（前端独立展示区可能不在 headings 中，需显式传入）；
- `depth`：`simple` / `deep`，决定用哪套骨架（简报收敛版 / 深报全量）；
- `extra`：正文之外已渲染的区块标题（如「执行摘要」卡片），视为已满足。

**输出**：

| 字段 | 说明 |
|---|---|
| `ok` | 必需要素（摘要/核心结论/参考文献）**全部齐备**才为 true（骨架章缺失**不**判失败） |
| `invariants` | 三个必需要素的齐备情况 `[(key, label)]` |
| `missing` | 缺失的**推荐**章节标题清单（按 depth 的 required/required_deep 规则） |
| `suggested` | 建议补齐的章节标题（missing 的展示版） |
| `coverage` | 规范章节命中率 `matched/specs`（0～1） |
| `matched` | `{章节 key: 实际命中标题}` |
| `depth` | 回显所用骨架档位 |

## 校验步骤（固定流程）

1. **取骨架**：按 `depth` 取 `simple`（收敛版）或 `deep`（全量）章节规范（`chapters_for_depth`）；
2. **标题归属**：每个实际标题归到「关键词最长」的规范章节，避免「结论」被「核心结论」抢先匹配；一个规范章只认一个标题；
3. **extra 合并**：正文外已渲染区块（如执行摘要卡片）并入待匹配标题，视为已满足；
4. **必需要素判定**：`summary / takeaways / references` 三元组是主题无关的硬性要素，缺失即 `ok=false`；
5. **推荐章节判定**：市场规模、竞争格局等行业骨架章**只统计覆盖度、进建议清单**，不判失败（任意主题都可能有别的章节名）；
6. **输出**：组装 `ok / invariants / missing / suggested / coverage / matched / depth`。

## 判断原则

- **必需要素 vs 推荐章节严格区分**：只有「执行摘要 / 核心结论 / 参考文献」是失败项；其余章节只影响覆盖度与建议；
- **按最长关键词归属**：短关键词（如「结论」）不得抢占长关键词（如「核心结论」）的标题；
- **骨架可修改**：简单 / 深度用不同骨架；新增报告类型只需改 `report_spec.py` 的骨架定义，不改校验逻辑；
- **规范缺失不阻断**：规范模块不可用时返回放行结果（`ok=true`），报告生成流程不因此崩；
- **只判结构**：本 skill 不判定引用真实性、数值支撑、语义证伪——这些交由 report-review 的对应维度。

## 停止条件

- 无标题且无 extra：`missing` 列出全部 required 章节，`coverage=0`，`ok` 仅看三元组；
- 规范模块缺失：返回 `ok=true` 的放行结果，不阻断；
- 同一标题命中多个候选：按最长关键词唯一归属，冲突以最长为准，不抛错。

## 本项目接入点（已实现）

- 骨架定义（单一真源）：`backend/report_spec.py`
  - `ChapterSpec` / `CHAPTERS`：每章 `scope`（common/deep）、`required` / `required_deep`、`keywords`、`charts`；
  - `chapters_for_depth(depth)`：按档位取章节集；
  - `INVARIANTS = (summary, takeaways, references)`：三必需要素；
  - `match_chapters(headings, depth, extra)` / `check_report(headings, has_summary, has_takeaways, has_references, depth)`：本 skill 的判定实现。
- 调用方：`backend/stages/report_mapper.py` 的 `_check_structure(html, depth, has_summary, has_takeaways, has_references)`，结果并入 `report.structure`，随报告返回前端「格式体检」条；
- 与 report-review 的关系：report-review 的 `structure` 维度据此结果判 fatal（仅必需要素缺失为 fatal，推荐章节缺失为 fixable）；
- 生成端同源：`backend/report_spec.py` 的 `spec_prompt_block` / `outline_prompt_block` 把同一份骨架注入写作与大纲 prompt，保证「规范—校验」不脱节。