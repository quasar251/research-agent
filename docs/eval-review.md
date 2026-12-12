# 研小报 Agent 评估体系 Review & 改进方案

> 基于美团《Agent 评测漫谈》（tech.meituan.com, 2026-08-07）的方法论，对研小报现有评估体系（`docs/eval.md` + `evals/`）做一次对照体检，并给出图文并茂的改进方案。

---

## 0. 结论先行

美团文章的核心理念可浓缩为两句话，恰好命中研小报现状的症结：

1. **评测对象从「回答」转向「任务系统」**：评的是"事情做成没有、怎么做的"，而不仅是"报告写得好不好"——研小报虽非开放式长程 Agent，但同样是多步任务系统。
2. **观测是评测的基石**（观测 + 评测 = 持续迭代），而机评的可信度取决于**人机一致**，指标体系要靠 **Good/Bad Case 飞轮**喂出来，而不是一次设计完美。

对照研小报，得出三句话结论：

| 结论 | 一句话 |
| --- | --- |
| **结果层强、过程层空** | 6 个报告文本指标已落地，但 `docs/eval.md §3.3` 自认"过程质量基本未实现" |
| **有机评、无校准** | LLM grader（DeepSeek）自动打分，但从未做过人机对齐，按美团标准只能算"机器标注" |
| **有资产、没接上** | 研小报"状态可重放 + 四角色校验边界"是天然 Trace，评估层却没用到它 |

**最高杠杆的一步**：把已有的状态/检查点/溯源资产接进评估，先做**过程层（Trajectory）评估**，再补**人机对齐**。

---

## 1. 现状盘点

### 1.1 现有评估资产地图

```mermaid
flowchart TB
  subgraph EVAL["evals/ 评估体系（离线脚本）"]
    direction TB
    Q[调研 Query] --> R[Researcher<br/>多 Agent 流水线]
    R --> REPORT[结构化报告]

    REPORT --> QE[quality_eval<br/>报告文本 6 指标]
    REPORT --> HE[hallucination_eval<br/>报告 vs 抓取素材]
    REPORT --> SE[simple_evals<br/>SimpleQA 事实性]

    QE --> G[grader.py<br/>DeepSeek 判分]
    HE --> G
    SE --> G

    G --> LOG[logs/*.jsonl<br/>历史基线]
    B[benchmark.py 固定主题集] --> R
    P[perturbation.py 指标灵敏度] --> QE
  end
```

### 1.2 已实现 / 未实现对照

| 层 | 设计目标（`docs/eval.md`） | 实际落地 | 状态 |
| --- | --- | --- | --- |
| 报告质量 RACE | 全面性 / 洞察力 / 指令遵循 / 信息密度 | 仅 `subtopic_coverage` 近似 | ⚠️ 部分 |
| 事实与引用 FACT | 引用精度/召回、claim 级核查、可达性 | `citation_faithfulness`、`unsupported_claim`、`hallucination`、`source_diversity`、`source_authority` | ✅ 较好 |
| 过程质量 | 覆盖度 / 证据强度分布 / 溯源完整性 / 无静默缺口 | **全部未按语义实现** | ❌ 空 |
| 基准对比 | 多配置、模型横评、diff 历史 | `benchmark.py --compare` | ✅ 已落地 |
| 回归门禁 | 分数低于阈值阻止上线 | 无 CI、无自动门禁 | ❌ 空 |

关键证据（`docs/eval.md`）：
- 过程层四指标"均未按上述语义实现"（§3.3）
- `takeaways[].strength` 恒为 `"inferred"`，四档证据强度不存在（§3.3）
- 结论级"来源/角色/时间"溯源链未实现（对齐 `observability.md §2`）
- 回归门禁"无 CI 配置，手动脚本执行"（§6.3）

---

## 2. 美团方法论对照框架

美团文章给出了一个可复用的评测方法论骨架，我用它做体检基准：

```mermaid
flowchart LR
  subgraph 核心公式
    A[观测<br/>Trace/审计/指标] --> B[评测<br/>四层]
    B --> C[持续迭代]
    C --> A
  end
```

### 2.1 四层评测模型（美团 §1.3）

