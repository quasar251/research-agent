# 新增报告审查 agent

## Context（为什么做）

当前流水线已具备**机械层**质量守门：`quality_guards.validate_citations`（引用编号对齐 / 来源是否在证据池）与 `verify_numeric_claims`（数值主张同形匹配），以及 `report_spec.check_report`（必需要素 + 章节覆盖度）。但两份 skill 文档（`citation-grounding-check`、`claim-verification`）都明确标注：**语义层尚未实现**——即「引文是否真出现在来源原文中」「承重主张是否被证据支撑/证伪」这层独立批判校验缺失。

本次新增一个独立的**报告审查 agent**，在报告撰写完成后、交付前运行：机械层复用现有结果，语义层由独立 LLM pass 补全；发现**致命问题自动返工**重写报告，可修问题仅在前端标注。阶段机新增 `review` 阶段，前端在现有「格式体检」条上扩展展示审查结论。

用户已确认：致命自动返工 / 新增独立 review 阶段 / 覆盖格式规范+证据溯源(语义)+数值主张复核 / 前端扩展现有格式体检条。

## 总体流程

```
plan → research → outline → report → review → done
                          ↑           │
                          └─ 致命则带反馈自动返工（最多 MAX_REVIEW_ROUNDS 次）
```

- `report` 写完不再直接 `done`，落库后 `stage="review"`；
- `review` 跑「机械层 + 语义层」，聚合 `fatal` / `fixable`；
- 有 `fatal` 且未超轮次 → 写 `run.review_feedback`、`stage="report"` 自动重写（无 HITL）；
- 无 `fatal` 或超轮次 → `done`；
- 全量审查结果存 `run.review`，摘要嵌进 `run.report.structure.review`。

---

## 1. 新增 `backend/app/adapter/reviewer.py`

不重复实现校验逻辑：机械层直接消费 `report.structure`（`report_mapper` 已算好），语义层是唯一新增 LLM pass。

### 函数签名
- `review_report(run: dict, *, cfg=None, max_rounds: int = 2) -> dict` — 主入口；内部 try/except，任何异常降级为纯机械层，不抛错。
- `_mechanical_review(run) -> dict` — 读 `run.report["structure"]`，并轻量重调一次 `validate_citations(body_html, refs, sources)` 拿 fatal 明细（毫秒级、无副作用）：
  - `body_html` = `report["sections"][0]["paragraphs"][0]`；`refs` = `report["citations"]`；`sources` = `run["sources"]`。
- `_semantic_review(report, sources, context, cfg) -> dict` — LLM，模型优先 `cfg.smart_llm_*`，为空降级 `cfg.fast_llm_*`；`temperature=0.1`；照搬 `planner._ask` 懒加载模式与 `_parse_json` 容错。
  - 输入：报告正文 HTML（截断 ~8000 字）+ 承重主张（takeaways.text + summary）+ 证据池（context 截断 ~12000 字 + 来源标题/URL 列表）。
  - Prompt：独立审查员立场、与写作模型分离唱反调；**只允许指出证据池能证实/证伪的问题**（证据池没有 → 标「证据不足」而非「错误」）；输出严格 JSON。
  - 异常 → `semantic.ran=False`，不阻断。
- `_classify(mechanical, semantic) -> (fatal[], fixable[])` — 聚合判定（见 §2）。
- `_build_feedback(fatal, fixable) -> str` — 返工 prompt 文本。
- `_compact_for_frontend(review) -> dict` — 嵌入 `report.structure.review` 的摘要子集。
- `_parse_json(text) -> dict` — 复用 `planner._parse_json` 的容错逻辑。

### 审查结果 dict schema（存 `run.review`）
```json
{
  "round": 1,
  "status": "pass | rework | max_rounds_exceeded | error",
  "ok": true,
  "fatal_count": 0, "fixable_count": 0,
  "fatal":   [{"dim":"citation|structure|semantic|claim","code":str,"issue":str,"detail":str,"suggestion":str,"ref":str?}],
  "fixable": [同上],
  "mechanical": {"citation": {...}, "claim": {...}, "structure": {...}},
  "semantic": {"ran":true,"model":str,"findings":[...],"fatal":[...],"fixable":[...],"raw_error":str?},
  "feedback": "",
  "created_at": "..."
}
```

---

## 2. 致命判定规则（fatal = 必须返工；fixable = 仅标注）

| 维度 | 来源 | fatal | fixable |
|---|---|---|---|
| citation | `validate_citations` | 编号越界、来源不在证据池（编造引用） | 同域不同路径、未被正文引用 |
| structure | `check_report` → `structure.missing` | 必需要素缺失（执行摘要/核心结论/参考文献） | `suggested` 未覆盖、`coverage` 低 |
| claim 机械 | `verify_numeric_claims` | **不判 fatal**（数字找不到可能是口径换算） | partial / insufficient → 标注待加强 |
| semantic | LLM | `verdict=refute`（被证伪）；承重主张 `verdict=insufficient` 且无来源支撑 | `verdict=doubt`、低置信度 → 存疑/待加强 |

