# Skill 设计

> Skill 是上下文的**受控注入**，教 Agent 如何组合已获准的能力；核心机制是**渐进式披露**。

---

## 1. 职责

**MCP 给 Agent 新能力，Skill 教 Agent 怎样组合已获准的能力**。两者必须分开，Skill 不构成隐式权限升级。

| 类型 | 内容 | 举例（行业调研） |
| --- | --- | --- |
| Tool / MCP | 原子能力 | 网页抓取、搜索引擎、PDF 解析、数据库查询、图表生成 |
| Skill | 组合知识 | SWOT 分析流程、竞品定价口径、财务可视化规范、报告章节结构 |

---

## 2. Skill 定义与组织

- **Skill 定义**：唯一 id、名称、绑定阶段、正文（Markdown 或结构化定义）、引用的 Tool 列表（仍需过 PermissionGate）。
- **路由结果**：每个新子任务开始时返回本轮活跃 Skill 集合。

> 裁剪说明：原设计的"活跃 / 非活跃集合 + 冲突裁决规则"是通用 skill 编排器的防御设计。调研 Skill 数量有限，按阶段路由已天然互斥，已移除冲突裁决。

---

## 3. 渐进式披露机制

Skill 注入的是**长文本流程知识**，直接吃上下文窗口，因此必须渐进式披露，不能一次性塞满：

1. **随阶段路由**：Skill 绑定阶段，搜集阶段的 Skill（多角度查询生成）与分析阶段的 Skill（交叉验证）**不应同时**出现在一个 Agent 上下文。
2. **按需加载**：通过 prepare_context 按需加载，不一次性塞满。
3. **子任务级返回**：每个新子任务开始时，先调路由入口，返回本轮活跃 Skill 集合。

---

## 4. 与其他模块的耦合

- **受控注入上下文**：Skill 是上下文的一种注入形式（见 `context.md`）。
- **绑定权限边界**：Skill 正文不构成新执行权限；引用的 Tool 仍走 PermissionGate（见 `security.md`）。
- **间接约束工具使用**：Skill 通过「引用的 Tool 列表」间接约束某个阶段实际会用到哪些 Tool，而不是直接裁剪 Tool schema（见 `tool.md`）。

---

## 5. 关键设计点

- 每个新子任务开始时，先调路由入口，返回本轮活跃 Skill 集合。
- 最小权限：某调研项目不需要的 Tool，不进入该项目的 Tool Registry。

---

## 6. 生产级关注点

### 6.1 版本管理

- Skill 带版本号，正文每次变更即升版。
- 子任务引用 Skill 时记录版本，保证可复现（"当时用的哪个版本"）。

### 6.2 升级兼容

- 升级不改变已运行任务的活跃 Skill 集合（快照锁定）。
- 旧版本保留到无引用后再下线，避免历史任务回溯失败。

---

## 7. 实现落点（当前代码）

本项目的 Skill 分两层，**均无运行时加载器 / 无版本管理 / 无冲突裁决 / 无渐进式披露路由**（§2-§3、§6 是概念目标，代码尚未实现）：

1. **设计真源层**：顶层 `skills/` 8 个目录各含一份 `SKILL.md`，定义质量规则；无代码读取它们，仅以"设计真源"身份在注释里映射到运行时实现。

   | SKILL.md | 运行时实现 |
   | --- | --- |
   | `source-triage-grading` | `stages/quality_guards.py::grade_source(s)` + `skills/source_trier.py`（`runner.py` 主检索/补检索后调用） |
   | `citation-grounding-check` | `stages/quality_guards.py::validate_citations` + `validate_reference_format`（`report_mapper.py` 写 `structure.quality`、`reviewer.py` 机械层重算） |
   | `claim-verification` | `quality_guards.verify_numeric_claims`（机械层）+ `stages/reviewer.py` 语义层 |
   | `report-review` | `stages/reviewer.py::review_report`（机械层 + LLM 语义层）经 `skills/report_reviewer.py` 薄封装 |
   | `report-markdown-normalizer` | `stages/report_mapper.py`（markdown → RealReport 解析规范化） |
   | `report-structure-schema-check` | `backend/report_spec.py`（骨架定义 + `check_structure`），校验在 `report_mapper.py` |
   | `sub-question-planning` | `stages/planner.py::generate_plan`（无注释映射，逻辑对应） |
   | `industry-chart-builder` | `report_spec.py::CHART_RULES` + `report_mapper.py` 图表解析（无注释映射） |

2. **能力类层**：`backend/skills/*.py` 是被 `agent.py` / `stages/` 真实 import 的运行时能力（`ResearchConductor` / `ReportGenerator` / `ContextManager` / `BrowserManager` / `SourceCurator` / `SourceTriageSkill` / `ReportReviewerSkill` / `ImageGenerator` / `DeepResearchSkill`）。其中 `curator`（默认 `CURATE_SOURCES=False`）、`deep_research`（仅 `report_type=="deep"`，stages 从不传）、`image_generator`（默认 `IMAGE_GENERATION_ENABLED=False`）当前流水线不触发。

> 结论：概念层的"Skill 路由 / 活跃集合 / 版本快照"是待建设项；当前 Skill 等价于"写死在 stages/report_spec 里的规则 + 文档化的 SKILL.md 蓝图"，绑定阶段靠代码调用点而非路由机制。