| 层 | 回答的问题 | 研小报映射 |
| --- | --- | --- |
| **结果层** | 任务完成没、输出可用不 | 报告文本质量（RACE + FACT） |
| **过程层** | 规划合理不、步骤稳定不 | 研究矩阵覆盖、证据强度、溯源链 ← **缺** |
| **效率层** | 耗时、Token、工具调用次数可接受不 | `cost/latency/total_calls` 有记录，未纳入评分 |
| **风险层** | 越权、误操作、安全隐患 | 证据强度真实性、引用失效、推断冒充实锤 ← **缺** |

### 2.2 六大方法论要点对照

| # | 美团要点 | 研小报现状 | 差距 |
| --- | --- | --- | --- |
| 1 | 观测是评测基石 | observability 与 eval 分离，审计事件/上下文快照未落地 | 🔴 高 |
| 2 | 搭桥（模型指标↔业务指标） | 个人产品无 DAU，缺"用户价值↔报告质量"桥梁 | 🟡 中 |
| 3 | 人人一致 + 人机一致 + Rubric 二元化 | LLM grader 无人机对齐校准 | 🔴 高 |
| 4 | Good/Bad Case 数据飞轮 | 固定 benchmark，无失败样本沉淀闭环 | 🔴 高 |
| 5 | 实践科学（先飞轮后复杂指标） | 设计文档指标多、落地少，印证此点 | 🟡 中 |
| 6 | 评测基建（回放/Case 管理/沙箱/AI 评测引擎/归因/回归/门禁） | 有回放基础，缺归因/回归/门禁 | 🟡 中 |

---

## 3. 差距分析（Gap Analysis）

### Gap 1：过程层评估缺失（最致命）

研小报是**多步固定编排的调研工作流**（4 阶段 DAG：规划 → 搜集 → 核查 → 合成），多次调用检索器/抓取器、读取中间结果再决策——严格说不算开放式长程 Agent（horizon 有界、无动态重规划），但中间的关键决策（子题拆分、证据强度标注、缺口回补）同样不可见。当前 6 个指标全打在**最终报告文本**上，完全看不到"怎么做的"。

美团 §1.3 的原话直击要害：

> 两个 Agent 可能最终都"做对了"，但一个路径清晰、一个反复试错靠偶然命中。只看最终答案会把两者误判为同一水平。

这对应研小报的一个真实风险：报告文字流畅、结构完整，但**检索漏了关键子题、证据强度被虚标**，现有指标测不出来。

```mermaid
flowchart TB
  subgraph 现在["现在：只看结果"]
    R1[报告] --> M1[6 个文本指标]
  end
  subgraph 应补["应补：看轨迹"]
    T[Trace 执行轨迹] --> M2[覆盖度]
    T --> M3[证据强度分布]
    T --> M4[溯源完整性]
    T --> M5[无静默缺口]
  end
```

### Gap 2：机评无校准（可信度存疑）

`subtopic_coverage`、`unsupported_claim`、`hallucination` 全部靠 DeepSeek grader 自动打分，但**从未做过人机对齐**。美团 §2.3 明确区分：

> 机器预标注只有在人机一致率保障下才能称为自动化评测，否则只是机器标注。

按此标准，研小报当前处于"机器标注"阶段——分数能看，但不能直接当准绳。美团给的方法：指标下钻 → Rubric 二元化（是/否/未知）→ 用 unknown 占比反查定义 → 直到人机一致率达 85%/90%。

### Gap 3：无失败样本飞轮

当前 benchmark 是**固定主题集**（`benchmark.py` 的高/低权威域主题），没有"线上 Bad Case → 评测样本 → 反哺指标"的闭环。美团 §2.4 强调 **Bad Case 价值最高**，因为它暴露能力边界与系统短板。

### Gap 4：观测资产未接上评估（最大势能差）

这是研小报最可惜的一点：**它天生有 Trace，评估却没用上**。

| 资产 | 设计文档 | 实现现状 | 评估能用它做什么 |
| --- | --- | --- | --- |
| 状态可重放 | `state.md` | 检查点已落地（阶段边界粒度） | 全链路回放 |
| 四角色校验边界 | README | Lead/Collector/Verifier/Synthesizer 边界清晰 | 归因到角色 |
| 溯源链 | `observability.md §2` | ❌ 未实现 | 溯源完整性指标 |
| 审计事件 | `security.md §3` | ❌ 未实现 | 过程层效率指标 |
| 上下文快照 | `context.md §2` | ❌ 未实现 | 判断"该角色当时看到了什么" |

