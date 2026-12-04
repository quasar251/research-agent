---
name: citation-grounding-check
description: 机械校验报告引用的存在性与内容一致性，守住可追溯底线。Use when 交付前校验报告引用、排查引用编造、核对引用编号与参考文献对齐. Do not use for 主张是否成立的判断（claim-verification）或来源分级（source-triage-grading）.
---

# 引用存在性与内容一致性校验（Citation Grounding Check）

> **实现归属**：本 skill 是引用校验**判定规范**（五态 + fatal/fixable）。其**机械层**实现位于
> `quality_guards.validate_citations`；**语义层**（引文是否真支撑主张）实现位于
> `report-review` 的语义 pass（`backend/stages/reviewer.py`）。本 skill 负责定义"怎么判"，不重复实现代码。

可追溯承诺的底线：可机械验证程度最高、ROI 最高、返工成本最低。
先把这一环做扎实，比任何生成优化都更能提升报告可信度。

## 输入 / 输出契约

**输入**：报告草稿中的引用列表 + 证据池（含原文片段）+ 来源快照。

**输出**（每条引用一条）：

- `result`：exists（存在）/ missing（不存在）/ mismatch（内容不匹配）/ offset_error（偏移错误）/ numbering_error（引用编号错位）
- `severity`：fatal（致命）/ fixable（可修）
- `fix`：修复建议

## 判断原则

- URL 可访问（快照或重新抓取均可）；
- 引文**逐字**出现在被引来源中（先精确匹配，失败再做大小写/空白归一化匹配）；
- 引文语义与所支撑的主张一致（防止"原文存在但答非所问"）；
- 编号与参考文献列表一一对应（本项目正文 [n] ↔ 参考文献 1. 2. 3.）。

## 停止条件

- **致命失败（引用不存在、内容完全不符）必须返工，不允许静默降级**——宁可删除该主张或该引用，不得保留编造引用；
- 可修失败（格式、编号错位）批量修复；
- 校验未通过的引用不得进入最终交付物。

## 本项目接入点（已实现）

- 机械校验：`backend/stages/quality_guards.py` 的 validate_citations——编号越界（致命） / 来源不在证据池（致命） / 同域不同路径（可修） / 未被正文引用（可修），URL 归一化（去 fragment/query/尾斜杠）后比对；
- 管线位置：report_mapper.markdown_to_real_report 报告组装后执行，结果并入 structure.quality；
- 前端展示：报告头部体检条（引用 ✓ 或 ⚠N，悬停显示问题详情）；
- 编号与参考文献一一对应：`report_mapper._build_reference_section` / `_linkify_inline_citations`（格式层，已有）；
- **语义层校验（引文/主张是否真被来源支撑）已由 report-review 实现**：`backend/stages/reviewer.py` 的语义层 pass 以独立立场核验承重主张与证据池的关系，输出 supported / doubt / refute / insufficient，refute 与无支撑承重主张触发返工。