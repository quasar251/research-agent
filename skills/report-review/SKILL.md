---
name: report-review
description: 报告交付前独立审查：机械层（引用/数值）+ LLM 语义层（证据溯源）+ 结构合规（委托 report-structure-schema-check），输出 fatal/fixable 与返工 feedback。Use when 最终报告交付前做质量守门、排查编造引用/无证据主张. Do not use for 检索阶段的来源分级（source-triage-grading）、章节骨架合规判定（report-structure-schema-check）或生成阶段的写作优化.
---

# 报告审查（Report Review）

交付前的最后一道独立质量守门。与报告写作模型**完全分离**，以唱反调的独立立场核验：
引用/主张是否真被检索证据池支撑、结构是否合规。本 skill **只做判定**——产出 fatal/fixable
清单与返工 `feedback`；**是否返工、返工几轮由编排层（sse 阶段机）决定**，skill 自身不执行返工。

三维分工（本 skill 只拥有前两维，第三维委托）：
- citation / claim（机械 + 语义）：本 skill 自有的判定；
- structure：**委托 `report-structure-schema-check`**，本 skill 只消费其结果并映射为 fatal/fixable。

## 输入 / 输出契约

**输入**：
- 已完成的报告 `run.report`（含 `structure` 体检结果、`citations` 参考文献、`sections` 正文 HTML、`takeaways`/`summary` 承重主张）；
- 证据池：`run.sources`（来源清单）+ `load_context(run_id)` 读到的检索原始素材。

**输出**（统一审查结果，落 `run.review`，摘要嵌 `run.report.structure.review`）：

- `round`：审查轮次（1-based）；
- `status`：pass（通过）/ rework（待返工）/ max_rounds_exceeded（达返工上限）/ error（审查异常）；
- `ok`：致命问题为空即 true；
- `fatal[]` / `fixable[]`：每条 `{dim, code, issue, detail, suggestion, ref?}`，`dim` ∈ citation / structure / semantic / claim；
- `mechanical`：机械层明细（citation / claim / structure）；
- `semantic`：语义层结果 `{ran, model, findings[], fatal[], fixable[], raw_error?}`；
- `feedback`：仅 rework 时填充，注入返工写作模型的致命清单。

## 判断原则

致命判定矩阵（fatal = 必须返工；fixable = 仅标注）：

| 维度 | fatal | fixable |
|---|---|---|
| citation | 编号越界、来源不在证据池（编造引用） | 同域不同路径、未被正文引用 |
| structure（委托 schema-check） | 必需要素缺失（执行摘要/核心结论/参考文献） | 推荐主题未覆盖、覆盖度低 |
| claim 机械 | 不判 fatal（数字找不到可能是口径换算） | partial / insufficient → 标注待加强 |
| semantic | 被证据证伪（refute）；承重主张无证据支撑（insufficient） | 存疑（doubt）、低置信度 → 标注 |

语义层铁律：**只允许指出证据池能证实或证伪的问题**；证据池没有的信息不得臆断为错误，
只能标 insufficient（证据不足）。`verdict` 封闭枚举：supported / doubt / refute / insufficient。

## 停止条件

- 本 skill 产出 fatal → **交由编排层返工**，不允许把 fatal 静默降级为 fixable；宁可建议删除该主张/引用，不得建议保留编造或无证据支撑的内容；
- 返工轮次上限（`MAX_REVIEW_ROUNDS`，默认 2）由编排层控制；本 skill 在每轮末尾据 `round` 判定是否已超限，超限则输出 status=max_rounds_exceeded（不自行决定交付）；
- 语义层（LLM）不可用时降级为纯机械层，流程不崩，前端标注「语义审查未执行」；
- 审查本身异常时标记 error（status=error），不阻断交付。

## 本项目接入点（已实现）

- 审查主体：`backend/stages/reviewer.py`
  - `review_report(run, *, cfg, max_rounds)` 主入口（async，任何异常降级）；
  - 机械层：复用 `quality_guards.validate_citations` / `verify_numeric_claims` + `report.structure`；
  - 语义层：独立 LLM pass（优先 smart_llm，降级 fast_llm，temperature=0.1），与写作模型分离；
  - 模型懒加载（`backend.utils.llm`），不拖慢后端启动。
- 阶段机：`backend/api/sse.py` 的 `review` 阶段（report → review → done）——**返工执行在编排层**：sse 读 `review.fatal` 决定「带 feedback 重入 report 重写」或「交付」，skill 只提供判定；fatal 自动重写、无 HITL 是编排策略，非本 skill 职责；
- 持久化：`run.review` / `run.review_feedback` / `run.review_rounds`（`runs.py` 新增列 + 幂等迁移）；
- 状态：`backend/storage/schema.py` STAGE_ORDER/LABELS/PROGRESS 含 review；
- 前端：报告头部「格式体检」条扩展展示「审查✓ / ⚠N致命」，可展开 `审查详情` 清单（`frontend/report.ts` structureHtml + `style.css`）；审查进行中复用 synthesize 卡片日志（`frontend/dialog.ts` handleCollectProgress 的 review 分支）；
- 测试：`tests/stages/test_reviewer.py`（机械层分类、JSON 容错、LLM 降级、语义致命判定、超轮次）。