---

## 4. 改进方案（分优先级）

### 4.1 目标架构

```mermaid
flowchart TB
  subgraph OBS["观测层（补齐审计事件/上下文快照/溯源链）"]
    TR[Trace 溯源链]
    AU[审计事件]
    CS[上下文快照]
    MT[run.metrics]
  end

  subgraph EVAL["评估层（四层）"]
    RESP[结果层<br/>报告质量 + 事实引用]
    TRAJ[过程层<br/>覆盖度/证据强度/溯源/缺口]
    EFF[效率层<br/>工具调用/规划稳定性]
    RISK[风险层<br/>证据强度真实性]
  end

  subgraph CAL["校准层"]
    RUB[二元化 Rubric]
    H2H[人机对齐]
  end

  subgraph LOOP["迭代闭环"]
    BC[Bad/Good Case 台账]
    GATE[回归门禁 CI]
  end

  OBS --> EVAL
  CAL --> EVAL
  EVAL --> LOOP
  LOOP -->|反哺指标| EVAL
  LOOP -->|反哺 Prompt/Skill/模型| TR
```

### 4.2 P0-1：过程层评估落地（接状态实体）

**目标**：把 `docs/eval.md §3.3` 四个过程指标从状态实体里真正算出来，而非停在"LLM 判子题覆盖"的替代方案。

```mermaid
sequenceDiagram
  participant R as Researcher
  participant S as State/检查点
  participant E as 过程层评估

  R->>S: 规划矩阵(研究矩阵格子状态)
  R->>S: 证据台账 + Claim 证据强度
  R->>S: 溯源链(来源/角色/时间)
  R->>S: 缺口标记(research_gap)
  E->>S: 读取轨迹快照
  E->>E: 覆盖度 = 已完成格子/总格子
  E->>E: 证据强度分布 = 四档占比
  E->>E: 溯源完整性 = 关键结论可回溯
  E->>E: 无静默缺口 = 无未处理且未标 unresolved 的 gap
```

**落地要点**：
- 覆盖度：用研究矩阵格子状态派生（替换 `report_spec.check_structure` + `len(sources)/10` 的启发式近似）。
- 证据强度分布：补上 `takeaways[].strength` 的四档真实赋值（当前恒 `inferred`，见 `report_mapper.py`），再统计占比。
- 溯源完整性：先落地 `observability.md §2` 的四要素溯源链（Agent/上下文/来源/强度），评估才有原料。
- 无静默缺口：把 `research_gap` 阶段的回补结果转成评估指标。

**前置依赖**：观测层资产（溯源链、上下文快照）需先补齐——这也是美团"观测是评测基石"的直接体现。

### 4.3 P0-2：人机对齐 + 二元化 Rubric

**目标**：给现有 LLM grader 做一轮校准，验证判分可信度，把"机器标注"升级为"自动化评测"。

```mermaid
flowchart LR
  S[抽样报告] --> D[下钻: 模糊指标拆维度]
  D --> B[二元化: 是/否/未知]
  B --> H[背靠背人工标注]
  H --> M[机评同题]
  M --> C{人机一致率<br/>≥85%?}
  C -- 否 --> U[用 unknown 占比反查<br/>重定义 Rubric]
  U --> B
  C -- 是 --> A[采信机评 + 规模化]
```

**落地要点**：
- 选 2~3 个最依赖 LLM 的指标（`unsupported_claim`、`subtopic_coverage`、`hallucination`）先校准。
- 抽 20~30 份真实报告，产品/研发背靠背标注，与 grader 结果比对。
- 把"证据强度四档"等模糊判据下钻成可二元判断的 Rubric（对齐美团 §2.3 的作文/口语化案例）。
- 输出一份 `evals/rubrics/` 的 Rubric 定义 + 人机一致率报告。

### 4.4 P1-1：Bad/Good Case 数据飞轮

**目标**：从"固定主题集"升级为"失败样本驱动"的评测样本库。

