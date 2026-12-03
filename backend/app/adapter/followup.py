"""基于已完成调研的追问：用报告正文 + 检索 context 作为证据回答用户问题。

与 demo 模式的模板回复不同，这里调用真实 LLM；失败时返回 None，
由 API 层给出明确的降级提示（不再伪装成真实回答）。
"""
import os
import re
from typing import Any, AsyncIterator, Optional

from .researcher import get_cfg, load_context

# 注意：researcher.utils.llm 是重依赖（langchain / pandas，import 约 2~3s），
# 模块级导入会拖慢后端启动（端口监听）。真正调用 LLM 时再懒加载。

SYSTEM_PROMPT = (
    "你是行业研究助手「研小报」，正在回答用户对一份已完成调研报告的追问。\n"
    "要求：\n"
    "- 只依据下面提供的「调研报告」与「原始检索材料」作答，不要编造材料里没有的事实或数字；\n"
    "- 回答聚焦用户问题本身，先给结论，再给依据；材料里没有相关信息时明确说明「报告中未涉及」；\n"
    "- 涉及来源时标注机构名或来源标题（方括号角标 [n] 可用）；\n"
    "- 用简体中文，控制在 400 字以内，条理清晰（可用 1. 2. 3. 分点）。"
)


def _strip_html(text: str) -> str:
    """把报告段落里的 HTML 转成纯文本（保留基本换行与角标）。"""
    text = re.sub(r"<br\s*/?>|</p>|</li>|</h\d>", "\n", text or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = (
        text.replace("&nbsp;", " ").replace("&amp;", "&")
        .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    )
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def build_evidence(report: Optional[dict[str, Any]], context: str, limit: int = 12000) -> str:
    """从报告 + 检索材料拼出证据文本（控制长度，避免超出模型上下文）。"""
    report = report if isinstance(report, dict) else {}
    parts: list[str] = []
    topic = report.get("topic") or ""
    if topic:
        parts.append(f"调研主题：{topic}")

    summary = _strip_html(str(report.get("summary") or ""))
    if summary:
        parts.append(f"报告摘要：{summary}")

    takeaways = report.get("takeaways") or []
    if isinstance(takeaways, list) and takeaways:
        lines = []
        for t in takeaways[:8]:
            if isinstance(t, dict):
                text = _strip_html(str(t.get("text") or ""))
                if text:
                    lines.append(f"- {text}")
        if lines:
            parts.append("核心结论：\n" + "\n".join(lines))

    section_lines: list[str] = []
    for s in report.get("sections") or []:
        if not isinstance(s, dict):
            continue
        heading = str(s.get("heading") or "").strip()
        body = "\n".join(_strip_html(p) for p in (s.get("paragraphs") or []) if isinstance(p, str))
        bullets = " ".join(str(b) for b in (s.get("bullets") or []) if isinstance(b, str))
        chunk = (f"## {heading}\n" if heading else "") + "\n".join(x for x in (body, bullets) if x)
        if chunk.strip():
            section_lines.append(chunk.strip())
    if section_lines:
        parts.append("报告正文：\n" + "\n\n".join(section_lines))

    citations = report.get("citations") or []
    if isinstance(citations, list) and citations:
        cites = []
        for i, c in enumerate(citations[:20], start=1):
            if not isinstance(c, dict):
                continue
            title = str(c.get("title") or c.get("source") or "").strip()
            if title:
                cites.append(f"[{i}] {title}")
        if cites:
            parts.append("引用来源：\n" + "\n".join(cites))

    if context and isinstance(context, str):
        # context 块形如 Source:/Title:/Content:，按 token 预算截断
        ctx = context.strip()
        if len(ctx) > 6000:
            ctx = ctx[:6000] + "\n…（原始材料已截断）"
        parts.append("原始检索材料（节选）：\n" + ctx)

    evidence = "\n\n".join(parts)
    if len(evidence) > limit:
        evidence = evidence[:limit] + "\n…（证据已截断）"
    return evidence


def _followup_messages(
    question: str, run: dict[str, Any], history_context: str = ""
) -> Optional[list[dict[str, str]]]:
    """构造追问的 LLM messages；没有证据材料时返回 None。"""
    report = run.get("report") or {}
    if not isinstance(report, dict):
        report = {}
    context = load_context(str(run.get("run_id") or ""))
    evidence = build_evidence(report, context)
    if not evidence.strip():
        return None
    history_block = ""
    if history_context and isinstance(history_context, str):
        history_block = (
            f"此前的相关问答（用户希望在此基础上继续追问）：\n{history_context[:1500]}\n\n"
        )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"下面是本次调研的证据材料：\n\n{evidence}\n\n{history_block}用户追问：{question}",
        },
    ]


async def answer_followup(
    question: str, run: dict[str, Any], history_context: str = ""
) -> Optional[str]:
    """基于 run 的 report + context 回答追问（非流式，兼容旧调用）；失败返回 None。"""
    # 懒加载 LLM 依赖（避免后端启动时导入重模块）
    from researcher.utils.llm import create_chat_completion

    messages = _followup_messages(question, run, history_context)
    if not messages:
        return None

    cfg = get_cfg()
    try:
        return await create_chat_completion(
            model=cfg.fast_llm_model,
            messages=messages,
            temperature=0.3,
            llm_provider=cfg.fast_llm_provider,
            stream=False,
            websocket=None,
            max_tokens=min(1200, getattr(cfg, "fast_token_limit", 2000) or 2000),
            llm_kwargs=cfg.llm_kwargs,
        )
    except Exception:
        return None


async def stream_followup(
    question: str, run: dict[str, Any], history_context: str = ""
) -> AsyncIterator[str]:
    """基于 run 的 report + context 流式生成追问回答，逐块 yield 文本。"""
    # 懒加载 LLM 依赖（避免后端启动时导入重模块）
    from researcher.utils.llm import get_llm

    messages = _followup_messages(question, run, history_context)
    if not messages:
        yield "追问失败：本次调研没有可用的报告或检索材料。"
        return

    cfg = get_cfg()
    kwargs: dict[str, Any] = {
        "model": cfg.fast_llm_model,
        "temperature": 0.3,
        "max_tokens": min(1200, getattr(cfg, "fast_token_limit", 2000) or 2000),
    }
    if cfg.llm_kwargs:
        kwargs.update(cfg.llm_kwargs)
    if cfg.fast_llm_provider == "openai":
        base = os.environ.get("OPENAI_BASE_URL")
        if base:
            kwargs["openai_api_base"] = base

    try:
        provider = get_llm(cfg.fast_llm_provider, **kwargs)
        async for chunk in provider.llm.astream(messages):
            content = getattr(chunk, "content", None)
            if content:
                yield content
    except Exception as exc:
        yield f"\n追问失败：LLM 调用异常（{exc}）。"
