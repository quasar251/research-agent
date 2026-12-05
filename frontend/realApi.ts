// 真实后端 API 客户端（http://127.0.0.1:8000 的 /research 系列接口）。
// 真实后端（127.0.0.1:8000）专用：与前端 mock 数据容器相互独立。
import type { ReportChart, ReportStructure } from './mock';

export const REAL_BASE = 'http://127.0.0.1:8000';
/** API 前缀：v1 版本化路径（后端同时保留无前缀旧路径，兼容期） */
export const API_BASE = `${REAL_BASE}/api/v1`;

/* ---------------- 请求重试：后端冷启动时前端无需手动刷新 ---------------- */

/** 等待（毫秒） */
function delay(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

/**
 * 带退避重试的 fetch。
 *
 * 后端冷启动要等 uvicorn + 适配层 import 完成（端口稍晚才监听），
 * 首次打开页面时直接 fetch 会 Connection refused，界面就永远空着，
 * 必须手动刷新。这里对「网络错误 / 5xx」自动重试（合计约 8s 窗口）。
 */
async function fetchRetry(url: string, init?: RequestInit, retries = 6): Promise<Response> {
  let lastError: unknown = null;
  for (let i = 0; i <= retries; i += 1) {
    try {
      const resp = await fetch(url, init);
      // 5xx 视为暂时性故障，继续重试；4xx 直接返回给调用方
      if (resp.status >= 500 && i < retries) {
        await delay(Math.min(300 * 2 ** i, 2000));
        continue;
      }
      return resp;
    } catch (err) {
      lastError = err;
      if (i >= retries) break;
      await delay(Math.min(300 * 2 ** i, 2000));
    }
  }
  throw lastError instanceof Error ? lastError : new Error('网络请求失败');
}

export interface RealTakeaway {
  text?: string;
  strength?: string;
  refs?: number[];
}
export interface RealSeriesPoint {
  year?: string;
  value?: number;
}
export interface RealBarItem {
  name?: string;
  pct?: number;
}
export interface RealSwot {
  strengths?: string[];
  weaknesses?: string[];
  opportunities?: string[];
  threats?: string[];
}
export interface RealRisk {
  name?: string;
  likelihood?: number;
  impact?: number;
}
export interface RealSection {
  heading?: string;
  kind?: string;
  paragraphs?: string[];
  bullets?: string[];
  series?: RealSeriesPoint[];
  unit?: string;
  bars?: RealBarItem[];
  swot?: RealSwot | null;
  risks?: RealRisk[];
}
export interface RealCitation {
  title?: string;
  source?: string;
  date?: string;
  strength?: string;
  /** 来源等级 P1-P5（P1/P2 权威，P3/P4 辅助）；可能为空 */
  grade?: string;
}
export interface RealReport {
  topic?: string;
  summary?: string;
  takeaways?: RealTakeaway[];
  citations?: RealCitation[];
  sections?: RealSection[];
  charts?: ReportChart[];
  structure?: ReportStructure;
  coverage?: number;
  /** 报告正文中提取到的复合增长率（如 "18.6%"）；没有则为 undefined */
  cagr?: string | null;
  partial?: boolean;
}

/** 阶段中间产物（真实调研计划 / 检索来源 / 核查结论）。 */
export interface StageData {
  companies?: string[];
  dims?: string[];
  subtasks?: { question?: string; company?: string; dim?: string; status?: string }[];
  sources?: { title?: string; url?: string; grade?: string; grade_reason?: string }[];
  /** 被来源准入拒收的低质来源（P5），仅计数展示 */
  sources_rejected?: { title?: string; url?: string; grade?: string; grade_reason?: string }[];
  claims?: { text?: string; strength?: string }[];
  claims_count?: number;
  coverage?: number;
  /** 内容类型：plan（调研规划，渲染到阶段一）/ outline（报告大纲，渲染到阶段三） */
  kind?: string;
  /** 跨会话调研记忆命中摘要（仅 plan 阶段、命中历史时下发） */
  memory?: MemorySummary | null;
}

/** 跨会话调研记忆命中摘要：同主题此前已验收运行被召回时的复用情况。 */
export interface MemorySummary {
  /** 命中的历史主题（便于用户确认「是哪一次调研」） */
  topic?: string;
  /** 该记忆最近一次验收通过的时间 */
  updated_at?: string;
  /** 时效内可直接沿用的来源数 */
  reuse?: number;
  /** 陈旧/无发布时间、需复核的来源数 */
  stale?: number;
  /** 已定稿章节数（结构可沿用，不必从零重研） */
  sections?: number;
  /** 已验证主张数（跳过重复验证） */
  claims?: number;
  /** 可沿用结构的章节标题明细 */
  section_titles?: string[];
  /** 可沿用的来源明细（标题 + 链接 + 等级 + 发布时间） */
  reuse_sources?: { title?: string; url?: string; grade?: string; published_at?: string }[];
  /** 需复核的来源明细（标题 + 链接 + 等级 + 发布时间） */
  stale_sources?: { title?: string; url?: string; grade?: string; published_at?: string }[];
}

/** 检索中实时里程碑（阶段二子任务开始/完成），前端据此实时更新任务清单。 */
export interface RealProgressData {
  /** 'subquery_start' | 'subquery_done' | 'review' */
  kind?: string;
  /** 子任务文本（与规划阶段的 subtask / 原始 query 一致，用于匹配打勾） */
  query?: string;
  /** 仅 subquery_done 有：是否拿到了素材 */
  has_content?: boolean;
  /** 仅 subquery_done 有：搜到内容的摘要（如「搜到 3 条来源，如《…》」），前端动态展示 */
  summary?: string;
  /** 仅 subquery_done 有：本任务搜到的来源条数 */
  source_count?: number;
  /** 仅 subquery_done 有：本任务检索到的来源（标题+链接），前端实时追加到文献卡片 */
  sources?: { title?: string; url?: string }[];
  /** 仅 review 有：审查阶段的进度文案（如「发现 N 致命问题，自动返工」） */
  detail?: string;
  /** 仅 collect_timing 有：该阶段从进入到当前的实时累计耗时（秒） */
  seconds?: number;
}

export type RealEvent =
  | { type: 'stage'; stage: string; data?: StageData }
  | { type: 'approval'; hint?: string; data?: StageData; stage_seconds?: Record<string, number> }
  | { type: 'progress'; data: RealProgressData }
  | { type: 'review'; data: RealProgressData }
  | { type: 'done' }
  | { type: 'error'; message?: string };

/**
 * 创建调研会话：run_id 由后端生成，执行由随后的 SSE 订阅触发。
 * 与旧的「前端自造 run_id + 首订阅带 intent」等价，但 id 唯一性由服务端保证。
 */
export async function createResearch(params: {
  intent: string;
  depth?: string;
  model?: string;
}): Promise<{ run_id: string; status: string } | null> {
  try {
    const resp = await fetchRetry(`${API_BASE}/research`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        intent: params.intent,
        depth: params.depth ?? 'deep',
        model: params.model ?? 'flash',
      }),
    });
    if (!resp.ok) return null;
    return (await resp.json()) as { run_id: string; status: string };
  } catch {
    return null;
  }
}