聚合：`fatal = citation.fatal + structure.missing + semantic.(refute + 无支撑承重主张)`；`ok = (fatal 为空)`。语义层不可用时 fatal 只来自机械层，流程不崩。

---

## 3. 阶段机改造 `backend/app/api/sse.py`

`_run_worker` 的 `while True` 循环：

**A. report 分支末尾**（L308-349）：保留写 `report`/`metrics`、注册 artifact，但把 `store.update(stage="done", status="completed", ...)` + `done_event()` + `return` 改为 `store.update(stage="review", report=..., metrics=..., note="报告撰写完成，进入审查")`，**不 push done、不 return**，循环回到顶部读 `stage="review"`。调 `run_stage_report` 新增传参 `review_feedback=run.get("review_feedback") or ""`。

**B. 新增 `if stage == "review":` 分支**（report 分支之后、未知阶段兜底之前）：
- `await on_progress("synthesize")`（复用第 3 阶段卡片显示进行中）；`await q.put(progress_event({"kind":"review",...}))`；
- `rounds = int(run.get("review_rounds") or 0) + 1`；若 `rounds > MAX_REVIEW_ROUNDS`：强制收尾（出最终结论，标 `max_rounds_exceeded`），`store.update(stage="done", status="completed", review=..., report=_embed(...))`，register_artifact，`done_event()`，return；
- 否则 `review = review_report(run, cfg=get_cfg())`，`store.update(review=review, review_rounds=rounds, report=_embed(run["report"], review))`，register_artifact；
- `if review["ok"]` → `stage="done", status="completed"` + `done_event()` + return；
- else → 写 `review_feedback=review["feedback"]`、`stage="report"`、note 标注返工轮次，**不 return**，循环重入 report 分支。
- 模块级常量 `MAX_REVIEW_ROUNDS = 2`（防死循环）。
- `_embed_review(report, review)` 小工具：`report.setdefault("structure",{})["review"] = _compact_for_frontend(review)`。
- 顶部 import 加 `from ..adapter.reviewer import review_report`。

**返工反馈注入** `backend/app/adapter/researcher.py`：
- `run_stage_report` 签名加 `review_feedback: str = ""`；
- `_outline_prompt` 签名加 `review_feedback: str = ""`，返回串末尾追加「【审查返工意见（必须修复）】{review_feedback}」；`run_stage_report` 调 `_outline_prompt(outline, depth, review_feedback)`。

---

## 4. 持久化字段 `backend/app/store/runs.py`

新增三个 run 顶层字段，**走正式列 + 幂等迁移**（与 `plan_feedback`/`outline_feedback` 模式一致）：

| 字段 | 列归属 | 说明 |
|---|---|---|
| `review` | 新增 `review TEXT`，加入 `_JSON_COLUMNS` | 全量审查结果 |
| `review_feedback` | 新增 `review_feedback TEXT DEFAULT ''`，加入 `_SCALAR_COLUMNS` | 返工反馈 |
| `review_rounds` | 新增 `review_rounds INTEGER DEFAULT 0`，加入 `_SCALAR_COLUMNS` | 返工计数 |

改动点：`_SCHEMA` 的 CREATE TABLE 加三列；`_ensure_schema` 末尾加幂等迁移（读 meta `review_cols_v1`，未设置则 `try ALTER TABLE ADD COLUMN` 三条，成功后 `_meta_set`）；`_KNOWN_KEYS` 加三字段；`_to_row`/`_from_row` 显式处理三列（`review` 走 `_dumps`/`_loads`，`review_rounds` 转 int）。

> 零迁移备选：三字段不放 `_KNOWN_KEYS`，靠现有 extra 列自动落盘（`store.update` 直接可写、`get` 可还原），可省迁移代码。实现时若想最小改动可用此方案，但正式列语义更清晰，推荐前者。

---

## 5. `backend/app/state/schema.py`

- `STAGE_ORDER` 加 `review`（report 后、done 前）；
- `STAGE_LABELS` 加 `"review": "报告审查"`（否则进度 label 回退成原始串）；
- `STAGE_PROGRESS` 加 `"review": 0.96`（介于 report 0.90 与 done 1.0 之间）；
- `HITL_STAGE_LABELS` 不动（review 无人工审批门）；
- `new_run` 初始化 `"review": None`、`"review_feedback": ""`、`"review_rounds": 0`。

---

## 6. SSE / 前端联动（最小改动 + 审查进度可见）

