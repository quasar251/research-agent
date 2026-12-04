"""规划与大纲生成：调用 LLM 生成调研规划（阶段一）与报告大纲（阶段二后）。

两级 HITL 的内容来源：
  - 调研规划：阶段一，用户审核研究方向与子任务
  - 报告大纲：检索完成后，用户审核章节结构

均以 JSON 输出，便于结构化展示与后续注入 researcher。
"""
import json
from typing import Any, Optional

# 注意：backend.utils.llm 会连带加载 langchain / pandas 等重依赖（import 约 2~3s），
# 放在模块级会让后端启动（端口监听）被拖慢。改为在真正调用 LLM 时再懒加载。

PLAN_SYSTEM_PROMPT = (
    "你是资深行业研究员，擅长把一个宽泛的调研主题拆解成清晰、可执行的研究计划。"
)

OUTLINE_SYSTEM_PROMPT = (
    "你是资深报告架构师，擅长根据研究素材设计信息密度高、逻辑递进的章节大纲。"
)

PLAN_PROMPT = """为以下调研主题制定一份研究规划。

调研主题：{query}
{feedback_block}{memory_block}
请仅输出 JSON（不要 markdown 代码块），结构如下：
{{
  "dims": ["研究维度1", "研究维度2"],
  "subtasks": ["子任务1：可直接检索的具体问题", "子任务2：..."],
  "deliverables": ["拟产出1", "拟产出2"]
}}

要求：
- dims：3-5 个研究维度（如"市场规模与增长""竞争格局""技术趋势""风险与机会"）
- subtasks：{subtasks_rule}
- deliverables：2-4 项本次调研能交付的内容
- 全部使用中文"""

OUTLINE_PROMPT = """基于以下研究素材，为调研报告设计章节大纲。

调研主题：{query}
{feedback_block}
研究素材（节选）：
{context}
{outline_block}

请仅输出 JSON（不要 markdown 代码块），结构如下：
{{"sections": ["章节标题1", "章节标题2"]}}

要求：
- {count_hint}
- 章节标题要是具体的研究主题，不要"引言""背景""结论"这类空泛标题
- 章节顺序体现逻辑递进（如先规模后结构、先现状后趋势）
- 全部使用中文"""


def _parse_json(text: str) -> dict[str, Any]:
    """从 LLM 输出中解析 JSON（容忍代码块包裹 / 轻微格式错误）。"""
    if not text:
        return {}
    raw = text.strip()
    # 去掉 ```json ... ``` 包裹
    if raw.startswith("```"):
        raw = raw.split("```")[1] if "```" in raw[3:] else raw[3:]
        raw = raw.strip()
        if raw.lower().startswith("json"):
            raw = raw[4:].strip()
    try:
        data = json.loads(raw)
    except Exception:
        try:
            import json_repair

            data = json_repair.loads(raw)
        except Exception:
            return {}
    return data if isinstance(data, dict) else {}


async def _ask(prompt: str, system: str, cfg: Any) -> str:
    """调用 LLM 获取文本回复（非流式）。"""
    # 懒加载 LLM 依赖（避免后端启动时导入重模块）
    from backend.utils.llm import create_chat_completion

    try:
        content = await create_chat_completion(
            model=cfg.fast_llm_model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            temperature=0.3,
            llm_provider=cfg.fast_llm_provider,
            stream=False,
            websocket=None,
            max_tokens=cfg.fast_token_limit,
            llm_kwargs=cfg.llm_kwargs,
        )
        return content or ""
    except Exception:
        return ""


def _feedback_block(feedback: str) -> str:
    """把用户反馈转成 prompt 段落（无反馈时返回空串）。"""
    if not feedback or not feedback.strip():
        return ""
    return (
        "\n用户对上一版内容的修改意见（请据此调整）：\n"
        f"{feedback.strip()}\n"
    )


# 简版（simple）固定 3 个子任务；深度（deep）固定 6 个子任务
SIMPLE_SUBTASK_COUNT = 3
DEEP_SUBTASK_COUNT = 6


def _subtask_limit(depth: str) -> int:
    """按调研深度返回子任务数量上限。"""
    return SIMPLE_SUBTASK_COUNT if depth == "simple" else DEEP_SUBTASK_COUNT