/** 打开 SSE 订阅真实调研进度；返回关闭函数。 */
export function startRealResearch(runId: string, onEvent: (e: RealEvent) => void): () => void {
  // 会话已由 POST /research 创建：订阅只认 run_id，不再带创建参数
  const es = new EventSource(`${API_BASE}/research/${runId}/events`);
  let settled = false;
  es.onmessage = (ev) => {
    let p: unknown;
    try {
      p = JSON.parse(ev.data);
    } catch {
      return;
    }
    const e = p as RealEvent;
    if (e.type === 'approval' || e.type === 'done' || e.type === 'error') settled = true;
    onEvent(e);
    // 审批/完成后后端主动关闭流：主动断开，避免 EventSource 自动重连
    if (e.type === 'approval' || e.type === 'done') es.close();
  };
  es.onerror = () => {
    es.close();
    if (!settled) onEvent({ type: 'error', message: 'SSE 连接中断' });
  };
  return () => es.close();
}

/** confirm 后重新订阅 SSE，实时接收阶段 2 真实进度（resume=true）。 */
export function resumeRealResearch(
  runId: string,
  onEvent: (e: RealEvent) => void,
): () => void {
  const es = new EventSource(`${API_BASE}/research/${runId}/events?resume=true`);
  let settled = false;
  es.onmessage = (ev) => {
    let p: unknown;
    try {
      p = JSON.parse(ev.data);
    } catch {
      return;
    }
    const e = p as RealEvent;
    // approval 也是阶段性终点：后端推完即关闭流，不应触发「连接中断」误报
    if (e.type === 'done' || e.type === 'error' || e.type === 'approval') settled = true;
    onEvent(e);
    if (e.type === 'done' || e.type === 'approval') es.close();
  };
  es.onerror = () => {
    es.close();
    if (!settled) onEvent({ type: 'error', message: 'SSE 连接中断' });
  };
  return () => es.close();
}

