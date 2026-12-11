"""阶段编排核心：四级流水线（两级 HITL）。

流程：
  阶段 1 plan    LLM 生成调研规划        → HITL 审核（approval: plan）
  阶段 2 research 按审核后的子任务检索     → 保存 context
  阶段 3 outline LLM 根据素材生成报告大纲  → HITL 审核（approval: outline）
  阶段 4 report  按审核后的大纲撰写完整报告 → done

depth=deep 与 depth=simple 都走同一套四级流水线（区别只在子任务数量与检索深度）。

进度映射（后端步骤 → 前端阶段名）：
  researcher step "conducting_research" → collect
  researcher step "writing_report"      → synthesize
"""
import asyncio
import os
import time
from typing import Any, Awaitable, Callable, Optional

from ..config.settings import USD_TO_CNY
from ..storage.runs import get_store_optional
from .planner import generate_outline, generate_plan
from .report_mapper import markdown_to_real_report
from .stage_splitter import DEFAULT_DIMS

# 注意：researcher 主包会连带加载 langchain / pandas 等重依赖（import 约 2~3s），
# 模块级导入会拖慢后端启动（端口监听）。真正检索 / 写报告时再懒加载。
# tiktoken 同样改为懒加载（只在需要算 token 时导入）。

# tiktoken 编码器（懒加载，避免 import 时下载词表）
_encoding: Any = None


def _get_encoding() -> Any:
    global _encoding
    if _encoding is None:
        import tiktoken

        _encoding = tiktoken.get_encoding("cl100k_base")
    return _encoding


# 研究上下文（检索素材）：存 SQLite 的 contexts 表
# 旧的 data/contexts/{run_id}.md 仅作迁移前的兜底读取
CONTEXT_DIR = "data/contexts"


def _context_path(run_id: str) -> str:
    return os.path.join(CONTEXT_DIR, f"{run_id}.md")


def save_context(run_id: str, context: str) -> None:
    """保存研究上下文，供断点续跑 / 大纲生成复用（写入 SQLite contexts 表）。"""
    if not context or not run_id:
        return
    store = get_store_optional()
    if store is not None:
        store.set_context(run_id, context)
        return
    # 未初始化存储（离线脚本 / 单测）：回退到旧文件
    try:
        os.makedirs(CONTEXT_DIR, exist_ok=True)
        with open(_context_path(run_id), "w", encoding="utf-8") as f:
            f.write(context)
    except OSError:
        pass


def load_context(run_id: str) -> str:
    """读取已保存的研究上下文（不存在返回空串）。"""
    if not run_id:
        return ""
    store = get_store_optional()
    if store is not None:
        content = store.get_context(run_id)
        if content:
            return content
    # 回退：迁移前遗留的 md 文件
    path = _context_path(run_id)
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


# on_progress 回调签名：async (stage_name: str) -> None
ProgressCallback = Callable[[str], Awaitable[None]]
# 检索中实时里程碑回调：async (detail: dict) -> None（detail 如子任务开始/完成）
ProgressDetailCallback = Callable[[dict[str, Any]], Awaitable[None]]

# researcher（simple）的 step → 前端阶段
STEP_TO_STAGE = {
    "conducting_research": "collect",
    "writing_report": "synthesize",
}