def _subtasks_rule(depth: str) -> str:
    """按调研深度给出子任务数量的规则（写进 prompt）。"""
    if depth == "simple":
        return (
            f"正好 {SIMPLE_SUBTASK_COUNT} 个子任务（不要多也不要少），"
            "分别覆盖：① 市场规模与增长现状 ② 竞争格局与主要玩家 ③ 核心结论、风险与机会；"
            "每个都必须是可以直接拿去检索的具体问题"
        )
    return (
        f"正好 {DEEP_SUBTASK_COUNT} 个子任务（不要多也不要少），"
        "按主题复杂度拆成 6 个互相不重叠、能独立检索出实质内容的具体问题，"
        "覆盖市场规模与增长、竞争格局与份额、产业链结构、技术路线与瓶颈、"
        "政策与监管环境、风险与机会"
    )


async def generate_plan(
    query: str,
    cfg: Any,
    feedback: str = "",
    depth: str = "deep",
    memory_block: str = "",
) -> dict[str, Any]:
    """生成调研规划。

    depth=simple（简版）：固定 3 个子任务，与三段式轻量管线对齐；
    depth=deep（深度）：固定 6 个子任务。
    memory_block：历史调研记忆摘要（增量续研时注入，提示聚焦增量、跳过已完结维度）。

    Returns:
        {"dims": [...], "subtasks": [...], "deliverables": [...]}
        LLM 失败时返回空 dict（调用方回退到默认维度）。
    """
    content = await _ask(
        PLAN_PROMPT.format(
            query=query,
            feedback_block=_feedback_block(feedback),
            memory_block=(
                f"\n{memory_block.strip()}\n"
                "请在规划时聚焦尚未覆盖的增量问题，已定稿的维度不要重复拆分子任务。\n"
                if memory_block and memory_block.strip() else ""
            ),
            subtasks_rule=_subtasks_rule(depth),
        ),
        PLAN_SYSTEM_PROMPT,
        cfg,
    )
    data = _parse_json(content)

    dims = [str(d).strip() for d in (data.get("dims") or []) if str(d).strip()]
    subtasks = [str(s).strip() for s in (data.get("subtasks") or []) if str(s).strip()]
    deliverables = [str(d).strip() for d in (data.get("deliverables") or []) if str(d).strip()]

    # 简版只保留 3 个、深度只保留 6 个子任务（LLM 偶尔给多也裁掉），保证管线步骤固定
    limit = _subtask_limit(depth)
    if len(subtasks) > limit:
        subtasks = subtasks[:limit]

    return {"dims": dims, "subtasks": subtasks, "deliverables": deliverables}


async def generate_outline(
    query: str, context: Any, cfg: Any, feedback: str = "", depth: str = "deep"
) -> list[str]:
    """根据研究素材生成报告大纲（章节标题列表）。

    章节骨架来自单一真源 backend/report_spec.py。
    """
    from backend.report_spec import chapters_for_depth, outline_prompt_block

    ctx = context if isinstance(context, str) else "\n".join(str(c) for c in (context or []))
    spec_count = len(chapters_for_depth(depth))
    is_deep = (depth or "deep").lower() == "deep"
    if is_deep:
        count_hint = (
            f"参考下列 {spec_count} 个规范章节设计大纲，实际章节数按研究素材丰富度弹性决定："
            "素材充分可拆分细化为更多章节，素材单薄可合并相邻章节，"
            "但执行摘要、核心结论、信息来源等必需章节不得缺失"
        )
    else:
        # 简报：严格收敛章节数，禁止为求详尽而拆章膨胀（否则会出现十几节的「简版」）。
        count_hint = (
            f"本次为简版报告，严格控制章节总数：以下列 {spec_count} 个规范章节为准，"
            f"最终章节数不得超过 {spec_count} 节；不要把单个章节拆分成多个小节凑数，"
            "素材不足时合并相邻章节而非增章；"
            "执行摘要、核心结论、信息来源等必需章节不得缺失"
        )
    content = await _ask(
        OUTLINE_PROMPT.format(
            query=query,
            context=ctx[:8000],
            feedback_block=_feedback_block(feedback),
            outline_block=outline_prompt_block(depth=depth),
            count_hint=count_hint,
        ),
        OUTLINE_SYSTEM_PROMPT,
        cfg,
    )
    data = _parse_json(content)
    sections = [str(s).strip() for s in (data.get("sections") or []) if str(s).strip()]
    # 简报兜底：模型若不听话仍超量，硬截断到规范章节数，确保章节数受控。
    if not is_deep and spec_count and len(sections) > spec_count:
        sections = sections[:spec_count]
    return sections