/** 拉取真实报告（completed 时才返回 report）。 */
export async function getRealReport(runId: string): Promise<RealReport | null> {
  try {
    const resp = await fetchRetry(`${API_BASE}/research/${runId}`);
    if (!resp.ok) return null;
    const data = await resp.json();
    if (data.status === 'completed' && data.report) return data.report as RealReport;
    return null;
  } catch {
    return null;
  }
}

/** 历史任务摘要（后端 TaskStore 落库，GET /research）。 */
export interface RealRunSummary {
  run_id: string;
  status: string;
  intent: string;
  created_at: string;
  updated_at?: string;
  error?: string | null;
  /** 内部阶段机：plan / research / outline / report / done */
  stage?: string;
  /** 调研深度 */
  depth?: string;
  /** 使用的模型（flash / pro） */
  model?: string;
  /** 进度百分比 0~1 */
  progress?: number;
  /** 中间产物名称 */
  artifacts?: string[];
  /** 真实成本（人民币） */
  cost?: number;
  /** 真实成本（美元，原始计价口径） */
  cost_usd?: number;
  /** token 总量 */
  token_consumed_total?: number;
  input_tokens?: number;
  output_tokens?: number;
  /** 检索到的来源条数 */
  total_calls?: number;
  /** 总耗时（秒） */
  elapsed_seconds?: number;
  /** 追问轮数 */
  followups?: number;
}

/** 用量指标（token / 花费 / 调用数）。 */
export interface RealMetrics {
  coverage?: number;
  token_consumed_total?: number;
  input_tokens?: number;
  output_tokens?: number;
  cost?: number;
  total_calls?: number;
  /** 研究总耗时（秒） */
  elapsed_seconds?: number;
  /** 各阶段真实耗时（秒）：align / collect / synthesize */
  stage_seconds?: Record<string, number>;
}

/** 人工审批事件：阶段 / 动作 / 用户输入（同一阶段可有多条）。 */
export interface HitlEvent {
  at?: string;
  /** 内部阶段：plan / outline */
  stage?: string;
  /** 展示用阶段名：调研规划 / 报告大纲 */
  stage_label?: string;
  /** confirm / retry */
  action?: string;
  /** 用户在审批面板里输入的内容 */
  feedback?: string;
}

/** 任务详情（含 report；waiting/running 时无 report）。 */
export interface RealRunDetail {
  run_id: string;
  status: string;
  report?: RealReport | null;
  metrics?: RealMetrics;
  stage_data?: StageData | null;
  error?: string | null;
  /** 正在等待审核的内容类型：plan（调研规划）/ outline（报告大纲） */
  awaiting?: string | null;
  /** 后端累计耗时（秒），切换对话后据此恢复计时显示 */
  elapsed_seconds?: number;
  /** 各阶段真实耗时（秒）：align / collect / synthesize */
  stage_seconds?: Record<string, number>;
  /** 任务深度（simple/deep），切换对话后据此恢复 UI */
  depth?: string;
  /** 中间产物本体（全局状态 artifacts 只存索引，内容在这里） */
  plan?: { dims?: string[]; subtasks?: string[]; deliverables?: string[] } | null;
  outline?: string[] | null;
  sources?: { title?: string; url?: string }[] | null;
  /** 阶段二已完成的检索子任务文本（去重），加载历史时恢复任务清单打勾态 */
  collect_done?: string[] | null;
  /** 阶段二子任务搜到的内容摘要 {子任务文本: 摘要}，加载历史时恢复「搜到了 xx」子行 */
  collect_summaries?: Record<string, string> | null;
  /** HITL 用户填的修改意见（打回重写时保存，原文回显） */
  plan_feedback?: string | null;
  outline_feedback?: string | null;
  /** HITL 审批事件流（阶段 / 动作 / 输入内容） */
  hitl_events?: HitlEvent[];
  /** 跨会话调研记忆命中摘要（命中历史时存在，供恢复展示） */
  memory?: MemorySummary | null;
  /** 追问对话历史（问题 / 回答 / 时间 / 模型） */
  followups?: RealFollowup[];
  /** 用户对报告质量的评价：good（好）/ normal（一般）/ bad（差） */
  rating?: string | null;
}