- `sse.py` `_STAGE_TO_DISPLAY`（L52）加 `"review": "synthesize"`——**复用现有第 3 阶段卡片**，不新增前端阶段卡片（`dialog.ts REAL_STAGE_INDEX` / `stages.ts buildRealStages` 保持 3 阶段不动），resume 的 `gen_watch` 也靠此映射正常恢复。
- `frontend/dialog.ts` 在 stage/progress 事件处理处加轻量分支：`ev.type==='progress' && ev.data.kind==='review'` → 更新 synthesize 卡片运行日志为「报告审查：发现 N 致命 / M 可修…」。最终结论由报告头部体检条展示。

---

## 7. 前端改动

- `frontend/mock.ts` `ReportStructure`（L116）加 `review?: ReviewSummary`，并定义 `ReviewFinding` / `ReviewSummary` 接口（`round, status, ok, fatal_count, fixable_count, semantic_ran, fatal?, fixable?`）。
- `frontend/realApi.ts`：`RealReport.structure` 已是 `ReportStructure`，自动获得 `review`；可选 `RealRunDetail` 加 `review?` 便于历史直读。
- `frontend/report.ts` `structureHtml`（L670）扩展：
  - `ok` 判定追加 `&& (!rv || rv.ok)`；
  - `parts` 追加：`rv.ok ? '审查✓' : `审查⚠${rv.fatal_count}致命``，附 `·可修${rv.fixable_count}`；`max_rounds_exceeded` 标注「达上限」；
  - `tip`（悬停）追加致命/可修清单逐条 `issue — suggestion`；语义未跑标注「语义审查未执行」；
  - 致命时外层加 `is-error` class；当有问题时在徽章后输出 `<details class="review-detail">` 可展开明细清单。
- `frontend/style.css`（`.report-structure` L1429 附近）：加 `.is-error` 红色态（现有无 `--red`，用硬编码红或先在 `:root` 加 `--red`）与 `.review-detail` 字体/间距样式。

---

## 8. Skill 文档

- 新增 `skills/report-review/SKILL.md`：frontmatter（name/description）+ 输入输出契约（对应 reviewer schema）+ 判断原则（fatal/fixable 矩阵 + 「只指出证据池可证实/证伪的问题」）+ 停止条件（max_rounds、致命必返工不静默降级、语义层不可用降级机械层）+ 接入点。
- 更新 `skills/citation-grounding-check/SKILL.md` L40 与 `skills/claim-verification/SKILL.md` L41 的「语义层尚未实现」说明，改为指向 `report-review` 已实现。

---

## 9. 测试 `tests/test_reviewer.py`（新增）

照搬 `tests/test_quality_guards.py` 风格，全程 monkeypatch LLM 不依赖网络：
1. 机械层分类：citation fatal → `review.fatal` 且 dim=citation；citation fixable → fixable；`structure.missing` 含必需要素 → fatal；`suggested` 非空但 invariants 全 → 仅 fixable；claim partial/insufficient → 不进 fatal。
2. `_parse_json` 容错：```json 围栏、尾随逗号、纯文本 → 返回 `{}` 不抛。
3. 聚合与 ok/status：fatal 非空 → `ok=False`、`round<max` → `status="rework"`；fatal 空 → `pass`、`feedback=""`。
4. LLM 降级：monkeypatch 抛异常 / 返回空 → `semantic.ran=False`、`review` 正常返回、`ok` 由机械层决定、不抛错。
5. 语义致命：mock LLM 返回 `verdict=refute` → fatal；takeaways 主张 `verdict=insufficient` → fatal；`verdict=doubt` → fixable。
6. 超轮次：`max_rounds=0` → `status="max_rounds_exceeded"`、不触发 rework 反馈。

---

## 10. 端到端验证

1. `pytest tests/test_reviewer.py tests/test_quality_guards.py tests/test_report_spec.py -q` 全绿。
2. 启动后端，确认 import 无报错（reviewer 懒加载 LLM，不拖慢启动）。
3. 前端发一个 simple 调研 → 过 plan/outline 两道 HITL → 观察 SSE：报告写完后收到 `progress kind=review`，随后 `done`。
4. `GET /research/{run_id}` 断言：`stage=="done"`、`review` 为含上述字段的 dict、`review_rounds>=1`、`report.structure.review` 存在。
5. 返工路径：临时强制返回一个 citation fatal → 观察 report→review→report 循环、`review_rounds` 递增、`review_feedback` 非空；到 `MAX_REVIEW_ROUNDS` 后 `status="max_rounds_exceeded"` 并 done，不无限循环。
6. 前端展示：报告头部体检条出现「审查」段；hover / 展开详情能看到 fatal/fixable 清单；语义层不可用时显示「语义审查未执行」但流程不崩。
7. 断点续跑：审查中掐断 SSE 再重连 → 从 review 阶段恢复并完成，`run.review` 落库不丢。
