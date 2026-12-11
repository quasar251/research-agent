---
name: report-markdown-normalizer
description: 把 LLM 产出的 markdown 报告规范化为标准结构化报告（抽取摘要/核心结论/参考文献/图表、剥标题序号、去重章节、角标链接化），并把正文 [n] 引用对齐证据池。Use when 报告生成后需要转成前端可渲染结构、或任意 markdown 报告要做结构化解析. Do not use for 报告质量审查判定（report-review）或章节骨架合规校验（report-structure-schema-check）.
---

# 报告 Markdown 规范化解析（Report Markdown Normalizer）

> **定位说明（非裁决类）**：本 skill 是**规范化解析流程**，不是裁决型判定——它**不产出 fatal、不判合规**，
> 只把非结构化 markdown 变成结构化字段。结构合规由 `report-structure-schema-check` 权威判定，
> 质量审查由 `report-review` 判定；本 skill 只**消费** schema-check 的结果并组装进报告，不改其判定。

把一份 LLM 直出的 markdown 报告转换成**标准结构化报告**（前端 RealReport 契约）。
本 skill 只负责「解析 + 规范化」，不做质量判定、不判合规、不改写内容：
判定类问题交给 `report-review`，骨架合规交给 `report-structure-schema-check`。

本质是**纯函数式单点流程**：输入 markdown（+ 来源清单 + 证据池），输出结构化字段，
与行业无关，可被任何「生成报告 → 前端渲染」的项目复用。

## 输入 / 输出契约

**输入**：
- `markdown_text`：researcher / writer 产出的 markdown 字符串（可能含代码块包裹、编号标题、重复章节、chart-spec JSON 围栏、正文角标 `[n]`）；
- `sources`：来源清单（`[{url, title, grade?...}]`），用于兜底生成参考文献与角标链接；
- `query`：调研主题（用于缺标题时的兜底题目）；
- `context`：证据池原文（角标链接化时按 URL 对齐来源）；
- `depth`：`simple` / `deep`，仅用于把结构校验的 depth 透传（本 skill 不判合规）。

**输出**（RealReport 结构，字段含义为契约核心）：

| 字段 | 说明 |
|---|---|
| `topic` | 报告主题（优先报告内标题，缺失回退 `query`） |
| `summary` | 执行摘要纯文本（剥离 HTML，引用换为编号） |
| `takeaways` | 核心结论 `[{text, strength, refs}]` |
| `citations` | 参考文献 `[{title, source, date, strength}]` |
| `sections` | 正文 `[{heading, kind, paragraphs}]`；正文首段 kind=`markdown`，末尾单独一节「参考资料」 |
| `charts` | 图表 `[{...}]`；无图表时从正文真实数值兜底生成至少一张 |
| `structure` | 结构体检结果（**本 skill 只透传/组装，不判 fatal**；合规判定委托 schema-check） |
| `coverage` / `cagr` / `partial` | 覆盖度、CAGR 抽取、是否残缺 |

## 解析步骤（固定流程，顺序不可乱）

1. **剥标题序号**：模型常把 prompt 编号抄进标题（`## 3. 市场规模`），统一剥掉，序号交给排版层。**必须在抽取 takeaways / 参考文献之前做**，否则章节匹配会错位。
2. **抽核心结论**：从「核心结论 / 关键结论 / 要点」类章节抽取 `takeaways`；列表项优先，整段文字先按「第X，」拆条，并剥掉「本章核心判断：」等误加的前缀标签（`_strip_takeaway_prefix`）。
3. **剥离「参考资料」章**：把正文里的参考资料条目单独抽出（`ref_items`），稍后与后端解析的 `refs` 合并成一份清单，避免重复。
4. **剥离重复章节**：正文里已由前端独立展示区（摘要卡片 / KEY TAKEAWAYS / REF 引用区）渲染的同名章节要剔除，避免内容重复。
5. **剥离 chart-spec 围栏**：LLM 直出的 `chart-spec` / `charts` JSON 围栏已单独提取为 `charts`，留在正文会显示成原始 JSON，需剔除；同一批图被模型重复输出到多个围栏时按「类型+标题+数据」去重，避免前端重复渲染。
6. **markdown → HTML**：支持 tables / fenced_code。
7. **角标链接化**：正文 `[n]` 角标按 `sources` 对齐到参考文献，生成可跳转链接（`_linkify_inline_citations`）；若正文没写「参考文献」章、`refs` 由 sources 兜底，则再用 `_linkify_plain_citation_numbers` 以兜底清单为编号基准补链接化，避免正文 `[n]` 残留纯文本。
8. **参考文献兜底**：`refs` 为空但 `sources` 非空时，用 sources 生成参考文献清单，保证报告末尾有「参考资料」。
9. **摘要数字编号化**：摘要里的引用替换为 `[n]`，与正文一致。
10. **图表兜底**：无 chart-spec 时先把报告里每个数值清晰的表格各转成一张图（`_tables_to_charts`，疑似评分/文本列跳过），仍无则从正文真实数值按单位分桶补图（`_fallback_chart`）；保证报告不为零图表。
11. **组装结构体检**：调用 schema-check 得到 `structure`，本 skill 只并入、不判 fatal、不改判定（见 `report-structure-schema-check`）。

## 判断原则

- **只规范化、不臆造**：所有输出字段必须可溯源到输入 markdown / sources，不允许凭空补内容；
- **去重优先**：同名章节、重复参考文献、重复摘要一律合并或剥离，优先保证单一展示；
- **保底不保真**：参考文献 / 图表在输入缺失时用兜底生成，但兜底必须来自真实 sources / 真实正文数值，不得造假；
- **序号与角标交给解析层**：剥离序号、对齐角标是机械流程，不做语义改写；
- **脏输入容错**：代码块包裹、JSON 围栏、编号标题、重复章节是常态输入，必须稳定消化而非报错。

## 停止条件

- markdown 为空且 sources 为空：返回空结构 + `partial=true`，不伪造报告；
- 单步解析异常：该步降级（如角标链接化失败则保留纯文本 `[n]`），不阻断整体；
- 结构体检（schema-check）不可用：`structure` 返回放行结果（`ok=true`），本 skill 不因此失败；
- 规范化后仍缺关键字段（如 summary/takeaways 皆空）：仅标记，不阻断交付，交由 report-review 判定。

## 本项目接入点（已实现）

- 实现主体：`backend/stages/report_mapper.py`
  - 主入口：`markdown_to_real_report(markdown_text, sources, query, context, depth)`（纯函数，无副作用）；
  - 子步骤：`_strip_heading_numbers` / `_extract_takeaways`（含 `_strip_takeaway_prefix`）/ `_extract_reference_items` / `_strip_sections` / `_strip_chart_blocks` / `_linkify_inline_citations`（兜底路径再接 `_linkify_plain_citation_numbers`）/ `_refs_from_sources` / `_build_reference_section` / `_extract_summary` / `_extract_charts` / `_tables_to_charts` / `_fallback_chart`；
  - 结构体检：`_check_structure(html, depth, ...)` 委托 `backend/report_spec.py` 的 `check_report`（见 `report-structure-schema-check`）。
- 前端契约：`frontend/` 的 RealReport / `report.ts`（markdown 分支用 innerHTML 渲染 `kind=markdown` 的 section）。
- 调用方：报告撰写完成、审查前置阶段（`backend/api/sse.py` 的 report 阶段）产出 `run.report`。
- 测试：与报告结构相关的用例见 `tests/`（结构体检、图表兜底、参考文献合并等）。