/** 报告质量评价档位。 */
export type ReportRating = 'good' | 'normal' | 'bad';

/** 后端落库的追问记录。 */
export interface RealFollowup {
  question?: string;
  answer?: string;
  time?: string;
  model?: string;
}

/** 会话全局状态：点击卡片时直接加载，用于恢复进度与中间产物。 */
export interface RealRunState {
  run_id: string;
  status: string;
  /** 客户端下一步动作：report 渲染报告 / approval 恢复审批 / resume 断点续跑 */
  next_action?: 'report' | 'approval' | 'resume' | 'error' | 'none';
  meta: {
    intent?: string;
    depth?: string;
    model?: string;
    created_at?: string;
    updated_at?: string;
    awaiting?: string | null;
    error?: string | null;
  };
  progress: {
    stage?: string;
    phase?: string;
    label?: string;
    status?: string;
    percent?: number;
    history?: { stage?: string; status?: string; percent?: number; at?: string; note?: string }[];
    /** 各阶段最近一次过程文案（如阶段三的报告审查进度），重新访问时恢复展示 */
    stage_details?: Record<string, string>;
    /** 各阶段已落盘的实时累计耗时（秒）：阶段在途期间持续写入，续跑时作为计时基线 */
    stage_seconds?: Record<string, number>;
    /** 各阶段过程文案的追加式记录（review 等），完整保留审查 / 返工过程 */
    details?: Record<string, string[]>;
    updated_at?: string;
  };
  artifacts: Record<string, {
    kind?: string;
    stage?: string;
    stage_label?: string;
    ref?: string;
    created_at?: string;
    [key: string]: unknown;
  }>;
  /** HITL 反馈原文（打回重写时用户填的修改意见） */
  feedback?: { plan?: string; outline?: string };
  /** HITL 审批事件流（阶段 / 动作 / 输入内容），同一阶段可有多条 */
  hitl_events?: HitlEvent[];
}

/** 从后端加载历史任务列表（失败时抛异常，由调用方决定提示 / 重试）。 */
export async function fetchRealRuns(limit = 30): Promise<RealRunSummary[]> {
  const resp = await fetchRetry(`${API_BASE}/research?limit=${limit}`);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  const data = await resp.json();
  return Array.isArray(data.items) ? (data.items as RealRunSummary[]) : [];
}

/** 从后端加载历史任务列表（后端不可用时返回空数组）。 */
export async function listRealRuns(limit = 30): Promise<RealRunSummary[]> {
  try {
    return await fetchRealRuns(limit);
  } catch {
    return [];
  }
}

/** 加载单个任务详情（含报告）。 */
export async function getRealRun(runId: string): Promise<RealRunDetail | null> {
  try {
    const resp = await fetchRetry(`${API_BASE}/research/${runId}`);
    if (!resp.ok) return null;
    return (await resp.json()) as RealRunDetail;
  } catch {
    return null;
  }
}

/** 加载会话全局状态（阶段 / 进度 / 历史 / 中间产物注册表）。 */
export async function getRealState(runId: string): Promise<RealRunState | null> {
  try {
    const resp = await fetchRetry(`${API_BASE}/research/${runId}/state`);
    if (!resp.ok) return null;
    return (await resp.json()) as RealRunState;
  } catch {
    return null;
  }
}

/** 删除历史任务记录。 */
export async function deleteRealRun(runId: string): Promise<boolean> {
  try {
    const resp = await fetch(`${API_BASE}/research/${runId}`, { method: 'DELETE' });
    return resp.ok;
  } catch {
    return false;
  }
}

