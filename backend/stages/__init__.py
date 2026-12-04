"""阶段编排层：把 researcher 的研究能力编排成前端契约（阶段 / HITL / 事件）。

模块职责：
  runner.py          四级流水线编排（plan → research → outline → report）+ context 存取
  planner.py         LLM 生成调研规划 / 报告大纲
  quality_guards.py  来源分级 / 引用校验 / 数值主张核验
  report_mapper.py   markdown → 前端 RealReport（章节 / 引用 / 图表 / 结构体检）
  reviewer.py        报告审查（机械层 + LLM 语义层），fatal 触发自动返工
  followup.py        追问：证据拼装 + LLM 回答（流式 / 非流式）
  stage_splitter.py  阶段数据 → 前端 StageData
  event_emitter.py   SSE 事件行格式化
"""
