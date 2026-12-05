---
name: industry-chart-builder
description: 按 Chart.js 4 行业调研图表模板库绘制数据图表，产出单文件 HTML。Use when the user asks to 绘制图表、画图、生成图表、报告配图、可视化数据、制作图表页、行业图表. Do not use for 架构图、流程图、UML、时序图等非数据类图示.
---

# 行业调研图表绘制

依据模板库 `assets/chart-templates.html` 生成图表。**模板文件是唯一代码源**——生成图表时先读取它，复制对应模板的完整 `new Chart(...)` 配置，再替换数据；不要凭记忆重写配置结构。

## 流程

1. 分析用户数据形态（时间序列 / 占比结构 / 多维对比 / 层级流失 / 排名 / 预测），按下表选模板。
2. 读取 `assets/chart-templates.html`，复制对应模板的 HTML 骨架（card 结构）+ JS 配置。
3. 只替换 labels、data、标题与单位说明；保持样式约定不变。
4. 输出为单文件 HTML（CDN 引 chart.js@4.4.1）；多图表用 `.grid` 两列布局；每个 card 带 `card-hd`（标题 + 用法说明）与 `card-ft`（复用说明）。

## 模板选择

| 数据形态 | 模板 | 图表类型 |
|---|---|---|
| 规模绝对值 + 增速/渗透率 | 01 市场规模与增速 | 柱线双轴（bar + line，双 yAxis） |
| 各细分占比随时间的此消彼长 | 02 市场结构演变 | 100% 堆叠柱状图（stacked，y 0-100%） |
| 玩家份额 × 增速 × 体量三维权衡 | 03 竞争格局 | 气泡图（x 份额，y 增速，r 营收） |
| 5–8 维度综合能力对比 | 05 能力雷达 | 雷达图（统一 0–100 评分） |
| 层级逐级流失 / TAM-SAM-SOM | 06 转化漏斗 | 纯 CSS 漏斗（宽 = 22 + sqrt(占比) × 78 %） |
| 从 A 到 B 的驱动因素拆解 | 07 增长归因 | 瀑布图（透明 base 堆叠 + 变化层） |
| 区域 / 渠道 / 客群 TopN 排名 | 09 区域分布 | 横向条形图（indexAxis y，≤10 类） |
| 历史实际 + 未来预测及区间 | 10 规模预测 | 折线（实线历史 + 虚线预测 + fill:+1 区间） |

## 样式约定（不得偏离）

- 配色 `C = ['#C44B3C','#2563EB','#D7A45C','#7C7C7C','#5B8DEF','#9B7FE8']`（砖红主色 + 蓝/金/灰辅助）；"其他/次要" 类目用 `#7C7C7C`。
- 字体 `Georgia / Noto Serif SC / Songti SC`（标题衬线）+ `PingFang SC / Microsoft YaHei`（正文），基准字号 12，轴文字 `#888`，网格线 `#E8E8E8`（虚线 `borderDash:[3,3]`），页面底 `#FAFAFA`，卡片底 `#F4F4F0`。
- `responsive:true, maintainAspectRatio:false`；`.chart-wrap` 固定高 300px；图例 `position:'bottom'`、usePointStyle。
- tooltip：深色圆角（`rgba(26,26,26,.92)`，cornerRadius 8），单位写在 label 回调里（如 ` 规模 ${c.raw} 亿元`）。
- 柱状图 `borderRadius:5`；折线 `tension:0.35`；预测线 `borderDash:[6,4]`；增速/趋势辅助线用深灰 `#374151`。

## 与本项目报告管线的关系

调研报告内的图表通过 chart-spec JSON + 前端 SVG 渲染，支持 7 类：trend / compare / share / timeline / radar / funnel / bubble（类型白名单在 `backend/stages/report_mapper.py` 的 `_CHART_TYPES`，渲染器在 `frontend/report.ts`，选型规则与示例在 `backend/report_spec.py` 的 CHART_RULES / CHART_SPEC_EXAMPLE——三者需保持同步）。**模板库中的瀑布图（07）暂不在报告管线支持范围内**，仅用于独立 HTML 图表页。给报告新增图表类型时改上述三处；独立 HTML 图表页则直接用本 skill 的模板输出完整 HTML。