export interface RealBatchDeleteResult {
  /** 实际删除成功的 run_id */
  deleted: string[];
  count: number;
  /** 后端不存在 / 已被删除的 run_id */
  missing: string[];
}

/** 批量删除历史任务记录（单事务，幂等）。 */
export async function deleteRealRuns(runIds: string[]): Promise<RealBatchDeleteResult> {
  const empty: RealBatchDeleteResult = { deleted: [], count: 0, missing: [...runIds] };
  if (!runIds.length) return empty;
  try {
    const resp = await fetch(`${API_BASE}/research/batch-delete`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ run_ids: runIds }),
    });
    if (!resp.ok) return empty;
    const data = (await resp.json()) as Partial<RealBatchDeleteResult>;
    return {
      deleted: Array.isArray(data.deleted) ? data.deleted : [],
      count: Number(data.count) || 0,
      missing: Array.isArray(data.missing) ? data.missing : [],
    };
  } catch {
    return empty;
  }
}

/**
 * HITL 审批动作：confirm / retry（retry 可带 feedback）。
 *
 * 注意：后端该端点**只改状态、不执行阶段**，返回的 next_action 指示客户端下一步
 * （resume = 需订阅 GET /research/{id}/events?resume=true 继续推进）。
 */
export async function realAction(
  runId: string,
  action: 'confirm' | 'retry',
  feedback = '',
): Promise<{ ok: boolean; next_action: string } | null> {
  try {
    const resp = await fetch(`${API_BASE}/research/${runId}/action`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action, feedback }),
    });
    if (!resp.ok) return null;
    const data = (await resp.json()) as { next_action?: string };
    return { ok: true, next_action: data.next_action ?? '' };
  } catch {
    return null;
  }
}

/** 评价报告质量（好 / 一般 / 差）：写库覆盖，重复评价以最后一次为准。 */
export async function rateRealRun(
  runId: string,
  rating: ReportRating,
): Promise<{ ok: boolean; rating: string } | null> {
  try {
    const resp = await fetch(`${API_BASE}/research/${runId}/rating`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ rating }),
    });
    if (!resp.ok) return null;
    const data = (await resp.json()) as { rating?: string };
    return { ok: true, rating: data.rating ?? rating };
  } catch {
    return null;
  }
}

/** 基于报告追问。 */
export async function realFollow(
  runId: string,
  question: string,
): Promise<{ answer: string; ok: boolean } | null> {
  try {
    const resp = await fetch(`${API_BASE}/research/${runId}/follow`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question }),
    });
    if (!resp.ok) return null;
    const data = await resp.json();
    return typeof data.answer === 'string' ? { answer: data.answer, ok: data.ok !== false } : null;
  } catch {
    return null;
  }
}

/** 删除后端已保存的一条追问记录 */
export async function deleteRealFollowup(runId: string, index: number): Promise<void> {
  try {
    await fetch(`${API_BASE}/research/${runId}/follow/${index}`, { method: 'DELETE' });
  } catch {
    /* 忽略：删除失败不影响 UI */
  }
}

/** 流式追问：逐块回调 LLM 输出，返回完整回答。 */
export async function streamRealFollow(
  runId: string,
  question: string,
  onDelta: (text: string) => void,
  replaceIndex?: number,
  context = '',
  thread = '',
): Promise<string | null> {
  try {
    const resp = await fetch(`${API_BASE}/research/${runId}/follow/stream`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        question,
        replace_index: replaceIndex ?? null,
        context,
        thread,
      }),
    });
    if (!resp.ok || !resp.body) return null;
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let full = '';
    let failed = false;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split('\n\n');
      buffer = frames.pop() ?? '';
      for (const frame of frames) {
        const line = frame.split('\n').find((l) => l.startsWith('data: '));
        if (!line) continue;
        try {
          const ev = JSON.parse(line.slice(6));
          if (typeof ev.delta === 'string' && ev.delta) {
            full += ev.delta;
            onDelta(ev.delta);
          }
          if (ev.error) failed = true;
        } catch {
          // 忽略非法帧
        }
      }
    }
    return failed ? null : full || null;
  } catch {
    return null;
  }
}