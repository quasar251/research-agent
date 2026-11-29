"""多智能体封装：depth=deep 时路由到 ChiefEditorAgent 编排。

multi_agents.main.run_research_task 返回 ResearchState（TypedDict），含：
  - report: str（最终 markdown 报告）
  - sources: List[str]（来源 URL 字符串列表）

进度捕获：multi_agents 的 stream_output(output_type, tag, content, websocket) 回调，
仅在 websocket 为 truthy 时触发，故传入假 websocket 占位以激活流式回调。
tag 映射到前端阶段名（映射逻辑由调用方传入的 emit 处理）。
"""
import os
from typing import Any, Awaitable, Callable, Optional

# on_stage 回调签名：async (stage_name: Optional[str]) -> None
StageCallback = Callable[[Optional[str]], Awaitable[None]]

# multi_agents（deep）的 tag → 前端阶段
TAG_TO_STAGE = {
    "initial_research": "collect",
    "depth_research": "collect",
    "fact_checking": "synthesize",
    "publishing": "synthesize",
    "visualizing": "synthesize",
}


async def run_multi_agent_report(
    query: str,
    on_stage: Optional[StageCallback] = None,
) -> tuple[str, list[dict[str, Any]], float]:
    """运行 multi_agents 生成报告。

    Returns:
        (markdown_report, sources_list, costs)
    """
    from multi_agents.main import run_research_task

    # multi_agents/main.py 的 load_dotenv() 会把旧后端的 EMBEDDING_PROVIDER=siliconflow
    # 从 .env 重新加载回环境变量，导致 Researcher Config 报 "Embedding provider not found"。
    # 这里在调用前再次清除，确保走 EMBEDDING 路径。
    os.environ.pop("EMBEDDING_PROVIDER", None)

    class _FakeWebsocket:
        """truthy 占位对象，激活 multi_agents/researcher 的流式回调。
        实现常见 websocket 方法为 no-op，避免 researcher 内部调用时报错。"""

        async def send_json(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def send_text(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def send_bytes(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def receive_text(self, *args: Any, **kwargs: Any) -> str:
            return ""

        async def receive_json(self, *args: Any, **kwargs: Any) -> dict:
            return {}

        async def close(self, *args: Any, **kwargs: Any) -> None:
            pass

    async def stream(
        output_type: str,
        tag: str,
        content: Any,
        websocket: Any = None,
    ) -> None:
        if on_stage:
            await on_stage(TAG_TO_STAGE.get(tag))

    research_report = await run_research_task(
        query=query,
        websocket=_FakeWebsocket(),
        stream_output=stream,
    )

    output = ""
    input_text = ""
    sources: list[dict[str, Any]] = []
    costs = 0.0

    if isinstance(research_report, dict):
        output = research_report.get("report", "") or research_report.get("output", "")
        input_text = research_report.get("initial_research", "") or ""
        src_list = research_report.get("sources", []) or []
        for s in src_list:
            if isinstance(s, str):
                sources.append({"url": s, "title": s, "raw_url": s})
            elif isinstance(s, dict):
                sources.append(s)
        costs = float(research_report.get("costs", 0) or 0)

    return output, sources, costs, input_text
