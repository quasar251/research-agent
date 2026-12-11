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
- 时间范围：调研须覆盖「过去 10 年 + 未来 5 年」，市场规模/增长类维度的子任务要显式检索近 10 年历史数据，并包含未来 5 年的预测/展望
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


def _feedback_block(feedback: str, prev_plan: Optional[dict[str, Any]] = None) -> str:
    """把用户反馈转成 prompt 段落（无反馈时返回空串）。

    关键：打回重做时把「上一版规划」一并回传，并明确只做增量修订，
    避免 LLM 从零重写、把局部意见（如「增加全球市场内容」）误放大成全局方向改写。
    """
    if not feedback or not feedback.strip():
        return ""
    block = ""
    prev_subtasks = []
    if isinstance(prev_plan, dict):
        prev_subtasks = [
            str(s).strip() for s in (prev_plan.get("subtasks") or []) if str(s).strip()
        ]
    if prev_subtasks:
        lines = "\n".join(f"{i}. {s}" for i, s in enumerate(prev_subtasks, start=1))
        block = (
            "\n上一版规划的子任务（这是基础版本，必须在此基础上修订）：\n"
            f"{lines}\n"
            "修订规则：\n"
            "- 这是「局部修订」而非「从零重写」：未提及的部分保持原样，不要改写方向；\n"
            "- 仅针对用户意见做最小必要改动：能新增就新增、能补充就补充，"
            "不要因此推翻或改写其它不相关的子任务；\n"
            "- 若用户要求「增加某方面内容」，只新增覆盖该方面的子任务，其余任务原样保留；\n"
            "- 若用户要求「增加/删除几个任务」，请直接调整子任务个数并明确列出变化，"
            "不要以「任务数量是固定的」为由拒绝或忽略该指令；\n"
            "- 仅在用户明确要求替换/删除时才移除对应任务。\n"
        )
    if feedback.strip():
        block += (
            "\n用户对上一版内容的修改意见（请据此做最小必要调整）：\n"
            f"{feedback.strip()}\n"
        )
    return block


# 简版（simple）固定 3 个子任务；深度（deep）固定 6 个子任务
SIMPLE_SUBTASK_COUNT = 3
DEEP_SUBTASK_COUNT = 6


def _wants_more_subtasks(feedback: str) -> bool:
    """用户反馈是否明确要求调整子任务数量（如「增加一个任务」「多拆两条」）。

    数量属于可被用户覆盖的软约束：一旦命中，就不再把「正好 N 个」写死进 prompt，
    也不再硬截断——否则用户「增加一个任务」的指令会被默认规则否决。
    """
    if not feedback:
        return False
    import re

    # 明确的总数诉求（「要 5 个子任务」「拆成 4 个」）同样属于数量调整
    if re.search(r"\d+\s*个(?:子)?任务", feedback):
        return True
    for m in re.finditer(
        r"(增加|添加|新增|加|多|再|拆|扩充|拓展|删除|删掉|去掉|减少|合并)[^。；\n]{0,8}"
        r"(一个|一条|一项|两个|一条|1|2|3|4|5|6|7|8|个|条|项|任务|子任务)",
        feedback,
    ):
        return True
    return False


def _target_subtask_count(depth: str, feedback: str = "") -> int:
    """推算用户期望的子任务数量（仅用于「用户要求增删」场景的下限保障）。

    - 用户说「增加一个任务」→ 基础数 + 1
    - 用户直接说「要 5 个子任务」→ 取 5
    解析失败时退回基础数 + 1（对应最常见的「再加一条」诉求）。
    """
    base = SIMPLE_SUBTASK_COUNT if depth == "simple" else DEEP_SUBTASK_COUNT
    if not feedback:
        return base
    import re

    CN_NUM = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8}

    # 1) 明确的总数诉求：「要 5 个子任务」「拆成 4 个」
    m = re.search(r"(\d+)\s*个(?:子)?任务", feedback)
    if m:
        return max(1, int(m.group(1)))
    # 2) 减量诉求：「减少一个任务」「去掉两条」→ 基础数 - N（下限 1）
    m = re.search(
        r"(?:减少|删掉|删除|去掉|合并)\s*([一二两三四五六七八1-8])\s*(?:个|条|项)?",
        feedback,
    )
    if m:
        dec_raw = m.group(1)
        dec = int(dec_raw) if dec_raw.isdigit() else CN_NUM.get(dec_raw, 1)
        return max(1, base - dec)
    # 3) 「增加/再拆 N 条」→ 基础数 + N
    m = re.search(
        r"(?:增加|添加|新增|再加|再拆|多拆|扩充|拓展)\s*"
        r"([一二两三四五六七八1-8])\s*(?:个|条|项)?",
        feedback,
    )
    if m:
        inc_raw = m.group(1)
        inc = int(inc_raw) if inc_raw.isdigit() else CN_NUM.get(inc_raw, 1)
        return base + max(1, inc)
    # 3) 兜底：默认理解为「多一条」
    return base + 1


def _subtask_limit(depth: str, feedback: str = "") -> int:
    """按调研深度返回子任务数量上限。

    用户明确要求增删子任务时放宽上限（不再把数量钉死），交由 LLM 按意见调整。
    """
    base = SIMPLE_SUBTASK_COUNT if depth == "simple" else DEEP_SUBTASK_COUNT
    if _wants_more_subtasks(feedback):
        # 上限与「用户期望数量」对齐，且留 3 条余量，既容纳新增又防止失控膨胀
        return max(_target_subtask_count(depth, feedback), base + 3)
    return base