class ResearchProgressHandler:
    """researcher 核心库的 log_handler，把研究步骤映射到前端阶段。

    实现 researcher 期望的接口：on_research_step / on_tool_start / on_agent_action。
    """

    def __init__(
        self,
        emit: Callable[[Optional[str]], Awaitable[None]],
        emit_progress: Optional[ProgressDetailCallback] = None,
    ):
        self._emit = emit
        self._emit_progress = emit_progress

    async def on_research_step(self, *args: Any, **kwargs: Any) -> None:
        # researcher 调用：on_research_step(step, details)
        step = args[0] if args else kwargs.get("step", "")
        await self._emit(STEP_TO_STAGE.get(step))

    async def on_tool_start(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def on_agent_action(self, *args: Any, **kwargs: Any) -> None:
        # researcher 调用方式存在重复传参（action 位置参数 + **kwargs 含 action），用 *args 容忍
        if not self._emit_progress:
            return
        action = args[0] if args else kwargs.get("action", "")
        # 只转发检索子任务里程碑；其他 action 忽略，避免噪声
        if action not in ("subquery_start", "subquery_done"):
            return
        details = kwargs.get("details") or {}
        await self._emit_progress(
            {
                "kind": action,
                "query": details.get("query", ""),
                "has_content": details.get("has_content"),
                "summary": details.get("summary", ""),
                "source_count": details.get("source_count", 0),
                "sources": details.get("sources") or [],
            }
        )


class StageTimer:
    """记录各阶段真实耗时。"""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = {}
        self._started: dict[str, float] = {}
        self._order: list[str] = []

    @staticmethod
    def _span(started: float) -> float:
        """用单调时钟的「秒」口径计算耗时（不受系统时间调整影响，精确到 0.1s）。"""
        return round(time.monotonic() - started, 1)

    def _start(self, stage: str, now: float) -> None:
        """启动某阶段计时（内部使用绝对时间，便于多线程批为同一时钟点）。"""
        self._started[stage] = now
        if stage not in self._order:
            self._order.append(stage)

    async def emit(self, stage: Optional[str]) -> None:
        """记录一次阶段切换（同一阶段只记一次）。"""
        if not stage or stage in self._started:
            return
        now = time.monotonic()
        if self._order:
            prev = self._order[-1]
            self.seconds[prev] = self._span(self._started[prev])
        self._start(stage, now)

    def ensure_started(self, stage: str, now: float) -> None:
        """在指定时钟点启动某阶段（多 Agent 并行时统一用同一开始时刻，保证且不重复）。"""
        if stage and stage not in self._started:
            self._start(stage, now)

    def close(self) -> dict[str, float]:
        """结算最后一个阶段耗时。"""
        if self._order:
            last = self._order[-1]
            self.seconds[last] = self._span(self._started[last])
        return dict(self.seconds)

    def elapsed(self) -> float:
        """当前累计耗时（含正在运行的阶段），供实时进度 / 阶段耗时上报使用。"""
        secs = dict(self.seconds)
        if self._order:
            last = self._order[-1]
            secs[last] = self._span(self._started[last])
        return round(sum(secs.values()), 1)


def get_cfg() -> Any:
    """researcher 的配置对象（含 LLM / embedding 配置）。"""
    from backend.config.config import Config

    return Config()


# 规划失败时的兜底（保证流程不中断）：深度 6 条，简版取前 3 条
_FALLBACK_SUBTASKS = [
    "该行业的市场规模与增长趋势如何？",
    "主要参与者有哪些，竞争格局如何演变？",
    "核心技术路线与关键瓶颈是什么？",
    "当前面临的主要风险与机会是什么？",
    "产业链上下游结构与各环节议价能力如何？",
    "相关政策与监管环境如何变化，有哪些典型案例？",
]

# 简版固定 3 个子任务（与三段式轻量管线对齐）
_SIMPLE_FALLBACK_SUBTASKS = _FALLBACK_SUBTASKS[:3]


async def run_stage_plan(
    query: str,
    model: str = "",
    feedback: str = "",
    depth: str = "deep",
    memory_block: str = "",
    prev_plan: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """阶段 1：LLM 生成调研规划（供用户审核）。

    feedback 为用户打回时填写的修改意见，重试时据此重新生成。
    depth=simple（简版）固定 3 个子任务；depth=deep（深度）固定 6 个。
    memory_block 为历史调研记忆摘要（增量续研时注入，提示跳过已完结维度）。
    prev_plan 为上一版规划；打回重做时作为增量修订的基础，避免局部意见被放大成全局重写。
    Returns:
        {"dims": [...], "subtasks": [...], "deliverables": [...]}
    """
    try:
        plan = await generate_plan(
            query,
            get_cfg(),
            feedback=feedback,
            depth=depth,
            memory_block=memory_block,
            prev_plan=prev_plan,
        )
    except Exception:
        plan = {}

    if not plan.get("subtasks"):
        plan = {
            "dims": list(DEFAULT_DIMS),
            "subtasks": list(
                _SIMPLE_FALLBACK_SUBTASKS if depth == "simple" else _FALLBACK_SUBTASKS
            ),
            "deliverables": ["行业概述与关键数据", "竞争对手对比", "发展趋势研判"],
        }
    return plan


async def _run_single_agent(
    query: str,
    subtasks: Optional[list[str]],
    handler: "ResearchProgressHandler",
    *,
    degradations: Optional[list[dict[str, Any]]] = None,
) -> tuple[str, list[dict[str, Any]], float]:
    """兜底路径：单个 Researcher 承载全部子任务（内部并行检索）。"""
    from backend import Researcher

    researcher = Researcher(
        query=query,
        verbose=False,
        log_handler=handler,
        # 注入 HITL 审核通过的子任务：researcher 直接按此检索（跳过自动规划，
        # max_subtopics 不再截断）；无注入时兜底按 3 个子任务自动规划
        max_subtopics=len(subtasks) if subtasks else 3,
        subtopics=subtasks or None,
    )
    await researcher.conduct_research()

    if degradations is not None:
        degradations.extend(getattr(researcher, "degradations", None) or [])

    context = researcher.context or ""
    src_urls = researcher.get_source_urls() or []
    sources = [{"url": u, "title": u, "raw_url": u} for u in src_urls]
    return context, sources, float(researcher.get_costs() or 0.0)


def _broaden_task(task: str) -> str:
    """把过长/过窄的子任务降级为更宽泛的检索表述，用于空结果重试。

    策略：取子任务首句（通常点明研究主题），剔除「检索」「复核」「量化」等冗余
    指令词与括号补充，避免整段长 query 命中率过低导致检索空结果。
    """
    raw = str(task or "").strip()
    if not raw:
        return ""
    # 取首个分句（，。；、 前），过长则退化为整句截断
    head = raw.split("，")[0].split("。")[0].split("；")[0].strip()
    if len(head) < 8:
        head = raw
    # 去掉常见的动作指令前缀，让 query 更像检索词
    for prefix in ("检索", "调研", "分析", "梳理", "复核", "识别", "量化", "结合"):
        if head.startswith(prefix):
            head = head[len(prefix):].strip()
            break
    # 去掉括号补充说明
    import re

    head = re.sub(r"（[^）]*）|\([^)]*\)", "", head).strip()
    return head or raw


async def _run_task_agents(
    query: str,
    subtasks: list[str],
    handler: "ResearchProgressHandler",
    *,
    queries: Optional[list[list[str]]] = None,
    shared_urls: Optional[set[str]] = None,
    shared_cache: Optional[dict[str, dict]] = None,
    label_offset: int = 0,
    degradations: Optional[list[dict[str, Any]]] = None,
) -> tuple[str, list[dict[str, Any]], float]:
    """主路径：每个子任务派一个 Agent 并行检索，最后汇总素材与来源。

    - 每个 Agent 是独立的 researcher 实例，只负责一个子任务（独立上下文 / 独立抓取）；
    - Agent 之间共享 visited_urls 集合，避免同一页面被重复抓取；
    - 汇总时按子任务分段拼接 context，来源去重合并，成本累加。

    定向补检索扩展（回流式重检索用）：
    - queries：按子任务给出“缺口主张”清单；非空时每个 Agent 改为围绕这些缺口
      检索（subtopics=该子任务的缺口主张集合），而不是重复整条子任务；
    - shared_urls / shared_cache：外部传入已有缓存集合，补检索阶段与历史检索共享，
      已抓过的页面直接复用、不重复抓取；
    - label_offset：分段序号偏移，补检索汇总的分段从 N+1 起编号，追加时不与原分段冲突。
    """
    from backend import Researcher

    shared_urls = shared_urls if shared_urls is not None else set()
    shared_cache = shared_cache if shared_cache is not None else {}

    def _make_agent(task: str, gap_queries: Optional[list[str]]) -> Any:
        # 定向补检索：subtopics 用缺口主张，让 Agent 只找能支撑该主张的证据
        focus = [q for q in (gap_queries or []) if str(q).strip()]
        return Researcher(
            query=task,
            # 子任务研究：只产出素材，不单独写报告
            report_type="subtopic_report",
            # 让 Agent 知道上位主题（用于角色选择与检索措辞）
            parent_query=query,
            visited_urls=shared_urls,
            scraped_cache=shared_cache,
            verbose=False,
            log_handler=handler,
            # 直接按该任务检索（跳过自动规划），一次任务 = 一次检索
            subtopics=focus or [task],
        )

    agents = [
        _make_agent(task, (queries[idx] if queries and idx < len(queries) else None))
        for idx, task in enumerate(subtasks)
    ]
    # return_exceptions：单个 Agent 失败不影响其它 Agent
    await asyncio.gather(
        *[agent.conduct_research() for agent in agents], return_exceptions=True
    )

    chunks: list[str] = []
    sources: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    costs = 0.0

    def _absorb(idx: int, task: str, agent: Any) -> bool:
        """并入单个 Agent 的结果；返回该段是否有实质内容。"""
        nonlocal costs
        ctx = agent.context or ""
        if isinstance(ctx, list):
            ctx = "\n".join(str(c) for c in ctx)
        has_content = bool(ctx.strip())
        if has_content:
            chunks.append(f"## 子任务 {label_offset + idx}：{task}\n\n{ctx.strip()}")
        for src in agent.get_research_sources() or []:
            if not isinstance(src, dict):
                continue
            url = str(src.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            sources.append(
                {
                    "url": url,
                    "title": str(src.get("title") or url),
                    "raw_url": url,
                    "published_at": str(src.get("published_at") or ""),
                }
            )
        costs += float(agent.get_costs() or 0.0)
        if degradations is not None:
            degradations.extend(getattr(agent, "degradations", None) or [])
        return has_content

    # 首轮汇总，同时记录哪些子任务「未找到相关内容」
    empty_slots: list[tuple[int, str]] = []
    for idx, (task, agent) in enumerate(zip(subtasks, agents), start=1):
        if not _absorb(idx, task, agent):
            empty_slots.append((idx, task))

    # 兜底：对首轮空结果的子任务做一次「降级重试」
    # 空结果多因子任务过长/过窄导致检索词命中差，改用更宽泛的检索表述再试一次，
    # 避免个别子任务缺口让最终大纲缺失整个维度（但仍保留空段，不伪造内容）。
    if empty_slots:
        retry_agents = []
        retry_tasks: list[str] = []
        for _idx, task in empty_slots:
            broadened = _broaden_task(task)
            retry_tasks.append(broadened)
            retry_agents.append(
                _make_agent(broadened, None)
            )
        await asyncio.gather(
            *[a.conduct_research() for a in retry_agents], return_exceptions=True
        )
        for (idx, task), retry_agent in zip(empty_slots, retry_agents):
            # 重试成功后仍以「原子任务」为段落标题，保持大纲维度与原件一致；
            # 若重试仍空，则该子任务段落缺省，交由上层（run_stage_research）决定是否整体兜底。
            _absorb(idx, task, retry_agent)

    # 兜底：抓取失败但已进入访问集合的 URL 也保留（与旧单 Agent 行为一致）
    for url in sorted(shared_urls):
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        sources.append({"url": url, "title": url, "raw_url": url})

    context = "\n\n---\n\n".join(chunks)
    return context, sources, costs


async def run_stage_research(
    query: str,
    model: str = "",
    depth: str = "simple",
    subtasks: Optional[list[str]] = None,
    on_progress: Optional[ProgressCallback] = None,
    run_id: str = "",
    emit_progress: Optional[ProgressDetailCallback] = None,
) -> dict[str, Any]:
    """阶段 2：按审核后的子任务检索，产出研究素材。

    检索编排：每个子任务派一个独立 Agent 并行执行，完成后汇总成一份素材。
    没有审核过的规划（subtasks 为空）时退回单 Agent 自动规划。

    emit_progress 用于把检索中的实时里程碑（子任务开始/完成）推给前端，
    让用户在长检索期间看到真实任务进度，而非空转的进度条。

    Returns:
        {"context": str, "sources": list, "costs": float, "stage_seconds": dict,
         "markdown": str（仅 deep 模式直接产出报告时非空）}
    """
    timer = StageTimer()
    # 多 Agent 并行时阶段事件乱序（有的 Agent 可能始终不上报 collect）：
    # 进入检索阶段即在计时器启动 collect，保证 collect 耗时一定被记录、且从进入检索这一刻起算，
    # 避免「部分 Agent 未上报 → collect 缺失 → 阶段二显示 00:00」。
    timer.ensure_started("collect", time.monotonic())

    async def emit(stage: Optional[str]) -> None:
        await timer.emit(stage)
        if on_progress and stage:
            await on_progress(stage)

    # 多个 Agent 会同时上报阶段事件，这里只放行第一次（避免前端重复重建阶段卡片）
    emitted_stages: set[str] = set()

    last_report = 0.0

    async def emit_once(stage: Optional[str]) -> None:
        nonlocal last_report
        now = time.monotonic()
        # 单阶段在途期间，每 2s 用携带「实时累计耗时」的 progress 事件刷新阶段二计时
        if now - last_report >= 2.0 and emit_progress:
            last_report = now
            await emit_progress({"kind": "collect_timing", "seconds": timer.elapsed()})
        if not stage or stage in emitted_stages:
            return
        emitted_stages.add(stage)
        await emit(stage)

    handler = ResearchProgressHandler(emit_once, emit_progress)

    task_list = [t for t in (subtasks or []) if str(t).strip()]
    degradations: list[dict[str, Any]] = []
    if task_list:
        # 每个子任务一个 Agent，并行执行
        context, sources, costs = await _run_task_agents(
            query, task_list, handler, degradations=degradations
        )
        if not context.strip():
            # 所有 Agent 都失败（含空结果重试后仍空）→ 回退单 Agent 兜底，保证流程不中断
            context, sources, costs = await _run_single_agent(
                query, task_list, handler, degradations=degradations
            )
            degradations.append({
                "code": "research_fallback_single_agent",
                "stage": "research",
                "detail": "多 Agent 检索均无素材，已回退单 Agent 兜底",
            })
        else:
            # 部分子任务重试后仍无素材：明确提示用户缺口项，避免素材残缺被静默放行
            filled = context.count("## 子任务 ")
            if filled < len(task_list) and emit_progress:
                await emit_progress({
                    "kind": "collect_partial",
                    "detail": (
                        f"共 {len(task_list)} 个子任务，其中 {len(task_list) - filled} 个"
                        "重试后仍未找到有效内容，将据现有素材生成，缺口维度标注为「信息不足」"
                    ),
                })
            if filled < len(task_list):
                degradations.append({
                    "code": "research_partial",
                    "stage": "research",
                    "detail": f"{len(task_list) - filled}/{len(task_list)} 个子任务无有效素材",
                })
    else:
        context, sources, costs = await _run_single_agent(
            query, None, handler, degradations=degradations
        )

    save_context(run_id, context)

    # 阶段二审查：来源准入与分级（skills/source-triage-grading → SourceTriageSkill）
    from ..skills.source_trier import SourceTriageSkill

    triage = SourceTriageSkill().review(sources)
    sources, sources_rejected = triage["kept"], triage["rejected"]
    return {
        "context": context,
        "sources": sources,
        "sources_rejected": sources_rejected,
        "costs": costs,
        "stage_seconds": timer.close(),
        "markdown": "",
        "degradations": degradations,
    }


async def run_stage_gap_refetch(
    query: str,
    subtasks: list[str],
    gap_queries: list[list[str]],
    model: str = "",
    depth: str = "simple",
    on_progress: Optional[ProgressCallback] = None,
    run_id: str = "",
    emit_progress: Optional[ProgressDetailCallback] = None,
    shared_urls: Optional[set[str]] = None,
    shared_cache: Optional[dict[str, dict]] = None,
    label_offset: int = 0,
) -> dict[str, Any]:
    """定向补检索：针对已有素材的缺口主张，逐子任务派 Agent 补充证据。

    与 run_stage_research 的主检索路径完全独立，不改动正常流程：
    - 检索围绕缺口主张（gap_queries）而非重复整条子任务；
    - 复用历史检索的 visited_urls / scraped_cache，已抓过的页面不重复抓取；
    - 汇总分段从 label_offset+1 起编号，追加到既有素材时不与原分段冲突。

    Returns:
        {"context": str, "sources": list, "costs": float, "stage_seconds": dict}
    """
    timer = StageTimer()
    timer.ensure_started("collect", time.monotonic())

    async def emit(stage: Optional[str]) -> None:
        await timer.emit(stage)
        if on_progress and stage:
            await on_progress(stage)

    emitted_stages: set[str] = set()

    last_report = 0.0

    async def emit_once(stage: Optional[str]) -> None:
        nonlocal last_report
        now = time.monotonic()
        if now - last_report >= 2.0 and emit_progress:
            last_report = now
            await emit_progress({"kind": "collect_timing", "seconds": timer.elapsed()})
        if not stage or stage in emitted_stages:
            return
        emitted_stages.add(stage)
        await emit(stage)

    handler = ResearchProgressHandler(emit_once, emit_progress)

    task_list = [t for t in (subtasks or []) if str(t).strip()]
    if not task_list:
        return {
            "context": "",
            "sources": [],
            "costs": 0.0,
            "stage_seconds": timer.close(),
        }

    context, sources, costs = await _run_task_agents(
        query,
        task_list,
        handler,
        queries=gap_queries,
        shared_urls=shared_urls,
        shared_cache=shared_cache,
        label_offset=label_offset,
    )

    # 阶段二审查：来源准入与分级（与主检索路径保持一致）
    from ..skills.source_trier import SourceTriageSkill

    triage = SourceTriageSkill().review(sources)
    sources, sources_rejected = triage["kept"], triage["rejected"]
    return {
        "context": context,
        "sources": sources,
        "sources_rejected": sources_rejected,
        "costs": costs,
        "stage_seconds": timer.close(),
    }


async def run_stage_memory_reuse(
    query: str,
    sources: Optional[list[dict[str, Any]]] = None,
    shared_urls: Optional[set[str]] = None,
    shared_cache: Optional[dict[str, dict]] = None,
    label_offset: int = 0,
) -> dict[str, Any]:
    """沿用记忆来源：把 fresh 记忆中的来源并入现有证据池，避免重复抓取。

    轻量函数，不发起任何检索：
    - sources 中的 URL 视作已抓取页面，加入 shared_urls 集合；
    - 已存在 shared_cache 时按 url 补齐条目（无内容时以空 dict 占位）；
    - 返回可与 merge_sources 配合使用的增量来源（按 url 去重）。

    Returns:
        {"sources": list, "shared_urls": set, "shared_cache": dict}
    """
    shared_urls = shared_urls if shared_urls is not None else set()
    shared_cache = shared_cache if shared_cache is not None else {}
    reused: list[dict[str, Any]] = []
    seen: set[str] = set()
    for src in sources or []:
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or src.get("raw_url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        shared_urls.add(url)
        if url not in shared_cache:
            shared_cache[url] = {}
        reused.append(
            {
                "url": url,
                "title": str(src.get("title") or url),
                "raw_url": url,
            }
        )
    return {"sources": reused, "shared_urls": shared_urls, "shared_cache": shared_cache}


async def run_stage_outline(
    query: str, context: str, model: str = "", feedback: str = "", depth: str = "deep"
) -> list[str]:
    """阶段 3：LLM 根据研究素材生成报告大纲（供用户审核）。

    feedback 为用户打回时填写的修改意见，重试时据此重新生成。
    """
    try:
        outline = await generate_outline(
            query, context, get_cfg(), feedback=feedback, depth=depth
        )
    except Exception:
        outline = []
    return outline


def _outline_prompt(outline: list[str], depth: str = "deep", review_feedback: str = "") -> str:
    """把审核通过的大纲转成写作提示（write_report 会自动附加 Context）。

    格式规范来自单一真源 backend/report_spec.py，与校验端共用同一份定义。
    review_feedback 为审查 agent 发现的致命问题清单，返工重写时注入，要求必须修复。
    """
    from backend.report_spec import spec_prompt_block

    # 大纲列表不加「1. 2.」编号：模型会把编号直接抄进 markdown 标题，
    # 而执行摘要/核心结论在前端是独立展示区（正文里会被剥离），
    # 首个正文章节就会变成「3.」，看起来像序号异常。
    lines = "\n".join(f"- {s}" for s in outline)
    if outline:
        # 已审核大纲 = 标题唯一真源：此时不再注入规范骨架，
        # 否则模型会在「大纲标题」与「骨架标题」之间混用，导致最终报告与大纲不一致。
        prompt = (
            "请严格按照以下章节大纲撰写报告，标题与顺序以大纲为准，"
            "每个章节都要有实质内容与引用来源：\n" + lines
            + "\n\n【大纲执行规则】\n"
            "- 每个一级章节标题必须与上面大纲逐字一致，不得改写、替换、合并或增删；\n"
            "- 不要在大纲标题前自行添加「1.」「2.」「一、」这类序号；\n"
            "- 可以在章节内部用二级/三级小标题组织内容。\n\n"
            + spec_prompt_block(depth=depth, language="chinese", include_skeleton=False)
        )
    else:
        # 无大纲时退化为规范骨架直写
        prompt = spec_prompt_block(depth=depth, language="chinese")
    if review_feedback and review_feedback.strip():
        prompt += (
            "\n\n【审查返工意见（必须修复，否则报告不合格）】\n"
            f"{review_feedback.strip()}\n"
            "请在重写时逐条修正上述致命问题，引用只用证据池真实存在的来源，"
            "不要保留任何被判定为编造或无证据支撑的主张。"
        )
    return prompt


async def run_stage_report(
    query: str,
    model: str = "",
    depth: str = "simple",
    context: str = "",
    outline: Optional[list[str]] = None,
    sources: Optional[list[dict[str, Any]]] = None,
    costs: float = 0.0,
    markdown: str = "",
    stage_seconds: Optional[dict[str, float]] = None,
    review_feedback: str = "",
) -> dict[str, Any]:
    """阶段 4：按审核后的大纲撰写完整报告。

    Returns:
        {"report": dict, "metrics": dict, "sources": list}
    """
    timer = StageTimer()

    async def emit(stage: Optional[str]) -> None:
        await timer.emit(stage)

    src_list = sources or []
    report_degraded: list[dict[str, Any]] = []

    # 计时起点必须在 write_report 之前：synthesize 阶段的真实耗时 = 撰写报告的耗时。
    # 之前 emit 放在写完之后，timer.close() 得到 synthesize≈0，前端阶段三计时被覆盖成 00:00。
    await emit("synthesize")

    if markdown:
        # deep 模式：报告已在 research 阶段产出
        report_md = markdown
    else:
        # 懒加载 researcher 主包（重依赖，避免拖慢后端启动）
        from backend import Researcher

        researcher = Researcher(
            query=query,
            verbose=False,
            context=context or None,
        )
        prompt = _outline_prompt(outline or [], depth, review_feedback=review_feedback)
        try:
            if prompt:
                report_md = await researcher.write_report(custom_prompt=prompt)
            else:
                report_md = await researcher.write_report()
        except Exception as exc:
            # 撰写失败 → 素材摘要兜底（docs/fallback.md §3.4 / §6.5）：
            # 不判死，用现有素材拼出 partial 报告，交由人审处置
            report_md = _build_summary_fallback(query, outline or [], context)
            report_degraded.append({
                "code": "report_fallback",
                "stage": "report",
                "detail": f"报告撰写失败（{str(exc)[:120]}），已用素材摘要兜底为部分报告",
            })
        src_urls = researcher.get_source_urls() or []
        if not src_list:
            src_list = [{"url": u, "title": u, "raw_url": u} for u in src_urls]
        # 报告撰写阶段的 LLM 成本要叠加到检索阶段成本上；
        # 之前写成 `if not costs` 会把撰写成本直接丢掉（检索阶段已有成本时永远不计）。
        costs = float(costs or 0.0) + float(researcher.get_costs() or 0.0)

    report = markdown_to_real_report(report_md, src_list, query, context=context, depth=depth)

    # tiktoken 估算 token（context 是检索内容≈input，报告≈output）
    enc = _get_encoding()
    input_tokens = len(enc.encode(context)) if context else 0
    output_tokens = len(enc.encode(report_md)) if report_md else 0
    token_total = input_tokens + output_tokens

    # 阶段三的 synthesize 为跨多轮累计：首轮撰写 + 每轮审查（由 sse 层并入）+ 返工重写。
    # 返工重入时基座已含之前的撰写与审查耗时，本轮撰写必须叠加而非覆盖，
    # 否则阶段三只显示最后一轮撰写的时长，与前端日志（含审查/返工）时间戳错位。
    merged_seconds = dict(stage_seconds or {})
    this_round = timer.close()
    merged_seconds["synthesize"] = round(
        float(merged_seconds.get("synthesize") or 0.0)
        + float(this_round.get("synthesize") or 0.0),
        1,
    )

    # 成本口径：researcher 内部按美元计价，前端展示人民币 → 统一换算后下发
    cost_usd = float(costs or 0.0)
    metrics = {
        "coverage": report.get("coverage", 0.5),
        "cost": round(cost_usd * USD_TO_CNY, 4),  # 人民币（前端展示口径）
        "cost_usd": round(cost_usd, 6),  # 美元（原始计价口径）
        "total_calls": len(src_list),
        "token_consumed_total": token_total,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "stage_seconds": merged_seconds,
    }

    return {"report": report, "metrics": metrics, "sources": src_list, "degradations": report_degraded}


def _build_summary_fallback(
    query: str,
    outline: list[str],
    context: str,
) -> str:
    """报告撰写失败时的素材摘要兜底：拼出可直接展示的 partial markdown。

    不做 LLM 调用（避免二次失败），仅从已有素材中截取按章节的要点，
    并显式标注「自动摘要·未完成完整撰写」，让用户知晓这是降级产物。
    """
    title = str(query or "研究报告").strip() or "研究报告"
    parts = [f"# {title}\n", "> ⚠️ 本报告由系统自动摘要生成（原始撰写阶段失败），内容为部分素材，尚不完整，请人工复核。\n"]

    ctx = (context or "").strip()
    if outline:
        for idx, section in enumerate(outline, start=1):
            parts.append(f"\n## {idx}. {str(section).strip()}")
            # 尝试从素材中定位该章节相关段落（粗粒度：整段截取前若干字符）
            if ctx:
                snippet = ctx[:400].strip()
                if snippet:
                    parts.append(f"{snippet}\n")

    if not outline:
        if ctx:
            parts.append("\n## 素材摘要\n" + ctx[:2000].strip() + "\n")
        else:
            parts.append("\n## 素材摘要\n（无可用检索素材）\n")

    return "\n".join(parts).strip()


def merge_context(base: str, extra: str) -> str:
    """追加补检索素材到证据池（保留原有分段，不覆盖）。

    补检索返回的 extra 已带「## 子任务 N+…」分段，直接拼到 base 之后；
    两者都为空时返回 base；extra 为空返回 base（no-op）。
    """
    base = base or ""
    extra = (extra or "").strip()
    if not extra:
        return base
    if not base.strip():
        return extra
    return base.rstrip() + "\n\n---\n\n" + extra


def merge_sources(
    base: list[dict[str, Any]], extra: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """来源按 url 去重合并：保留 base 顺序，追加 extra 中新增的 url。"""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for src in list(base or []) + list(extra or []):
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or src.get("raw_url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        merged.append(src)
    return merged