```mermaid
flowchart TB
  P[线上调研任务] --> F{人工/自动发现}
  F -- 好 --> G[Good Case<br/>定义'好'的范式]
  F -- 坏 --> B[Bad Case<br/>暴露能力边界]
  G --> S[转成标准评测样本<br/>题目+黄金结论+引用标注]
  B --> S
  S --> E[回灌 benchmark]
  E --> P
```

**落地要点**：
- 建一个极简台账 `evals/datasets/cases.jsonl`（字段：query / 预期子题 / 黄金结论 / 引用标注 / 问题类型）。
- 每次人工发现报告问题（引用失效、结论错、子题漏、强度虚标），沉淀一条 Bad Case。
- 用 `--compare` 在历史基线 + 新 case 上回归，让指标随真实失败样本生长。

### 4.5 P1-2：回归门禁 + CI

**目标**：把评估从"手动脚本"变成"发布前自动门禁"。

```mermaid
flowchart LR
  PR[PR/版本升级] --> CI[CI 触发]
  CI --> RUN[跑历史 Case 回归]
  RUN --> D{分数低于基线<br/>阈值?}
  D -- 否 --> OK[放行]
  D -- 是 --> BLOCK[阻止上线 + 归因报告]
```

**落地要点**（对齐美团 §3.2.5 的"准入准出门禁 + 回归机制"）：
- 最小 CI：`--compare` diff 基线，相对下降 > 5% 即 fail。
- 已用 git 保留的 JSONL 历史运行就是现成基线。
- 报告与归因：门禁失败时指出问题发生在规划 / 检索 / 工具 / 还是 Skill。

### 4.6 P2：效率层与风险层补全

| 层 | 指标 | 数据来源 |
| --- | --- | --- |
| 效率层 | 工具调用次数、规划稳定性（反复试错检测） | 审计事件（`security.md §3`） |
| 风险层 | 证据强度真实性、引用失效率、推断冒充实锤 | 溯源链 + `takeaways[].strength` |

---

## 5. 落地路线图

```mermaid
gantt
  title 研小报评估体系改进路线图
  dateFormat  YYYY-MM-DD
  axisFormat  %m-%d
  section P0 校准与过程层
  人机对齐 + 二元化 Rubric      :a1, 2026-12-15, 7d
  补齐溯源链/上下文快照观测     :a2, 2026-12-15, 10d
  过程层四指标落地             :a3, after a2, 7d
  section P1 飞轮与门禁
  Bad/Good Case 台账            :b1, after a1, 5d
  回归门禁 + CI                 :b2, after a3, 5d
  section P2 补全
  效率层/风险层指标             :c1, after b1, 7d
```

> 注：日期为建议排期，非硬性；依赖关系已用 `after` 标注。

---

## 6. 风险与取舍

| 取舍点 | 说明 |
| --- | --- |
| **先校准还是先补过程层** | 二者可并行，但过程层依赖观测补齐，链更长；人机对齐可立即启动、见效快 |
| **观测补全的成本** | 审计事件/上下文快照是全链路改造，需在"过程评估"收益与改造量之间权衡，可先只补溯源链 |
| **个人产品的"搭桥"** | 无 DAU 业务指标，桥梁指标可弱化为"用户信任/信息密度"的定性对齐，不必强套 |
| **复杂指标陷阱** | 美团 §2.4 警示：别一上来设计复杂精妙指标体系，先让飞轮转起来，指标随 Case 生长 |

---

## 7. 行动清单（可执行）

1. **人机对齐**：抽 20~30 份报告，对 `unsupported_claim` / `subtopic_coverage` / `hallucination` 做背靠背标注，产出 Rubric 定义 + 一致率报告 → 新增 `evals/rubrics/`。
2. **溯源链落地**：实现 `observability.md §2` 四要素溯源链（Agent / 上下文 / 来源 / 强度）。
3. **过程层四指标**：从状态实体派生覆盖度、证据强度分布、溯源完整性、无静默缺口 → 扩展 `evals/quality_eval/metrics.py`。
4. **Bad/Good Case 台账**：新增 `evals/datasets/cases.jsonl`，接入 benchmark。
5. **回归门禁**：加最小 CI，`--compare` 相对下降 > 5% 阻断上线。

> 本报告为评估体系改进方案，具体实现需分步落地；如需，我可先写第 1 项（人机对齐标注脚本）或第 3 项（过程层指标实现）的代码。