def _subtasks_rule(depth: str, feedback: str = "") -> str:
    """按调研深度给出子任务数量的规则（写进 prompt）。

    用户明确要求增删子任务时，数量规则让位于用户意见（先服从反馈，再谈默认值）。
    """
    if _wants_more_subtasks(feedback):
        base = SIMPLE_SUBTASK_COUNT if depth == "simple" else DEEP_SUBTASK_COUNT
        return (
            f"默认 {base} 个子任务，但**用户意见优先**：请严格按用户要求增减子任务个数"
            "（例如用户要求「增加一个任务」，就在保留原有覆盖维度的前提下列出 "
            f"{base + 1} 个子任务，不要因为默认数量而拒绝增删）；"
            "每个都必须是可以直接拿去检索的具体问题"
        )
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
    prev_plan: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """生成调研规划。

    depth=simple（简版）：固定 3 个子任务，与三段式轻量管线对齐；
    depth=deep（深度）：固定 6 个子任务。
    memory_block：历史调研记忆摘要（增量续研时注入，提示聚焦增量、跳过已完结维度）。
    prev_plan：打回重做时的上一版规划；据此做增量修订，避免局部意见被放大成全局重写。

    Returns:
        {"dims": [...], "subtasks": [...], "deliverables": [...]}
        LLM 失败时返回空 dict（调用方回退到默认维度）。
    """
    content = await _ask(
        PLAN_PROMPT.format(
            query=query,
            feedback_block=_feedback_block(feedback, prev_plan),
            memory_block=(
                f"\n{memory_block.strip()}\n"
                "请在规划时聚焦尚未覆盖的增量问题，已定稿的维度不要重复拆分子任务。\n"
                if memory_block and memory_block.strip() else ""
            ),
            subtasks_rule=_subtasks_rule(depth, feedback),
        ),
        PLAN_SYSTEM_PROMPT,
        cfg,
    )
    data = _parse_json(content)

    dims = [str(d).strip() for d in (data.get("dims") or []) if str(d).strip()]
    subtasks = [str(s).strip() for s in (data.get("subtasks") or []) if str(s).strip()]
    deliverables = [str(d).strip() for d in (data.get("deliverables") or []) if str(d).strip()]

    # 简版只保留 3 个、深度只保留 6 个子任务（LLM 偶尔给多也裁掉），保证管线步骤固定；
    # 但用户显式要求增删子任务时上限放宽，避免「增加一个任务」被硬截断吞掉。
    limit = _subtask_limit(depth, feedback)
    if len(subtasks) > limit:
        subtasks = subtasks[:limit]
    # 下限保障：用户要求「增加一个任务」而模型仍只返回原数量时，不静默吞掉指令。
    # 追加一条明确标注的补充检索任务，补齐到目标数量（不复用旧任务，避免变成重复项）。
    # 仅在「增量」诉求时补齐；减量诉求不补（否则会把用户删掉的任务又塞回来）。
    base = SIMPLE_SUBTASK_COUNT if depth == "simple" else DEEP_SUBTASK_COUNT
    if _wants_more_subtasks(feedback) and _target_subtask_count(depth, feedback) > base:
        target = _target_subtask_count(depth, feedback)
        while len(subtasks) < target:
            subtasks.append(
                f"{query}还有哪些被上一版规划遗漏、但值得单独检索的补充维度"
                f"（补充项 {len(subtasks) + 1}）？"
            )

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
        # 简报：严格锁定章节数（不多不少），禁止拆章膨胀，也不允许漏章
        count_hint = (
            f"本次为简版报告，必须恰好输出 {spec_count} 个章节（不多不少）："
            f"以下列 {spec_count} 个规范章节为骨架，逐一对应输出；"
            "不得拆分单个章节凑数，也不得遗漏任何规范章节；"
            "若某规范章节素材较少，也保留该章节并据实简述为「信息不足」，"
            "不得因合并而减少章节数"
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
    # 简报兜底：模型若漏章（少于规范章节数），按规范章节「语义归位」补齐缺失项，
    # 保证最终恰好 spec_count 章且顺序与规范骨架一致——避免出现「改了但仍不是 7 章」
    # 或「按位次错补导致重复章节（如两个信息来源、丢失风险与机会）」。
    if not is_deep and spec_count and len(sections) < spec_count:
        from backend.report_spec import match_chapters

        specs = chapters_for_depth(depth)
        matched = match_chapters(sections, depth=depth).get("matched", {})
        # 按规范章节顺序重建：已匹配到实际标题的用实际标题，缺失的补规范标题
        rebuilt: list[str] = []
        for spec in specs:
            title = matched.get(spec.key)
            if title:
                rebuilt.append(title)
            else:
                rebuilt.append(spec.title_brief or spec.title)
        # 未被语义匹配到的「多余实际章节」追加在末尾（通常是模型细化出的有效子主题），
        # 再整体截断到 spec_count，保证既补齐缺失、又控制总量。
        extra_actual = [s for s in sections if s not in rebuilt]
        rebuilt.extend(extra_actual)
        sections = rebuilt[:spec_count]
    return sections